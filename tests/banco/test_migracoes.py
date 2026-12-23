import pytest
from alembic import command
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError, TimeoutError
from sqlalchemy.orm import Session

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
COLUNAS_DA_FASE_3 = {
    "execucao": {"simulador": None},
    "execucao_lado": {"config": None},
    "conversa": {"simulador_invalido": None},
}


def _dados_da_fase_2(motor: Engine) -> dict[str, list[dict]]:
    """Todas as linhas, com todas as colunas que a tabela tiver. A ordem é a do id ou do lado."""
    return {
        tabela: [
            linha
            for (linha,) in _linhas(
                motor,
                f"SELECT to_jsonb(t) FROM {tabela} t ORDER BY to_jsonb(t)::text",  # noqa: S608
            )
        ]
        for tabela in TABELAS_DA_FASE_2
    }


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
        tabela: [linha | COLUNAS_DA_FASE_3.get(tabela, {}) for linha in linhas]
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
    migrar(motor_fase_2)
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
            assert MigrationContext.configure(conexao).get_current_revision() == CABECA
            conexao.rollback()
    # Desfeitas as mudanças, a descida é aceita.
    _ir_para(motor_fase_2, "0002")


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
