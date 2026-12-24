"""O comando `comparar` e `rodar --comparar`: códigos de saída, tela e arquivos."""

import json
import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from crivo import cli, clientes_medidos
from crivo.banco.modelos import Base, Conversa, Tarefa, Veredito
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.cenarios import Cenario
from crivo.cli import AVISO, AVISO_LLM, app
from crivo.cli_ptbr import executar_app
from crivo.clientes_medidos import ClienteMedido
from crivo.regra import RegraComparacao, para_json

REGRA = para_json(RegraComparacao())
SIMULADOR = {
    "modelo": "ficticio-1",
    "temperatura": 0.7,
    "contexto": 8192,
    "raciocinio": None,
    "versao_prompt": "cliente@1",
    "versao_verificador": "simulador@1",
}
MEDIDO = ClienteMedido(**SIMULADOR, medido_em="2026-12-24", execucoes=())


@pytest.fixture
def aqui(banco_url, monkeypatch, capsys, tmp_path):
    """Chama o comando neste processo, que é mais rápido. Devolve código, saída e erro."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRIVO_BANCO_URL", banco_url)

    def _aqui(*argumentos: object) -> tuple[int, str, str]:
        codigo = executar_app(app, [*map(str, argumentos)])
        return codigo, *capsys.readouterr()

    return _aqui


@pytest.fixture(scope="module")
def cenarios() -> list[Cenario]:
    return [
        Cenario.model_validate(
            {
                "id": f"cli-comparar-{n:02}",
                "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
                "objetivo": "Pedir dois x-salada.",
                "limite_turnos": 10,
                "criterios": [
                    {"id": "respondeu", "tipo": "texto", "contem": "ok", "critico": n < 1}
                ],
            }
        )
        for n in range(50)
    ]


@pytest.fixture
def gravar(motor, cenarios):
    """Uma conversa por cenário e lado. `falham` traz os cenários em que B reprova."""

    def _gravar(
        quantos=50,
        *,
        falham=(),
        pendentes=(),
        lados="AB",
        evidencia="texto fictício",
        agentes=("bot:um", "bot:dois"),
        **campos,
    ) -> uuid.UUID:
        with Session(motor) as sessao, sessao.begin():
            dados = {
                "lados": {
                    lado: DadosLado(agente) for lado, agente in zip(lados, agentes, strict=False)
                },
                "rotulo": None,
                "semente": 42,
                "regra": REGRA,
            }
            execucao = criar_execucao(sessao, **dados | campos)
            execucao.estado = "interrompida" if pendentes else "concluida"
            for posicao, cenario in enumerate(cenarios[:quantos]):
                versao = registrar_versao(sessao, cenario).id
                for lado in lados:
                    comum = {
                        "execucao_id": execucao.id,
                        "cenario_versao_id": versao,
                        "ordem": 2 * posicao + (lado == "B"),
                        "semente": 7,
                    }
                    pendente = posicao in pendentes
                    tarefa = Tarefa(
                        lado=lado,
                        repeticao=1,
                        estado="pendente" if pendente else "concluida",
                        tentativa=1,
                        **comum,
                    )
                    sessao.add(tarefa)
                    sessao.flush()
                    if pendente:
                        continue
                    falhou = lado == lados[-1] and posicao in falham
                    veredito = Veredito(
                        criterio_id="respondeu",
                        tipo="texto",
                        avaliador_versao="texto@1",
                        resultado="falhou" if falhou else "passou",
                        evidencia=evidencia,
                    )
                    sessao.add(
                        Conversa(
                            tarefa_id=tarefa.id,
                            tentativa=1,
                            encerramento="satisfeito",
                            vereditos=[veredito],
                            **comum,
                        )
                    )
            return execucao.id

    return _gravar


def retrato(motor) -> dict[str, list]:
    """Todas as linhas de todas as tabelas."""
    with motor.connect() as conexao:
        return {
            tabela.name: sorted(map(repr, conexao.execute(tabela.select())))
            for tabela in Base.metadata.sorted_tables
        }


def curto(execucao: uuid.UUID) -> str:
    return str(execucao)[:8]


@pytest.mark.parametrize(
    ("campos", "codigo", "motivos", "titulo"),
    [
        ({}, 0, [], "Resultado: sem regressão relevante"),
        ({"falham": range(5, 15)}, 1, [], "Resultado: a versão B piorou"),
        (
            {"quantos": 5},
            2,
            ["poucos_cenarios", "intervalo_largo"],
            "Resultado: não dá para afirmar",
        ),
        # Só pela média, com essa margem, B seria aprovada.
        (
            {"falham": [0], "regra": para_json(RegraComparacao(margem_pp=15))},
            2,
            ["falha_critica"],
            "Falhas críticas: 1 (1 nova)",
        ),
    ],
)
def test_cada_veredito_no_comando_real(
    crivo, motor, banco_url, tmp_path, gravar, campos, codigo, motivos, titulo
):
    execucao = gravar(**campos)
    antes = retrato(motor)
    processo = crivo("comparar", execucao, "--relatorio", "saida/nova", url=banco_url)
    assert processo.returncode == codigo, processo.stdout + processo.stderr
    assert processo.stderr == ""
    assert titulo in processo.stdout.splitlines()
    assert AVISO in processo.stdout
    assert retrato(motor) == antes

    pasta = tmp_path / "saida" / "nova"
    nome = f"comparacao-{curto(execucao)}"
    assert sorted(a.name for a in pasta.iterdir()) == [f"{nome}.json", f"{nome}.md"]
    assert f"Relatório: {Path('saida/nova') / nome}.md" in processo.stdout
    dados = json.loads((pasta / f"{nome}.json").read_text(encoding="utf-8"))
    assert (dados["motivos"], dados["codigo"]) == (motivos, codigo)
    assert dados["aviso"] == AVISO
    assert AVISO in (pasta / f"{nome}.md").read_text(encoding="utf-8")


def test_duas_execucoes_e_repetir_da_os_mesmos_arquivos(aqui, gravar, tmp_path):
    base, nova = gravar(lados="A"), gravar(lados="A", falham=range(5, 15))
    lidos = []
    for _ in range(2):
        assert aqui("comparar", base, nova, "--relatorio", "r")[0] == 1
        lidos.append({a.name: a.read_bytes() for a in (tmp_path / "r").iterdir()})
    nome = f"comparacao-{curto(base)}-{curto(nova)}"
    assert set(lidos[0]) == {f"{nome}.md", f"{nome}.json"}
    assert lidos[0] == lidos[1]
    assert "momentos diferentes" in lidos[0][f"{nome}.md"].decode()


def test_sem_relatorio_nada_e_gravado(aqui, gravar, tmp_path):
    codigo, saida, erro = aqui("comparar", gravar())
    assert (codigo, erro) == (0, "")
    assert "Relatório" not in saida
    assert list(tmp_path.iterdir()) == []


def recusado(resposta: tuple[int, str, str], pasta: Path) -> str:
    """Erro sai com 3, que não é regressão nem falta de conclusão, e sem relatório."""
    codigo, saida, erro = resposta
    assert (codigo, saida) == (3, ""), erro
    assert "Erro: " in erro
    assert "Traceback" not in erro
    assert not list(pasta.glob("**/comparacao-*"))
    return erro


def test_execucoes_incompativeis_dizem_o_que_difere(aqui, gravar, tmp_path):
    base, nova = gravar(lados="A"), gravar(49, lados="A", semente=43)
    erro = recusado(aqui("comparar", base, nova, "--relatorio", "r"), tmp_path)
    assert "- só na base: `cli-comparar-49`" in erro
    assert "- semente: 42 na base e 43 na nova" in erro


def test_id_errado_e_execucao_que_nao_existe(aqui, tmp_path):
    assert "não é um id de execução" in recusado(aqui("comparar", "abc"), tmp_path)
    assert "'BASE'" in recusado(aqui("comparar"), tmp_path)
    assert "opção inexistente" in recusado(aqui("comparar", "--margem", "5"), tmp_path)
    assert "não existe" in recusado(aqui("comparar", uuid.uuid4()), tmp_path)


def test_um_lado_so_pede_a_segunda_execucao(aqui, gravar, tmp_path):
    erro = recusado(aqui("comparar", gravar(2, lados="A")), tmp_path)
    assert "Informe também a segunda execução" in erro


def test_banco_fora_do_ar_nao_parece_regressao(aqui, monkeypatch, tmp_path):
    monkeypatch.setenv("CRIVO_BANCO_URL", "postgresql+psycopg://crivo:segredo@127.0.0.1:1/crivo")
    erro = recusado(aqui("comparar", uuid.uuid4()), tmp_path)
    assert "docker compose up" in erro
    assert "segredo" not in erro


def test_falha_nao_prevista_nao_parece_regressao(aqui, gravar, monkeypatch, tmp_path):
    def quebrar(entrada):
        raise RuntimeError("dado do cliente")

    monkeypatch.setattr(cli, "calcular", quebrar)
    erro = recusado(aqui("comparar", gravar(2)), tmp_path)
    assert "falha inesperada (RuntimeError em test_cli_comparar.py" in erro
    assert "dado do cliente" not in erro


def test_pasta_em_que_nao_se_grava(aqui, gravar, tmp_path):
    (tmp_path / "ocupado").write_text("", encoding="utf-8")
    codigo, _, erro = aqui("comparar", gravar(), "--relatorio", "ocupado")
    assert codigo == 3
    assert "Erro: Não foi possível gravar" in erro
    assert [a.name for a in tmp_path.iterdir()] == ["ocupado"]


def test_corte_no_meio_da_gravacao_preserva_o_relatorio_antigo(aqui, gravar, monkeypatch, tmp_path):
    execucao = gravar()
    aqui("comparar", execucao, "--relatorio", "r")
    antes = {a.name: a.read_bytes() for a in (tmp_path / "r").iterdir()}

    def falhar(self, destino):
        raise PermissionError

    monkeypatch.setattr(Path, "replace", falhar)
    assert aqui("comparar", execucao, "--relatorio", "r")[0] == 3
    assert {a.name: a.read_bytes() for a in (tmp_path / "r").iterdir()} == antes


def test_execucao_parada_diz_quanto_falta_e_nenhum_numero(aqui, gravar, tmp_path):
    execucao = gravar(pendentes=[3, 4], falham=range(5, 15))
    codigo, saida, _ = aqui("comparar", execucao, "--relatorio", "r")
    assert codigo == 2
    assert f"Faltam 4 conversas. Para continuar: crivo retomar {execucao}" in saida
    assert "Diferença" not in saida
    dados = json.loads((tmp_path / "r" / f"comparacao-{curto(execucao)}.json").read_bytes())
    assert (dados["motivos"], dados["diferenca"], dados["lados"]) == (["incompleta"], None, None)


def test_execucao_anterior_a_regra_mostra_numeros_sem_concluir(aqui, gravar):
    codigo, saida, _ = aqui("comparar", gravar(falham=range(5, 15), regra=None))
    assert codigo == 2
    assert "ATENÇÃO. Sem regra: " in saida
    assert "Diferença (B - A): -20,0 pontos percentuais, em 50 cenários" in saida


def test_cliente_por_llm_so_conclui_se_foi_medido(aqui, gravar, monkeypatch, tmp_path):
    execucao = gravar(modo="llm", simulador=SIMULADOR)
    codigo, saida, _ = aqui("comparar", execucao, "--relatorio", "r")
    assert codigo == 2
    assert "ATENÇÃO. Comparação não confiável: " in saida
    assert "Diferença (B - A): 0,0 pontos percentuais, em 50 cenários" in saida
    for arquivo in (tmp_path / "r").iterdir():
        assert AVISO_LLM in arquivo.read_text(encoding="utf-8")
    monkeypatch.setattr(clientes_medidos, "CLIENTES_MEDIDOS", (MEDIDO,))
    codigo, saida, _ = aqui("comparar", execucao)
    assert codigo == 0
    assert AVISO_LLM in saida


def test_texto_da_conversa_nao_comanda_o_ci_nem_o_relatorio(aqui, gravar, tmp_path):
    hostil = "x\n::error::falso\n##[error]falso ##vso[task.complete] <b>` [y](http://exemplo.test)"
    execucao = gravar(falham=[0], evidencia=hostil)
    codigo, saida, _ = aqui("comparar", execucao, "--relatorio", "r")
    assert codigo == 2
    relatorio = (tmp_path / "r" / f"comparacao-{curto(execucao)}.md").read_text(encoding="utf-8")
    dados = (tmp_path / "r" / f"comparacao-{curto(execucao)}.json").read_text(encoding="utf-8")
    for texto in (saida, relatorio, dados):
        assert "falso" in texto
        assert not re.search(r"^\s*::|##\w*\[", texto, re.M)
    assert "Evidência: ``x ::error::falso # #[error]falso" in relatorio
