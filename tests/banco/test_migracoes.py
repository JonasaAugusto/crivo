import pytest
from alembic import command
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError, TimeoutError
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from crivo import cli
from crivo.banco.conexao import (
    ErroBanco,
    config_alembic,
    criar_motor,
    exigir_banco_pronto,
    migrar,
)
from crivo.banco.modelos import Base, CenarioVersao
from crivo.config import Config, ErroConfiguracao

CABECA = ScriptDirectory.from_config(config_alembic()).get_current_head()
SENHA = "s3nha%40secreta"


def _revisao(motor: Engine) -> str | None:
    with motor.connect() as conexao:
        return MigrationContext.configure(conexao).get_current_revision()


def test_banco_vazio_chega_a_ultima_versao_e_repetir_nao_muda_nada(motor_vazio):
    assert _revisao(motor_vazio) is None
    migrar(motor_vazio)
    assert _revisao(motor_vazio) == CABECA
    assert set(inspect(motor_vazio).get_table_names()) == {*Base.metadata.tables, "alembic_version"}

    with Session(motor_vazio) as sessao:
        sessao.add(CenarioVersao(cenario_id="a", numero=1, hash="h", conteudo={}))
        sessao.commit()
    migrar(motor_vazio)
    assert _revisao(motor_vazio) == CABECA
    with Session(motor_vazio) as sessao:
        assert sessao.query(CenarioVersao).count() == 1


def test_modelos_e_migracao_sao_equivalentes(motor):
    with motor.connect() as conexao:
        command.check(config_alembic(conexao))


def _estrutura(motor: Engine) -> tuple[list, list]:
    """Restrições e índices como o PostgreSQL os guarda, inclusive regras CHECK e filtros."""
    with motor.connect() as conexao:
        restricoes = conexao.execute(
            text("""
                SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)
                FROM pg_constraint
                WHERE connamespace = 'public'::regnamespace
                  AND conrelid::regclass::text <> 'alembic_version'
                ORDER BY 1, 2
            """)
        ).all()
        indices = conexao.execute(
            text("""
                SELECT indexname, indexdef FROM pg_indexes
                WHERE schemaname = 'public' AND tablename <> 'alembic_version'
                ORDER BY 1
            """)
        ).all()
    return restricoes, indices


def test_restricoes_e_indices_sao_os_dos_modelos(motor, motor_vazio):
    # O `check` do Alembic não compara restrições CHECK nem o filtro dos índices.
    Base.metadata.create_all(motor_vazio)
    assert _estrutura(motor) == _estrutura(motor_vazio)


FASE_1 = """
    INSERT INTO cenario_versao (cenario_id, numero, hash, conteudo)
    VALUES ('a', 1, 'ha', '{"n": 1}'), ('b', 1, 'hb', '{"n": 2}');

    INSERT INTO execucao
        (id, agente, rotulo, modo, semente, estado, criada_em, terminada_em)
    VALUES
        ('00000000-0000-0000-0000-000000000001', 'm:um', 'r', 'simulado', 1, 'concluida',
         '2026-01-01Z', '2026-01-02Z'),
        ('00000000-0000-0000-0000-000000000002', 'm:dois', NULL, 'simulado', 2, 'falhou',
         '2026-01-01Z', '2026-01-02Z'),
        ('00000000-0000-0000-0000-000000000003', 'm:tres', NULL, 'simulado', 3, 'rodando',
         '2026-01-01Z', NULL);

    INSERT INTO conversa
        (id, execucao_id, cenario_versao_id, ordem, semente, encerramento, estado_final, erro)
    SELECT gen_random_uuid(), e.id, v.id, v.id - 1, 9000000000 + v.id, 'satisfeito',
           '{"pedido": "ação"}', NULL
    FROM execucao e JOIN cenario_versao v ON e.semente = 1 OR v.id = 1;

    INSERT INTO turno (conversa_id, ordem, papel, texto, chamadas)
    SELECT id, 0, 'cliente', 'Olá', '[]' FROM conversa;
    INSERT INTO veredito (conversa_id, criterio_id, tipo, avaliador_versao, resultado, evidencia)
    SELECT id, 'c', 'texto', 'texto-1', 'passou', 'ok' FROM conversa;
"""


def _ir_para(motor: Engine, revisao: str) -> None:
    with motor.begin() as conexao:
        comando = command.upgrade if revisao == "head" else command.downgrade
        comando(config_alembic(conexao), revisao)


def _linhas(motor: Engine, consulta: str) -> list[tuple]:
    with motor.connect() as conexao:
        return [tuple(linha) for linha in conexao.execute(text(consulta))]


def _dados_da_fase_1(motor: Engine) -> list[list[tuple]]:
    return [
        _linhas(motor, consulta)
        for consulta in (
            "SELECT * FROM cenario_versao ORDER BY id",
            "SELECT id, execucao_id, cenario_versao_id, ordem, semente, encerramento, "
            "estado_final, erro, criada_em FROM conversa ORDER BY id",
            "SELECT * FROM turno ORDER BY id",
            "SELECT * FROM veredito ORDER BY id",
        )
    ]


@pytest.fixture
def motor_fase_1(motor_vazio):
    with motor_vazio.begin() as conexao:
        command.upgrade(config_alembic(conexao), "0001")
        conexao.exec_driver_sql(FASE_1)
    return motor_vazio


def test_migrar_preserva_os_dados_da_fase_1(motor_fase_1):
    antes = _dados_da_fase_1(motor_fase_1)
    assert [len(tabela) for tabela in antes] == [2, 4, 4, 4]
    migrar(motor_fase_1)
    assert _dados_da_fase_1(motor_fase_1) == antes

    execucoes = _linhas(
        motor_fase_1,
        "SELECT estado, repeticoes, teto, gasto, reservado, moeda, terminada_em IS NULL, "
        "motivo IS NULL FROM execucao ORDER BY id",
    )
    assert execucoes == [
        ("concluida", 1, None, 0, 0, "USD", False, True),
        ("falhou", 1, None, 0, 0, "USD", False, True),
        ("falhou", 1, None, 0, 0, "USD", True, False),
    ]
    lados = _linhas(motor_fase_1, "SELECT lado, agente FROM execucao_lado ORDER BY execucao_id")
    assert lados == [("A", "m:um"), ("A", "m:dois"), ("A", "m:tres")]
    tarefas = _linhas(
        motor_fase_1,
        "SELECT t.lado, t.repeticao, t.estado, t.tentativa, c.tentativa, "
        "(t.execucao_id, t.cenario_versao_id, t.ordem, t.semente) "
        "= (c.execucao_id, c.cenario_versao_id, c.ordem, c.semente) "
        "FROM tarefa t FULL JOIN conversa c ON c.tarefa_id = t.id",
    )
    assert tarefas == [("A", 1, "concluida", 1, 1, True)] * 4


def test_descer_e_subir_de_novo_preserva_as_conversas(motor_fase_1):
    antes = _dados_da_fase_1(motor_fase_1)
    migrar(motor_fase_1)
    with motor_fase_1.begin() as conexao:
        conexao.execute(text("UPDATE execucao SET estado = 'interrompida' WHERE semente = 3"))
    _ir_para(motor_fase_1, "0001")
    assert _dados_da_fase_1(motor_fase_1) == antes
    assert _linhas(motor_fase_1, "SELECT agente, estado FROM execucao ORDER BY id") == [
        ("m:um", "concluida"),
        ("m:dois", "falhou"),
        ("m:tres", "falhou"),
    ]
    _ir_para(motor_fase_1, "head")
    assert _dados_da_fase_1(motor_fase_1) == antes
    exigir_banco_pronto(motor_fase_1)


@pytest.mark.parametrize(
    "mudanca",
    [
        "INSERT INTO execucao_lado (execucao_id, lado, agente) "
        "SELECT id, 'B', 'm:b' FROM execucao WHERE semente = 1",
        "INSERT INTO tarefa (execucao_id, cenario_versao_id, lado, repeticao, ordem, semente, "
        "estado, tentativa) SELECT id, 1, 'A', 2, 50, 1, 'pendente', 0 "
        "FROM execucao WHERE semente = 1",
    ],
    ids=["lado B", "repetição 2"],
)
def test_descer_e_recusado_quando_perderia_conversas(motor_fase_1, mudanca):
    migrar(motor_fase_1)
    with motor_fase_1.begin() as conexao:
        conexao.execute(text(mudanca))
    antes = _dados_da_fase_1(motor_fase_1)
    with pytest.raises(CommandError, match="lado B ou repetição maior que 1"):
        _ir_para(motor_fase_1, "0001")
    assert _dados_da_fase_1(motor_fase_1) == antes
    exigir_banco_pronto(motor_fase_1)


FASE_2 = """
    INSERT INTO cenario_versao (cenario_id, numero, hash, conteudo) VALUES ('a', 1, 'h', '{}');

    INSERT INTO execucao (id, rotulo, modo, semente, estado, repeticoes, tempo_turno_s, teto,
                          gasto, reservado, moeda, precos)
    VALUES (gen_random_uuid(), 'ab', 'simulado', 1, 'concluida', 1, 60, 2.5, 0.00000001, 0, 'BRL',
            '{"m": ["1", "2"]}');
    INSERT INTO execucao_lado (execucao_id, lado, agente, modelo, max_entrada, max_saida)
    SELECT id, 'A', 'm:a', NULL, NULL, NULL FROM execucao
    UNION ALL SELECT id, 'B', 'm:b', 'm', 100, 50 FROM execucao;

    INSERT INTO tarefa (execucao_id, cenario_versao_id, lado, repeticao, ordem, semente, estado,
                        tentativa)
    SELECT l.execucao_id, v.id, l.lado, 1, (l.lado = 'B')::int, 7, 'concluida', 1
    FROM execucao_lado l, cenario_versao v;
    INSERT INTO conversa (id, execucao_id, cenario_versao_id, ordem, semente, encerramento,
                          estado_final, erro, tarefa_id, tentativa)
    SELECT gen_random_uuid(), execucao_id, cenario_versao_id, ordem, semente,
           CASE lado WHEN 'A' THEN 'satisfeito' ELSE 'erro_agente' END,
           CASE lado WHEN 'A' THEN '{"pedido": "ação"}' ELSE '{}' END::jsonb,
           CASE lado WHEN 'B' THEN 'ValueError' END, id, 1
    FROM tarefa;

    INSERT INTO turno (conversa_id, ordem, papel, texto, chamadas)
    SELECT id, 0, 'cliente', 'Olá', '[]'::jsonb FROM conversa
    UNION ALL
    SELECT id, 1, 'agente', 'Oi', '[{"nome": "f", "argumentos": {"n": 1.50}}]' FROM conversa;
    INSERT INTO veredito (conversa_id, criterio_id, tipo, avaliador_versao, resultado, evidencia)
    SELECT id, 'c', 'texto', 'texto@1', 'passou', 'ok' FROM conversa;
    INSERT INTO chamada (execucao_id, tarefa_id, tentativa, lado, papel, turno, modelo, estado,
                         reservado, custo, debitado, tokens_entrada, tokens_saida, latencia_ms)
    SELECT execucao_id, id, 1, lado, 'agente', 1, 'm', 'concluida', 0, 0.00000001, 0.00000001,
           3, 4, 5
    FROM tarefa;
"""
TABELAS_DA_FASE_2 = (
    "cenario_versao", "execucao", "execucao_lado", "tarefa", "conversa", "turno", "veredito",
    "chamada",
)  # fmt: skip
COLUNAS_DEPOIS_DA_FASE_2 = {
    "execucao": {"simulador": None, "regra": None},
    "execucao_lado": {"config": None},
    "conversa": {"simulador_invalido": None},
}


def _dados(motor: Engine, tabelas: tuple[str, ...]) -> dict[str, list[dict]]:
    """Todas as linhas, com todas as colunas que a tabela tiver. A ordem é a do id ou do lado."""
    return {
        tabela: [
            linha
            for (linha,) in _linhas(
                motor,
                f"SELECT to_jsonb(t) FROM {tabela} t ORDER BY to_jsonb(t)::text",  # noqa: S608
            )
        ]
        for tabela in tabelas
    }


def _dados_da_fase_2(motor: Engine) -> dict[str, list[dict]]:
    return _dados(motor, TABELAS_DA_FASE_2)


@pytest.fixture
def motor_fase_2(motor_vazio):
    with motor_vazio.begin() as conexao:
        command.upgrade(config_alembic(conexao), "0002")
        conexao.exec_driver_sql(FASE_2)
    return motor_vazio


def test_migrar_preserva_os_dados_da_fase_2_e_descer_tambem(motor_fase_2):
    antes = _dados_da_fase_2(motor_fase_2)
    assert [len(linhas) for linhas in antes.values()] == [1, 1, 2, 2, 2, 4, 2, 2]
    esperado = {
        tabela: [linha | COLUNAS_DEPOIS_DA_FASE_2.get(tabela, {}) for linha in linhas]
        for tabela, linhas in antes.items()
    }

    migrar(motor_fase_2)
    assert _dados_da_fase_2(motor_fase_2) == esperado
    exigir_banco_pronto(motor_fase_2)

    _ir_para(motor_fase_2, "0002")
    assert _dados_da_fase_2(motor_fase_2) == antes
    _ir_para(motor_fase_2, "head")
    assert _dados_da_fase_2(motor_fase_2) == esperado


def test_descer_devolve_a_estrutura_da_fase_2(motor_fase_2):
    antes = _estrutura(motor_fase_2)
    migrar(motor_fase_2)
    assert _estrutura(motor_fase_2) != antes
    _ir_para(motor_fase_2, "0002")
    assert _estrutura(motor_fase_2) == antes


@pytest.mark.parametrize(
    "mudanca",
    ["modo = 'llm'", "simulador = '{}'", "modo = 'outro', simulador = '{}'"],
    ids=["llm sem simulador", "simulador sem llm", "modo desconhecido"],
)
def test_modo_e_simulador_precisam_combinar(motor_fase_2, mudanca):
    migrar(motor_fase_2)
    regra = pytest.raises(IntegrityError, match="ck_execucao_(modo|simulador)")
    with regra, motor_fase_2.begin() as conexao:
        conexao.execute(text(f"UPDATE execucao SET {mudanca}"))  # noqa: S608
    with motor_fase_2.begin() as conexao:
        conexao.execute(text("UPDATE execucao SET modo = 'llm', simulador = '{}'"))


def test_descer_da_0003_e_recusado_quando_perderia_dados(motor_fase_2):
    with motor_fase_2.begin() as conexao:
        command.upgrade(config_alembic(conexao), "0003")
    for mudanca in (
        "UPDATE execucao SET modo = 'llm', simulador = '{}'",
        "UPDATE execucao_lado SET config = '{}' WHERE lado = 'B'",
        "UPDATE conversa SET encerramento = 'erro_simulador'",
        "UPDATE conversa SET estado_final = NULL",
        "UPDATE conversa SET simulador_invalido = '[]'",
        "UPDATE turno SET chamadas = NULL WHERE papel = 'agente'",
        "INSERT INTO leitura_simulador (conversa_id, invalido) SELECT id, false FROM conversa",
    ):
        with motor_fase_2.connect() as conexao:
            conexao.execute(text(mudanca))
            with pytest.raises(CommandError, match="Nada foi alterado"):
                command.downgrade(config_alembic(conexao), "0002")
            # A recusa vem antes de qualquer mudança: a estrutura ainda é a da 0003.
            conexao.execute(text("SELECT simulador FROM execucao"))
            assert MigrationContext.configure(conexao).get_current_revision() == "0003"
            conexao.rollback()
    # Desfeitas as mudanças, a descida é aceita.
    _ir_para(motor_fase_2, "0002")


# Além da execução por roteiro da fase 2: uma por LLM, com agente remoto, e a leitura do autor.
FASE_3 = """
    INSERT INTO execucao (id, rotulo, modo, semente, estado, repeticoes, tempo_turno_s, teto,
                          gasto, reservado, moeda, motivo, simulador)
    VALUES (gen_random_uuid(), 'llm', 'llm', 2, 'interrompida', 1, 60, NULL, 0, 0, 'USD', 'parou',
            '{"url": "http://127.0.0.1:1/v1", "versao": "cliente@1"}');
    INSERT INTO execucao_lado (execucao_id, lado, agente, config)
    SELECT id, 'A', 'http', '{"tipo": "http"}' FROM execucao WHERE semente = 2;
    INSERT INTO tarefa (execucao_id, cenario_versao_id, lado, repeticao, ordem, semente, estado,
                        tentativa)
    SELECT e.id, v.id, 'A', r, r - 1, r, CASE r WHEN 3 THEN 'pendente' ELSE 'concluida' END,
           (r < 3)::int
    FROM execucao e, cenario_versao v, generate_series(1, 3) r WHERE e.semente = 2;
    INSERT INTO conversa (id, execucao_id, cenario_versao_id, ordem, semente, encerramento,
                          estado_final, erro, tarefa_id, tentativa, simulador_invalido)
    SELECT gen_random_uuid(), t.execucao_id, cenario_versao_id, ordem, t.semente,
           CASE repeticao WHEN 1 THEN 'desistiu' ELSE 'erro_simulador' END, NULL,
           CASE repeticao WHEN 2 THEN 'fora do ar' END, t.id, 1,
           CASE repeticao WHEN 1 THEN '[{"motivo": "repetiu"}]'::jsonb END
    FROM tarefa t JOIN execucao e ON e.id = t.execucao_id
    WHERE e.semente = 2 AND t.estado = 'concluida';
    INSERT INTO turno (conversa_id, ordem, papel, texto, chamadas)
    SELECT id, 0, 'agente', 'Olá', NULL FROM conversa WHERE encerramento = 'desistiu';
    INSERT INTO leitura_simulador (conversa_id, invalido, observacao)
    SELECT id, true, 'esqueceu o objetivo' FROM conversa WHERE encerramento = 'desistiu';
"""
TABELAS_DA_FASE_3 = (*TABELAS_DA_FASE_2, "leitura_simulador")


def _colunas_e_gatilhos(motor: Engine) -> list[list[tuple]]:
    return [
        _linhas(motor, consulta)
        for consulta in (
            "SELECT table_name, column_name, ordinal_position, data_type, is_nullable, "
            "column_default FROM information_schema.columns "
            "WHERE table_schema = 'public' ORDER BY 1, 2",
            "SELECT tgrelid::regclass::text, pg_get_triggerdef(oid) FROM pg_trigger "
            "WHERE NOT tgisinternal ORDER BY 1, 2",
            "SELECT proname, prosrc FROM pg_proc "
            "WHERE pronamespace = 'public'::regnamespace ORDER BY 1",
        )
    ]


@pytest.fixture
def motor_fase_3(motor_fase_2):
    with motor_fase_2.begin() as conexao:
        command.upgrade(config_alembic(conexao), "0003")
        conexao.exec_driver_sql(FASE_3)
    return motor_fase_2


def test_subir_descer_e_subir_preserva_os_dados_da_fase_3(motor_fase_3):
    def tudo():
        return _dados(motor_fase_3, TABELAS_DA_FASE_3)

    antes = tudo()
    assert [len(linhas) for linhas in antes.values()] == [1, 2, 3, 5, 4, 5, 2, 2, 1]
    estrutura = _estrutura(motor_fase_3), _colunas_e_gatilhos(motor_fase_3)
    esperado = antes | {"execucao": [linha | {"regra": None} for linha in antes["execucao"]]}

    migrar(motor_fase_3)
    assert tudo() == esperado
    exigir_banco_pronto(motor_fase_3)
    subida = _estrutura(motor_fase_3), _colunas_e_gatilhos(motor_fase_3)
    assert subida != estrutura

    _ir_para(motor_fase_3, "0003")
    assert tudo() == antes
    assert (_estrutura(motor_fase_3), _colunas_e_gatilhos(motor_fase_3)) == estrutura

    _ir_para(motor_fase_3, "head")
    assert tudo() == esperado
    assert _estrutura(motor_fase_3) == subida[0]
    assert _colunas_e_gatilhos(motor_fase_3)[1:] == subida[1][1:]


COM_REGRA = """
    INSERT INTO execucao (id, modo, semente, estado, repeticoes, tempo_turno_s, gasto, reservado,
                          moeda, regra)
    VALUES (gen_random_uuid(), 'simulado', 9, 'rodando', 1, 60, 0, 0, 'USD', '{"margem_pp": 10}')
"""


def test_descer_da_0004_e_recusado_quando_ha_regra(motor_fase_3):
    migrar(motor_fase_3)
    with motor_fase_3.begin() as conexao:
        conexao.execute(text(COM_REGRA))
    antes = _dados(motor_fase_3, TABELAS_DA_FASE_3)
    estrutura = _estrutura(motor_fase_3), _colunas_e_gatilhos(motor_fase_3)
    with pytest.raises(CommandError, match="regra da comparação.*Nada foi alterado"):
        _ir_para(motor_fase_3, "0003")
    assert _dados(motor_fase_3, TABELAS_DA_FASE_3) == antes
    assert (_estrutura(motor_fase_3), _colunas_e_gatilhos(motor_fase_3)) == estrutura
    exigir_banco_pronto(motor_fase_3)


def test_banco_recusa_mudar_a_regra_e_aceita_o_resto(motor_fase_3):
    migrar(motor_fase_3)
    with motor_fase_3.begin() as conexao:
        conexao.execute(text(COM_REGRA))
    antes = _linhas(motor_fase_3, "SELECT semente, regra::text FROM execucao ORDER BY 1")
    for mudanca in (
        "regra = '{\"margem_pp\": 20}' WHERE semente = 9",
        "regra = '{\"margem_pp\": 10.0}' WHERE semente = 9",
        "regra = NULL WHERE semente = 9",
        "estado = 'concluida', regra = '{}' WHERE semente = 9",
        "regra = '{\"margem_pp\": 10}' WHERE semente = 1",  # preencher uma execução antiga
        "regra = '{\"margem_pp\": 10}'",
    ):
        with pytest.raises(IntegrityError, match="imutável"), motor_fase_3.begin() as conexao:
            conexao.exec_driver_sql(f"UPDATE execucao SET {mudanca}")  # noqa: S608
    with motor_fase_3.begin() as conexao:
        conexao.execute(text("UPDATE execucao SET estado = 'interrompida', gasto = 1"))
        # Regravar o mesmo valor não é mudança.
        conexao.execute(text("UPDATE execucao SET regra = regra, motivo = 'm'"))
    assert _linhas(motor_fase_3, "SELECT semente, regra::text FROM execucao ORDER BY 1") == antes
    assert _linhas(motor_fase_3, "SELECT DISTINCT estado, gasto, motivo FROM execucao") == [
        ("interrompida", 1, "m")
    ]


RODADA = """
    INSERT INTO rodada_rotulo (id, execucao_id, criterio, pergunta, anotador)
    SELECT gen_random_uuid(), id, 'claro', 'Está claro?', 'autor' FROM execucao WHERE semente = 2
"""
ROTULO = """
    INSERT INTO rotulo_humano (rodada_id, ordem, conversa_id, resultado, rotulado_em)
    SELECT r.id, 1, c.id, 'passou', now() FROM rodada_rotulo r
    JOIN conversa c ON c.execucao_id = r.execucao_id AND c.encerramento = 'desistiu'
"""
TABELAS_DA_0005 = ("rodada_rotulo", "rotulo_humano")


@pytest.fixture
def motor_0004(motor_fase_3):
    """Execuções por roteiro e por LLM, uma com regra, e a leitura do autor."""
    with motor_fase_3.begin() as conexao:
        command.upgrade(config_alembic(conexao), "0004")
        conexao.execute(text(COM_REGRA))
    return motor_fase_3


def _retrato(motor: Engine) -> tuple:
    return _dados(motor, TABELAS_DA_FASE_3), _estrutura(motor), _colunas_e_gatilhos(motor)


def test_subir_descer_e_subir_da_0004_preserva_tudo(motor_0004):
    antes = _retrato(motor_0004)
    assert [len(linhas) for linhas in antes[0].values()] == [1, 3, 3, 5, 4, 5, 2, 2, 1]
    migrar(motor_0004)
    exigir_banco_pronto(motor_0004)
    subida = _retrato(motor_0004)
    assert subida[0] == antes[0]
    assert set(antes[1][0]) < set(subida[1][0]) and set(antes[1][1]) < set(subida[1][1])
    for velho, novo in zip(antes[2], subida[2], strict=True):
        assert set(velho) < set(novo)  # só tabelas novas: nada do que existia mudou

    _ir_para(motor_0004, "0004")
    assert _retrato(motor_0004) == antes
    _ir_para(motor_0004, "head")
    assert _retrato(motor_0004) == subida


@pytest.mark.parametrize("comandos", [[RODADA], [RODADA, ROTULO]], ids=["rodada", "rótulo"])
def test_descer_da_0005_e_recusado_quando_ha_rodada(motor_0004, comandos):
    migrar(motor_0004)
    with motor_0004.begin() as conexao:
        for comando in comandos:
            conexao.execute(text(comando))
    antes = _retrato(motor_0004), _dados(motor_0004, TABELAS_DA_0005)
    assert [len(linhas) for linhas in antes[1].values()] == [1, len(comandos) - 1]
    for destino in ("0004", "0003"):
        with pytest.raises(CommandError, match="rodadas de rótulos.*Nada foi alterado"):
            _ir_para(motor_0004, destino)
    assert (_retrato(motor_0004), _dados(motor_0004, TABELAS_DA_0005)) == antes
    exigir_banco_pronto(motor_0004)


@pytest.mark.parametrize(
    ("comando", "regra"),
    [
        ("UPDATE rotulo_humano SET resultado = 'bom'", "ck_rotulo_humano_resultado"),
        ("UPDATE rotulo_humano SET resultado = NULL", "ck_rotulo_humano_rotulado_em"),
        ("UPDATE rotulo_humano SET rotulado_em = NULL", "ck_rotulo_humano_rotulado_em"),
        (ROTULO, "pk_rotulo_humano"),
        (ROTULO.replace("r.id, 1", "r.id, 2"), "uq_rotulo_humano_rodada_id_conversa_id"),
        (ROTULO.replace("r.id, 1", "r.id, 0"), "ck_rotulo_humano_ordem"),
        (RODADA, "uq_rodada_rotulo_execucao_id_criterio_anotador"),
        (RODADA.replace("'claro'", "'Não claro'"), "ck_rodada_rotulo_criterio"),
        (RODADA.replace("'autor'", "'ana@exemplo.com'"), "ck_rodada_rotulo_anotador"),
        (RODADA.replace("'autor'", "'Ana Exemplo'"), "ck_rodada_rotulo_anotador"),
        (RODADA.replace("'autor'", "E'autor\\n'"), "ck_rodada_rotulo_anotador"),
        (RODADA.replace("'Está claro?'", "''"), "ck_rodada_rotulo_pergunta"),
        ("UPDATE rodada_rotulo SET pergunta = 'Outra?'", "rodada de rótulos é imutável"),
        ("UPDATE rotulo_humano SET ordem = 2", "rodada de rótulos é imutável"),
        ("DELETE FROM conversa WHERE encerramento = 'desistiu'", "fk_"),
        ("DELETE FROM rodada_rotulo", "fk_rotulo_humano_rodada_id"),
    ],
)
def test_banco_recusa_rodada_ou_rotulo_invalido(motor_0004, comando, regra):
    migrar(motor_0004)
    with motor_0004.begin() as conexao:
        conexao.execute(text(RODADA))
        conexao.execute(text(ROTULO))
    antes = _dados(motor_0004, TABELAS_DA_0005)
    with pytest.raises(IntegrityError, match=regra), motor_0004.begin() as conexao:
        conexao.exec_driver_sql(comando)
    assert _dados(motor_0004, TABELAS_DA_0005) == antes


# Outra pessoa, com uma resposta dada e outra por dar: a rodada parada no meio.
RODADA_PELA_METADE = """
    INSERT INTO rodada_rotulo (id, execucao_id, criterio, pergunta, anotador)
    SELECT gen_random_uuid(), id, 'claro', 'Está claro?', 'outra-pessoa'
    FROM execucao WHERE semente = 2;
    INSERT INTO rotulo_humano (rodada_id, ordem, conversa_id, resultado, observacao, rotulado_em)
    SELECT r.id, row_number() OVER (ORDER BY c.encerramento), c.id,
           CASE c.encerramento WHEN 'desistiu' THEN 'falhou' END,
           CASE c.encerramento WHEN 'desistiu' THEN 'faltou o preço' END,
           CASE c.encerramento WHEN 'desistiu' THEN now() END
    FROM rodada_rotulo r JOIN conversa c ON c.execucao_id = r.execucao_id
    WHERE r.anotador = 'outra-pessoa'
"""
JULGAMENTO = """
    INSERT INTO julgamento (conversa_id, criterio, pergunta, versao_juiz, modelo, digest_modelo,
                            configuracao, resultado, trecho, turno, motivo_recusa, tentativas,
                            latencia_ms)
    SELECT id, 'claro', 'Está claro?', 'juiz@1-a', 'modelo', repeat('a', 64), '{"semente": 1}',
           'passou', 'Olá', 1, NULL, 1, 10
    FROM conversa WHERE encerramento = 'desistiu'
"""
RECUSADO = JULGAMENTO.replace("'passou', 'Olá', 1, NULL", "NULL, NULL, NULL, 'sem trecho'")


@pytest.fixture
def motor_0005(motor_0004):
    """A 0004 da fixture anterior com duas rodadas de rótulos, uma delas pela metade."""
    with motor_0004.begin() as conexao:
        command.upgrade(config_alembic(conexao), "0005")
        for comando in (RODADA, ROTULO, RODADA_PELA_METADE):
            conexao.exec_driver_sql(comando)
    return motor_0004


def test_subir_descer_e_subir_da_0005_preserva_leituras_e_rotulos(motor_0005):
    def tudo():
        return _retrato(motor_0005), _dados(motor_0005, TABELAS_DA_0005)

    antes = tudo()
    assert len(antes[0][0]["leitura_simulador"]) == 1
    rotulos = antes[1]["rotulo_humano"]
    assert len(antes[1]["rodada_rotulo"]) == 2
    assert sorted(str(r["resultado"]) for r in rotulos) == ["None", "falhou", "passou"]
    migrar(motor_0005)
    exigir_banco_pronto(motor_0005)
    subida = tudo()
    assert (subida[0][0], subida[1]) == (antes[0][0], antes[1])
    for velho, novo in zip(
        (*antes[0][1], *antes[0][2]), (*subida[0][1], *subida[0][2]), strict=True
    ):
        assert set(velho) < set(novo)  # só a tabela nova: nada do que existia mudou

    _ir_para(motor_0005, "0005")
    assert tudo() == antes
    _ir_para(motor_0005, "head")
    assert tudo() == subida


@pytest.mark.parametrize("comando", [JULGAMENTO, RECUSADO], ids=["aceito", "recusado"])
def test_descer_da_0006_e_recusado_quando_ha_julgamento(motor_0005, comando):
    migrar(motor_0005)
    with motor_0005.begin() as conexao:
        conexao.exec_driver_sql(comando)
    tabelas = (*TABELAS_DA_0005, "julgamento")
    antes = _retrato(motor_0005), _dados(motor_0005, tabelas)
    assert len(antes[1]["julgamento"]) == 1
    for destino in ("0005", "0004", "0003"):
        with pytest.raises(CommandError, match="julgamentos do juiz.*Nada foi alterado"):
            _ir_para(motor_0005, destino)
    assert (_retrato(motor_0005), _dados(motor_0005, tabelas)) == antes
    exigir_banco_pronto(motor_0005)


def test_sem_julgamento_a_descida_ainda_para_antes_de_perder_rotulo(motor_0005):
    migrar(motor_0005)
    antes = _retrato(motor_0005), _dados(motor_0005, TABELAS_DA_0005)
    with pytest.raises(CommandError, match="rodadas de rótulos.*Nada foi alterado"):
        _ir_para(motor_0005, "0004")
    # A 0006 já tinha descido nesta mesma transação, e voltou.
    assert (_retrato(motor_0005), _dados(motor_0005, TABELAS_DA_0005)) == antes
    assert _revisao(motor_0005) == CABECA


@pytest.mark.parametrize(
    ("comando", "regra"),
    [
        (JULGAMENTO.replace("'Olá'", "NULL"), "ck_julgamento_resposta"),
        (JULGAMENTO.replace("'Olá', 1", "'Olá', NULL"), "ck_julgamento_resposta"),
        (JULGAMENTO.replace("'Olá'", "''"), "ck_julgamento_trecho"),
        (JULGAMENTO.replace("'Olá', 1", "'Olá', 0"), "ck_julgamento_turno"),
        (JULGAMENTO.replace("'passou'", "NULL"), "ck_julgamento_resposta"),
        (JULGAMENTO.replace("'passou'", "'bom'"), "ck_julgamento_resultado"),
        (RECUSADO.replace("'sem trecho'", "NULL"), "ck_julgamento_resposta"),
        (RECUSADO.replace("'sem trecho'", "''"), "ck_julgamento_motivo_recusa"),
        (RECUSADO.replace("NULL, NULL, NULL", "'falhou', NULL, NULL"), "ck_julgamento_resposta"),
        (RECUSADO.replace("NULL, NULL, NULL", "NULL, 'Olá', NULL"), "ck_julgamento_resposta"),
        (JULGAMENTO.replace("'juiz@1-a'", "''"), "ck_julgamento_versao_juiz"),
        (JULGAMENTO.replace("'Está claro?'", "''"), "ck_julgamento_pergunta"),
        (JULGAMENTO.replace("'claro'", "'Não claro'"), "ck_julgamento_criterio"),
        (JULGAMENTO.replace("'modelo'", "''"), "ck_julgamento_modelo"),
        (JULGAMENTO.replace("repeat('a', 64)", "'abc'"), "ck_julgamento_digest_modelo"),
        (JULGAMENTO.replace('{"semente": 1}', "[]"), "ck_julgamento_configuracao"),
        (JULGAMENTO.replace("NULL, 1, 10", "NULL, -1, 10"), "ck_julgamento_tentativas"),
        (JULGAMENTO.replace("NULL, 1, 10", "NULL, 1, -1"), "ck_julgamento_latencia_ms"),
        (JULGAMENTO, "uq_julgamento_conversa_id_criterio_versao_juiz"),
        ("DELETE FROM conversa WHERE encerramento = 'desistiu'", "fk_"),
    ],
)
def test_banco_recusa_julgamento_invalido(motor_0005, comando, regra):
    migrar(motor_0005)
    with motor_0005.begin() as conexao:
        conexao.exec_driver_sql(JULGAMENTO)
        # Outra versão, recusada: convive com a primeira.
        conexao.exec_driver_sql(RECUSADO.replace("juiz@1-a", "juiz@1-b"))
    antes = _dados(motor_0005, ("julgamento",))
    assert len(antes["julgamento"]) == 2
    # Sem o par repetido, só a regra procurada pode recusar.
    if comando != JULGAMENTO:
        comando = comando.replace("juiz@1-a", "juiz@1-c")
    with pytest.raises(IntegrityError, match=regra), motor_0005.begin() as conexao:
        conexao.exec_driver_sql(comando)
    assert _dados(motor_0005, ("julgamento",)) == antes


def test_julgamento_nao_muda_em_nenhuma_coluna(motor_0005):
    migrar(motor_0005)
    with motor_0005.begin() as conexao:
        conexao.exec_driver_sql(JULGAMENTO)
    antes = _dados(motor_0005, ("julgamento",))
    colunas = [coluna.name for coluna in Base.metadata.tables["julgamento"].columns]
    colunas.remove("id")  # o próprio banco recusa: é gerada por ele
    for coluna in colunas:
        with pytest.raises(IntegrityError, match="imutável"), motor_0005.begin() as conexao:
            conexao.exec_driver_sql(f"UPDATE julgamento SET {coluna} = {coluna}")  # noqa: S608
    assert _dados(motor_0005, ("julgamento",)) == antes


@pytest.mark.parametrize("valor", ["null", "[]", "10", '"regra"'])
def test_regra_precisa_ser_um_objeto_json(motor_fase_2, valor):
    migrar(motor_fase_2)
    comando = COM_REGRA.replace('{"margem_pp": 10}', valor)
    with pytest.raises(IntegrityError, match="ck_execucao_regra"), motor_fase_2.begin() as conexao:
        conexao.exec_driver_sql(comando)


@pytest.mark.parametrize("valor", ["-0.00000001", "'NaN'"])
@pytest.mark.parametrize("coluna", ["teto", "gasto", "reservado"])
def test_dinheiro_invalido_e_recusado(motor_fase_1, coluna, valor):
    migrar(motor_fase_1)
    with pytest.raises(IntegrityError, match=f"ck_execucao_{coluna}"), motor_fase_1.begin() as c:
        c.execute(text(f"UPDATE execucao SET {coluna} = {valor}"))  # noqa: S608


@pytest.mark.parametrize(
    "comando",
    [
        "UPDATE cenario_versao SET conteudo = '{}'",
        "DELETE FROM cenario_versao",
        "TRUNCATE cenario_versao CASCADE",
    ],
)
def test_versao_de_cenario_e_imutavel(sessao, comando):
    sessao.add(CenarioVersao(cenario_id="imutavel", numero=1, hash="h", conteudo={"x": 1}))
    sessao.commit()
    with pytest.raises(IntegrityError, match="imutável"):
        sessao.execute(text(comando))
    sessao.rollback()
    assert sessao.query(CenarioVersao).filter_by(cenario_id="imutavel").one().conteudo == {"x": 1}


def test_banco_pronto(motor):
    exigir_banco_pronto(motor)


def test_banco_nao_migrado_orienta_a_migrar(motor_vazio):
    with pytest.raises(ErroBanco, match="crivo banco migrar"):
        exigir_banco_pronto(motor_vazio)


def test_versao_anterior_so_passa_no_comando_que_a_aceita(motor_vazio):
    with motor_vazio.begin() as conexao:
        command.upgrade(config_alembic(conexao), "0003")
    for desde in ("0002", "0003"):
        exigir_banco_pronto(motor_vazio, desde=desde)
    for desde in (None, "0004"):
        with pytest.raises(ErroBanco, match="crivo banco migrar"):
            exigir_banco_pronto(motor_vazio, desde=desde)
    assert _revisao(motor_vazio) == "0003"  # conferir não migra
    migrar(motor_vazio)
    exigir_banco_pronto(motor_vazio, desde="0002")


@pytest.mark.parametrize("versao", [None, "9999"])
def test_banco_vazio_ou_de_versao_desconhecida_nunca_passa(motor_vazio, versao):
    if versao:
        with motor_vazio.begin() as conexao:
            command.upgrade(config_alembic(conexao), "0003")
            conexao.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": versao})
    with pytest.raises(ErroBanco, match="crivo banco migrar"):
        exigir_banco_pronto(motor_vazio, desde="0003")


def test_so_resumo_e_gravar_leitura_aceitam_a_0004(monkeypatch, tmp_path):
    pedidas = []

    def parar(_motor, *, desde=None):
        pedidas.append(desde)
        raise ErroBanco("parou")

    monkeypatch.setattr(cli, "exigir_banco_pronto", parar)
    monkeypatch.setenv("CRIVO_BANCO_URL", "postgresql+psycopg://crivo:x@127.0.0.1:1/crivo")
    id_ = "00000000-0000-0000-0000-000000000001"
    respostas = tmp_path / "r.yaml"
    respostas.write_text(
        f"execucao: {id_}\nconversas: [{{numero: 1, id: {id_}, simulador_invalido: false}}]\n",
        encoding="utf-8",
    )
    for comando in (
        ["resumo", id_],
        ["leitura", "gravar", str(respostas)],
        ["leitura", "preparar", id_],
        ["comparar", id_],
        ["retomar", id_],
        ["painel"],
    ):
        CliRunner().invoke(cli.app, comando)
    assert pedidas == ["0004", "0004", None, None, None, None]


@pytest.mark.parametrize("operacao", [exigir_banco_pronto, migrar])
def test_banco_inacessivel_nao_expoe_a_senha(operacao):
    motor = criar_motor(f"postgresql+psycopg://crivo:{SENHA}@127.0.0.1:1/crivo")
    with pytest.raises(ErroBanco) as erro:
        operacao(motor)
    mensagem = str(erro.value)
    assert "127.0.0.1:1" in mensagem
    assert "docker compose up -d --wait" in mensagem
    assert "s3nha" not in mensagem
    assert erro.value.__suppress_context__


@pytest.mark.parametrize("url", [f"{SENHA}", f"mysql://crivo:{SENHA}@127.0.0.1/crivo"])
def test_url_invalida_nao_expoe_a_senha(url):
    with pytest.raises(ErroBanco, match="CRIVO_BANCO_URL") as erro:
        criar_motor(url)
    assert "s3nha" not in str(erro.value)


def test_config_le_o_ambiente_e_esconde_a_senha(monkeypatch):
    url = f"postgresql+psycopg://crivo:{SENHA}@127.0.0.1/crivo"
    monkeypatch.setenv("CRIVO_BANCO_URL", url)
    config = Config.carregar()
    assert config.banco_url.get_secret_value() == url
    assert "s3nha" not in repr(config)


@pytest.mark.parametrize("valor", [None, ""])
def test_config_ausente_orienta_a_copiar_o_exemplo(monkeypatch, tmp_path, valor):
    monkeypatch.chdir(tmp_path)
    if valor is None:
        monkeypatch.delenv("CRIVO_BANCO_URL", raising=False)
    else:
        monkeypatch.setenv("CRIVO_BANCO_URL", valor)
    with pytest.raises(ErroConfiguracao, match=r"\.env\.example"):
        Config.carregar()


def test_limite_de_conexoes_do_motor(banco_url):
    motor = criar_motor(banco_url, conexoes=1)
    try:
        with motor.connect():
            assert motor.pool.size() == 1
            assert motor.pool.overflow() == 0  # nenhuma além do limite
            motor.pool._timeout = 0.1
            with pytest.raises(TimeoutError), motor.connect():
                pass
    finally:
        motor.dispose()


@pytest.mark.parametrize(
    ("mensagem", "falhas", "tentativas"),
    [
        ("Address already in use (0x00002740/10048)", 2, 3),
        ("Address already in use (0x00002740/10048)", 99, 5),
        ("connection refused (0x0000274D/10061)", 99, 1),
    ],
)
def test_so_a_porta_local_ocupada_repete_a_conexao(
    banco_url, monkeypatch, mensagem, falhas, tentativas
):
    motor = criar_motor(banco_url)
    original, chamadas = motor.dialect.connect, []

    def conectar(*args, **opcoes):
        chamadas.append(1)
        if len(chamadas) <= falhas:
            raise motor.dialect.dbapi.OperationalError(mensagem)
        return original(*args, **opcoes)

    monkeypatch.setattr(motor.dialect, "connect", conectar)
    try:
        if falhas < tentativas:
            motor.connect().close()
        else:
            with pytest.raises(OperationalError):
                motor.connect()
    finally:
        motor.dispose()
    assert len(chamadas) == tentativas
