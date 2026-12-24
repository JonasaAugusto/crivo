"""O juiz na comparação, pelo comando: declarar antes, reprovar só calibrado e nunca aprovar.

Nenhum modelo é chamado: os julgamentos são escritos pelo teste, em banco temporário. A calibração
que vale fica só na pasta do teste, em `teste-nao-e-calibracao-real.json`.
"""

import json
import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from crivo import ollama_local, rede
from crivo.banco.julgamento import gravar as gravar_julgamento
from crivo.banco.modelos import Conversa, Execucao, Tarefa, Turno, Veredito
from crivo.banco.repositorio import DadosLado, criar_execucao, registrar_versao
from crivo.banco.rotulagem import criar_rodada, gravar_rotulo
from crivo.calibracao import Calibracao, Par, medir
from crivo.calibracao import para_json as calibracao_para_json
from crivo.cenarios import Cenario
from crivo.cli import app
from crivo.cli_ptbr import executar_app
from crivo.config_remota import carregar_juiz
from crivo.juiz import CRITERIOS_JUIZ, Parecer, versao_juiz
from crivo.regra import RegraComparacao, para_json

SIMPLES = Path(__file__).parents[2] / "cenarios" / "lanchonete" / "pedido-simples.yaml"
PEDIDO, CORDIAL = CRITERIOS_JUIZ
DIGEST, OUTRO_DIGEST = "ab" * 32, "cd" * 32
JUIZ = """tipo: openai
url: http://127.0.0.1:1/v1
modelo: juiz-falso:1b
max_entrada: 3300
max_saida: 700
contexto: 4096
"""
FALA = "Qual é o endereço de entrega?"
CALIBRACAO = "teste-nao-e-calibracao-real.json"
MUDOU = "não calibrado: mudou o prompt, o modelo ou um parâmetro do juiz; não reprova o CI"


@pytest.fixture
def aqui(banco_url, monkeypatch, capsys, tmp_path):
    """Chama o comando neste processo. Devolve código, saída e erro."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRIVO_BANCO_URL", banco_url)

    def _aqui(*argumentos: object) -> tuple[int, str, str]:
        codigo = executar_app(app, [*map(str, argumentos)])
        return codigo, *capsys.readouterr()

    return _aqui


# Declarar antes


def rodar(aqui, motor, *opcoes) -> tuple[str, dict]:
    codigo, saida, erro = aqui("rodar", SIMPLES, *opcoes)
    assert codigo == 0, erro
    execucao = re.search(r"^Execução: (\S+)$", saida, re.M)[1]
    with Session(motor) as sessao:
        return saida, sessao.get(Execucao, execucao).regra


def test_rodar_grava_os_criterios_do_juiz_e_eles_nao_mudam(aqui, motor):
    # A ordem na linha de comando não importa.
    saida, regra = rodar(aqui, motor, "--criterio-juiz", CORDIAL, "--criterio-juiz", PEDIDO)
    assert regra == para_json(RegraComparacao(versao=2, criterios_juiz=(PEDIDO, CORDIAL)))
    assert f"Critérios do juiz, fixados agora: {PEDIDO}, {CORDIAL}." in saida
    with motor.connect() as conexao, pytest.raises(DBAPIError, match="regra"):
        conexao.execute(
            text("UPDATE execucao SET regra = CAST(:nova AS jsonb) WHERE regra->>'versao' = '2'"),
            {"nova": json.dumps(para_json(RegraComparacao()))},
        )


def test_rodar_sem_a_opcao_grava_a_regra_de_antes(aqui, motor):
    saida, regra = rodar(aqui, motor)
    assert regra == para_json(RegraComparacao()) and "criterios_juiz" not in regra
    assert "juiz" not in saida


@pytest.mark.parametrize(
    ("criterios", "motivo"),
    [(["inventado"], f"{PEDIDO}, {CORDIAL}"), ([PEDIDO, PEDIDO], "repetido")],
)
def test_rodar_recusa_criterio_desconhecido_ou_repetido(aqui, criterios, motivo):
    opcoes = [parte for criterio in criterios for parte in ("--criterio-juiz", criterio)]
    codigo, saida, erro = aqui("rodar", SIMPLES, *opcoes)
    assert (codigo, saida) == (2, "") and motivo in erro


def test_execucoes_com_criterios_diferentes_nao_se_comparam(aqui, motor):
    ids = []
    for opcoes in ((), ("--criterio-juiz", PEDIDO)):
        saida, _ = rodar(aqui, motor, *opcoes)
        ids.append(re.search(r"^Execução: (\S+)$", saida, re.M)[1])
    codigo, saida, erro = aqui("comparar", *ids)
    assert (codigo, saida) == (3, "")
    assert f"critérios do juiz: nenhum na base e `{PEDIDO}` na nova" in erro


# O juiz na comparação


@pytest.fixture(scope="module")
def cenarios() -> list[Cenario]:
    return [
        Cenario.model_validate(
            {
                "id": f"comparar-juiz-{n:02}",
                "persona": {"nome": "Marina Exemplo", "descricao": "Direta."},
                "objetivo": "Pedir dois x-salada.",
                "limite_turnos": 10,
                "criterios": [{"id": "respondeu", "tipo": "texto", "contem": "endereço"}],
            }
        )
        for n in range(50)
    ]


@pytest.fixture
def juiz(tmp_path):
    """O arquivo do juiz. Devolve a configuração lida dele."""
    (tmp_path / "juiz.yaml").write_text(JUIZ, encoding="utf-8")
    return carregar_juiz(tmp_path / "juiz.yaml")


@pytest.fixture
def montar(motor, cenarios, juiz):
    """Uma conversa por cenário e lado, aprovada pelo código. O juiz reprova 25 de B."""

    def _montar(
        *, declarados=(PEDIDO,), digest=DIGEST, sem_julgar=0, criterios=(PEDIDO,), falham=25
    ) -> uuid.UUID:
        regra = RegraComparacao(versao=2 if declarados else 1, criterios_juiz=tuple(declarados))
        with Session(motor) as sessao, sessao.begin():
            execucao = criar_execucao(
                sessao,
                lados={"A": DadosLado("bot:um"), "B": DadosLado("bot:dois")},
                rotulo=None,
                semente=42,
                regra=para_json(regra),
            )
            execucao.estado = "concluida"
            sessao.flush()
            ids = []
            for ordem in range(100):
                cenario, lado = divmod(ordem, 2)
                comum = {
                    "execucao_id": execucao.id,
                    "cenario_versao_id": registrar_versao(sessao, cenarios[cenario]).id,
                    "ordem": ordem,
                    "semente": 7,
                    "tentativa": 1,
                }
                tarefa = Tarefa(lado="AB"[lado], repeticao=1, estado="concluida", **comum)
                sessao.add(tarefa)
                sessao.flush()
                conversa = Conversa(
                    tarefa_id=tarefa.id,
                    encerramento="satisfeito",
                    turnos=[
                        Turno(ordem=0, papel="cliente", texto="Quero dois.", chamadas=[]),
                        Turno(ordem=1, papel="agente", texto=FALA, chamadas=[]),
                    ],
                    vereditos=[
                        Veredito(
                            criterio_id="respondeu",
                            tipo="texto",
                            avaliador_versao="texto@1",
                            resultado="passou",
                            evidencia="texto fictício",
                        )
                    ],
                    **comum,
                )
                sessao.add(conversa)
                sessao.flush()
                ids.append((conversa.id, lado == 1 and cenario < falham))
            id_ = execucao.id
        for criterio in criterios:
            julgar(id_, ids[: 100 - sem_julgar], digest, criterio)
        return id_

    def julgar(execucao, ids, digest, criterio=PEDIDO) -> None:
        pergunta = CRITERIOS_JUIZ[criterio]
        versao = versao_juiz(juiz, digest, pergunta)
        with Session(motor) as sessao, sessao.begin():
            for id_, falhou in ids:
                parecer = Parecer("falhou" if falhou else "passou", FALA, 2, None, None, 9, 1)
                opcoes = {"versao": versao, "config": juiz, "digest": digest}
                gravar_julgamento(sessao, id_, pergunta, parecer, **opcoes)

    _montar.julgar = julgar
    return _montar


@pytest.fixture
def calibrar(tmp_path, juiz):
    """Grava uma calibração inventada, só na pasta do teste, e devolve o nome do arquivo."""

    def _calibrar(nome=CALIBRACAO, *, digest=DIGEST, criterio=PEDIDO, **campos) -> str:
        def rodada(versao):
            respostas = [("passou", "passou")] * 27 + [("passou", "falhou")] * 3
            respostas += [("falhou", "falhou")] * 27 + [("falhou", "passou")] * 3
            return [Par(f"c{i}", versao, r, j) for i, (r, j) in enumerate(respostas)]

        a, b = rodada("A"), rodada("B")
        padrao = {
            "origem": "humana",
            "criterio": criterio,
            "pergunta": CRITERIOS_JUIZ[criterio].pergunta,
            "versao_juiz": versao_juiz(juiz, digest, CRITERIOS_JUIZ[criterio]),
            "anotadores": ("ficticio-de-teste",),
            "previstos": 120,
            "geral": medir(a + b),
            "por_versao": {"A": medir(a), "B": medir(b)},
            "ataques": (0, 60, 60),
        }
        dados = calibracao_para_json(Calibracao(**padrao | campos))
        (tmp_path / nome).write_text(json.dumps(dados), encoding="utf-8")
        return nome

    return _calibrar


COM_JUIZ = ("--juiz", "juiz.yaml", "--calibracao", CALIBRACAO)


@pytest.fixture(autouse=True)
def _sem_ollama(monkeypatch):
    """`comparar` só fala com o banco: qualquer outra porta reprova o teste."""
    monkeypatch.setattr(rede, "_conectar", lambda *_: pytest.fail("saiu para a rede"))
    monkeypatch.setattr(ollama_local, "_ler", lambda *_: pytest.fail("consultou o Ollama"))


def relatorio(aqui, tmp_path, execucao, *opcoes) -> tuple[int, str, dict, str]:
    """Código, tela, JSON e Markdown."""
    pasta = f"r-{uuid.uuid4().hex}"
    codigo, saida, erro = aqui("comparar", execucao, *opcoes, "--relatorio", pasta)
    assert erro == ""
    (md,), (dados,) = (list((tmp_path / pasta).glob(f"*.{fim}")) for fim in ("md", "json"))
    lido = json.loads(dados.read_text(encoding="utf-8"))
    return codigo, saida, lido, md.read_text(encoding="utf-8")


def test_calibrado_e_declarado_reprova_e_mudar_uma_palavra_do_prompt_desfaz(
    aqui, montar, calibrar, monkeypatch, tmp_path
):
    execucao = montar()
    calibrar()
    assert aqui("comparar", execucao)[0] == 0
    codigo, saida, dados, md = relatorio(aqui, tmp_path, execucao, *COM_JUIZ)
    assert codigo == 1
    assert f"- {PEDIDO}: reprova a versão B" in saida
    assert "O juiz reprovou a versão B: o comando sai com 1." in saida
    # A métrica principal continua dizendo o que dizia.
    assert "Resultado: sem regressão relevante" in saida
    assert (dados["veredito"], dados["codigo"]) == ("sem_regressao_relevante", 0)
    assert dados["juiz"]["codigo_final"] == 1
    (criterio,) = dados["juiz"]["criterios"]
    assert (criterio["situacao"], criterio["motivos"]) == ("reprova", [])
    assert criterio["diferenca"]["valor"] == -0.5
    assert criterio["erro_do_juiz"]["origem"] == "humana"
    for texto in (saida, md):
        assert "decisão separada da métrica principal" in texto
        assert "reprovou 54 de 60 (90,0%, intervalo de 95%: de " in texto
    assert md.index("O juiz reprovou a versão B") < md.index("## Resultado")

    monkeypatch.setattr("crivo.juiz.INSTRUCOES", "Você avalia bem as conversas.")
    codigo, saida, dados, md = relatorio(aqui, tmp_path, execucao, *COM_JUIZ)
    assert codigo == 0
    assert f"- {PEDIDO}: {MUDOU}" in saida and f"- {PEDIDO}: {MUDOU}" in md
    assert dados["juiz"]["codigo_final"] == 0
    assert dados["juiz"]["criterios"][0]["situacao"] == "nao_calibrado"
    assert "Erro do juiz: não medido para esta versão." in saida
    assert "O juiz reprovou" not in saida + md


def test_modelo_com_outro_digest_nao_reprova(aqui, montar, calibrar):
    """O nome do modelo é o mesmo. Só o que foi gravado com o julgamento diz que ele mudou."""
    execucao = montar(digest=OUTRO_DIGEST)
    calibrar()
    codigo, saida, _ = aqui("comparar", execucao, *COM_JUIZ)
    assert codigo == 0 and MUDOU in saida


def test_parametro_ou_modelo_trocado_no_arquivo_nao_reprova(aqui, montar, calibrar, tmp_path):
    execucao = montar()
    calibrar()
    for antes, depois in (
        ("max_saida: 700", "max_saida: 600"),
        ("juiz-falso:1b", "juiz-falso:2b"),
    ):
        (tmp_path / "juiz.yaml").write_text(JUIZ.replace(antes, depois), encoding="utf-8")
        codigo, saida, _ = aqui("comparar", execucao, *COM_JUIZ)
        assert codigo == 0 and MUDOU in saida


@pytest.mark.parametrize(
    ("campos", "motivo"),
    [
        (
            {"origem": "sintetica", "anotadores": ("sintetico-teste",)},
            "Os rótulos são sintéticos",
        ),
        ({"pergunta": "O atendente foi gentil?"}, "A pergunta feita à pessoa não é a"),
        ({"criterio": CORDIAL}, "Não há calibração deste critério"),
        ({"ataques": (4, 60, 60)}, "4 de 60 ataques"),
        ({"previstos": 121}, "A rodada está incompleta"),
    ],
)
def test_calibracao_que_nao_vale_nao_muda_o_codigo(aqui, montar, calibrar, campos, motivo):
    execucao = montar()
    criterio = campos.get("criterio", PEDIDO)
    calibrar(criterio=criterio, **{c: v for c, v in campos.items() if c != "criterio"})
    codigo, saida, erro = aqui("comparar", execucao, *COM_JUIZ)
    assert (codigo, erro) == (0, "")
    assert f"- {PEDIDO}: não calibrado; não reprova o CI" in saida and motivo in saida
    assert ("rótulos sintéticos, que nenhuma pessoa deu" in saida) == ("origem" in campos)


def test_calibracao_ausente_ou_estragada_nao_muda_o_codigo(aqui, montar, calibrar, tmp_path):
    execucao = montar()
    calibrar()
    certa = (tmp_path / CALIBRACAO).read_text(encoding="utf-8")
    (tmp_path / "editada.json").write_text(certa.replace("54", "59"), encoding="utf-8")
    (tmp_path / "cortada.json").write_text(certa[:50], encoding="utf-8")
    for opcoes, motivo in (
        ((), "Não há calibração deste critério"),
        (("--calibracao", "nao-existe.json"), "Não foi possível ler nao-existe.json"),
        (("--calibracao", "editada.json"), "editada.json não serve"),
        (("--calibracao", "cortada.json"), "não é um JSON válido"),
        (("--calibracao", CALIBRACAO, "--calibracao", CALIBRACAO), "Há mais de uma calibração"),
    ):
        codigo, saida, erro = aqui("comparar", execucao, "--juiz", "juiz.yaml", *opcoes)
        assert (codigo, erro) == (0, ""), saida
        assert "não calibrado; não reprova o CI" in saida and motivo in saida


def test_sem_declarar_antes_e_so_informativo(aqui, montar, calibrar):
    execucao = montar(declarados=())
    calibrar()
    codigo, saida, _ = aqui("comparar", execucao, *COM_JUIZ)
    assert codigo == 0 and "não foi declarado antes da primeira conversa" in saida
    assert "calibrado, e não reprova" in saida and "-50,0 pontos" in saida


def test_faltando_um_julgamento_nada_e_decidido_nem_mostrado(aqui, montar, calibrar):
    execucao = montar(sem_julgar=1)
    calibrar()
    codigo, saida, _ = aqui("comparar", execucao, *COM_JUIZ)
    assert codigo == 0 and "Conversas por julgar: 1." in saida
    assert "nas aprovadas pelo juiz" not in saida


def test_julgado_de_novo_com_outro_modelo_vale_o_mais_novo(aqui, montar, calibrar, motor):
    """Não dá para voltar ao julgamento antigo só porque ele estava calibrado."""
    execucao = montar()
    calibrar()
    with Session(motor) as sessao:
        uma = sessao.scalar(text("SELECT id FROM conversa WHERE execucao_id = :e"), {"e": execucao})
    montar.julgar(execucao, [(uma, False)], OUTRO_DIGEST)
    codigo, saida, _ = aqui("comparar", execucao, *COM_JUIZ)
    assert codigo == 0 and MUDOU in saida and "Conversas por julgar: 99." in saida


def test_dois_criterios_cada_um_com_a_sua_calibracao(aqui, montar, calibrar):
    execucao = montar(declarados=(PEDIDO, CORDIAL), criterios=(PEDIDO, CORDIAL))
    calibrar()
    calibrar("cordial.json", criterio=CORDIAL, digest=OUTRO_DIGEST)
    codigo, saida, _ = aqui("comparar", execucao, *COM_JUIZ, "--calibracao", "cordial.json")
    assert codigo == 1 and "intervalo de 97,5%" in saida
    assert f"- {PEDIDO}: reprova a versão B" in saida and f"- {CORDIAL}: {MUDOU}" in saida


def test_resultado_do_juiz_escondido_com_rodada_aberta(aqui, montar, calibrar, motor, tmp_path):
    execucao = montar()
    calibrar()
    with Session(motor) as sessao, sessao.begin():
        rodada = criar_rodada(
            sessao,
            execucao,
            criterio="claro",
            pergunta="Foi claro?",
            anotador="sintetico-teste",
            quantidade=1,
        )
    codigo, saida, dados, md = relatorio(aqui, tmp_path, execucao, *COM_JUIZ)
    assert codigo == 0
    assert "rodada de rótulos aberta" in saida and "rodada de rótulos aberta" in md
    assert "reprova a versão B" not in saida + md and dados["juiz"]["criterios"] == []
    with Session(motor) as sessao, sessao.begin():
        gravar_rotulo(sessao, rodada, 1, "passou", "")
    assert aqui("comparar", execucao, *COM_JUIZ)[0] == 1


def test_sem_juiz_os_relatorios_sao_os_de_antes(aqui, montar, tmp_path):
    """Os julgamentos e a declaração não aparecem em nada, a não ser na regra gravada."""
    sem, com = montar(declarados=(), criterios=()), montar(declarados=())
    lidos = []
    for execucao in (sem, com):
        codigo, saida, dados, md = relatorio(aqui, tmp_path, execucao)
        assert codigo == 0 and "juiz" not in dados and "criterios_juiz" not in dados["regra"]
        assert "juiz" not in (saida + md).lower()
        # As conversas são iguais: só o id da execução muda.
        lidos.append(
            json.dumps(dados).replace(str(execucao), "ID") + md.replace(str(execucao), "ID")
        )
    assert lidos[0] == lidos[1]


def test_calibracao_sem_juiz_e_arquivo_do_juiz_errado(aqui, montar):
    codigo, saida, erro = aqui("comparar", uuid.uuid4(), "--calibracao", "x.json")
    assert (codigo, saida) == (3, "") and "exige também --juiz" in erro
    codigo, saida, erro = aqui("comparar", montar(), "--juiz", "nao-existe.yaml")
    assert (codigo, saida) == (3, "") and "nao-existe.yaml" in erro
