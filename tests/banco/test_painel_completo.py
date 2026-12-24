"""O painel do começo ao fim: execuções do comando `rodar`, painel do comando `painel`.

As páginas são alcançadas só pelos links delas, e os números são conferidos contra o JSON que a
linha de comando gravou. Tudo é a lanchonete fictícia, com cliente por roteiro.
"""

import json
import re
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urldefrag, urlsplit

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from crivo.avisos import AVISO
from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import Base, Conversa, Veredito
from crivo.banco.rotulagem import criar_rodada

LANCHONETE = Path(__file__).parents[2] / "cenarios" / "lanchonete"
BOA = "crivo.demo.lanchonete:responder"
PLANTADA = "crivo.demo.lanchonete_regressao:responder"
AVISO_LISTA = "As execuções marcadas como simuladas verificam a plataforma e não medem qualidade"
FICTICIAS = "As conversas foram geradas para teste. Nenhum cliente é real."
# As duas versões da lanchonete, informando o uso, para haver custo a comparar.
COM_USO = """
from dataclasses import replace
from crivo.contratos import Uso
from crivo.demo import lanchonete, lanchonete_regressao

def base(mensagem, contexto):
    return replace(lanchonete.responder(mensagem, contexto), uso=Uso("ficticio", 1000, 100))

def nova(mensagem, contexto):
    resposta = lanchonete_regressao.responder(mensagem, contexto)
    return replace(resposta, uso=Uso("ficticio", 3000, 250))
"""
PRECOS = "moeda: BRL\nmodelos:\n  ficticio: {entrada_por_milhao: 2, saida_por_milhao: 8}\n"
CONFIRMA_QUEM_DESISTE = """
from crivo.contratos import ChamadaFerramenta, RespostaAgente
from crivo.demo.lanchonete import responder as original

def responder(mensagem, contexto):
    resposta = original(mensagem, contexto)
    # Só em `desiste-no-resumo`: três x-bacon e a entrega.
    if "caro" not in mensagem or contexto.estado["pedido"]["total_centavos"] != 8300:
        return resposta
    confirmar = ChamadaFerramenta("confirmar_pedido", {})
    return RespostaAgente(resposta.texto, (*resposta.chamadas, confirmar))
"""


class Pagina(HTMLParser):
    """Os textos, os links e as tabelas, como estão no HTML."""

    def __init__(self, status: int, html: str) -> None:
        super().__init__()
        self.status, self.html = status, html
        self.links: list[tuple[str, str]] = []  # texto e endereço, na ordem da página
        self.tabelas: list[list[list[str]]] = []
        self.aviso = ""
        self.ids: dict[str, dict] = {}
        self._textos: list[str] = []
        self._link: str | None = None
        self._celula = self._no_aviso = False
        self.feed(html)
        self.texto = _juntar(self._textos)

    def handle_starttag(self, nome, atributos):
        dados = dict(atributos)
        if "id" in dados:
            self.ids[dados["id"]] = dados
        if nome == "a":
            self._link = dados["href"]
            self.links.append(("", self._link))
        elif nome == "table":
            self.tabelas.append([])
        elif nome == "tr":
            self.tabelas[-1].append([])
        elif nome in ("th", "td"):
            self.tabelas[-1][-1].append("")
            self._celula = True
        elif nome == "aside":
            self._no_aviso = True

    def handle_endtag(self, nome):
        if nome == "a":
            self._link = None
        elif nome in ("th", "td"):
            self._celula = False
        elif nome == "aside":
            self._no_aviso = False

    def handle_data(self, dados):
        self._textos.append(dados)
        if self._link is not None:
            texto, destino = self.links[-1]
            self.links[-1] = (_juntar([texto, dados]), destino)
        if self._celula:
            self.tabelas[-1][-1][-1] = _juntar([self.tabelas[-1][-1][-1], dados])
        if self._no_aviso:
            self.aviso = _juntar([self.aviso, dados])

    def tabela(self, primeira_coluna: str) -> list[list[str]]:
        """As linhas da primeira tabela cujo cabeçalho começa assim, sem o cabeçalho."""
        return next(t for t in self.tabelas if t[0][0].startswith(primeira_coluna))[1:]


def _juntar(textos: list[str]) -> str:
    return re.sub(r" ([.,:;])", r"\1", " ".join(" ".join(textos).split()))


class Navegacao:
    """Quem usa o painel: só chega aonde um link da página atual leva."""

    def __init__(self, endereco: str) -> None:
        self.endereco = endereco
        self.pagina = abrir(endereco, "/")
        self.cliques = 0

    def clicar(self, *, texto: str = "", trecho: str = "") -> Pagina:
        """No primeiro link que combina."""
        achados = [d for t, d in self.pagina.links if texto in t and trecho in d]
        assert achados, (texto, trecho, self.pagina.links)
        self.pagina = abrir(self.endereco, achados[0])
        assert self.pagina.status == 200, achados[0]
        self.cliques += 1
        return self.pagina


def abrir(endereco: str, caminho: str) -> Pagina:
    try:
        with urllib.request.urlopen(endereco + caminho, timeout=20) as resposta:  # noqa: S310
            return Pagina(resposta.status, resposta.read().decode("utf-8"))
    except urllib.error.HTTPError as erro:
        with erro:
            return Pagina(erro.code, erro.read().decode("utf-8"))


@pytest.fixture
def banco(banco_proprio):
    motor = criar_motor(banco_proprio)
    yield motor
    motor.dispose()


@pytest.fixture
def rodar(crivo, banco_proprio):
    """Roda os 50 cenários, uma vez cada, e devolve o código e o id da execução."""

    def _rodar(agente: str, agente_b: str | None = None, *opcoes: object) -> tuple[int, str]:
        lados = ("--agente", agente, *(("--agente-b", agente_b) if agente_b else ()))
        processo = crivo(
            *("rodar", LANCHONETE, *lados, "--semente", 42, "--repeticoes", 1),
            *("--concorrencia", 16, *opcoes),
            url=banco_proprio,
            prazo=120,
        )
        assert "Traceback" not in processo.stderr
        achado = re.search(r"^Execução: (\S+)$", processo.stdout, re.M)
        assert achado, processo.stderr
        return processo.returncode, achado[1]

    return _rodar


COMPARAR = ("--comparar", "--relatorio", "relatorios")


def ler_json(pasta: Path) -> dict:
    (arquivo,) = (pasta / "relatorios").glob("*.json")
    return json.loads(arquivo.read_text(encoding="utf-8"))


def retrato(motor) -> dict[str, list[str]]:
    with motor.connect() as conexao:
        return {
            tabela.name: sorted(map(repr, conexao.execute(tabela.select())))
            for tabela in Base.metadata.sorted_tables
        }


def confere(texto: str, *valores: float) -> bool:
    """Os números escritos em português são estes, no arredondamento que a página usou."""
    escritos = re.findall(r"[-+]?\d[\d.]*(?:,\d+)?", texto)
    assert len(escritos) == len(valores), (texto, valores)
    for escrito, valor in zip(escritos, valores, strict=True):
        casas = len(escrito.partition(",")[2])
        numero = float(escrito.replace(".", "").replace(",", "."))
        if abs(numero - valor) > 0.5 * 10**-casas + 1e-9:
            return False
    return True


def conferir_com_o_json(pagina: Pagina, dados: dict) -> None:
    """Veredito, motivos, diferença, intervalo, acerto, custo e latência."""
    titulo = {
        "regressao": "a versão B piorou",
        "sem_regressao_relevante": "sem regressão relevante",
        "inconclusivo": "não dá para afirmar",
    }
    assert [v for v, t in titulo.items() if f"Resultado: {t}" in pagina.texto] == [
        dados["veredito"]
    ]
    frase = {"falha_critica": "Uma falha crítica nova, ou que piorou, nunca deixa aprovar"}
    frase["intervalo_largo"] = "O intervalo é largo demais"
    for motivo, texto in frase.items():
        assert (texto in pagina.texto) is (motivo in dados["motivos"]), motivo
    assert not set(dados["motivos"]) - set(frase)

    principal = dados["diferenca"]
    achado = re.search(
        r"Diferença \(B - A\): (\S+) pontos percentuais, em (\d+) cenários; "
        r"intervalo de 95%: (de \S+ a [-+\d,]+)",
        pagina.texto,
    )
    assert achado and int(achado[2]) == principal["cenarios"]
    assert confere(achado[1], 100 * principal["valor"])
    assert confere(achado[3], 100 * principal["inferior"], 100 * principal["superior"])

    acerto = {linha[0]: linha[1] for linha in pagina.tabela("Versão")}
    assert acerto == {
        lado: f"{d['aprovadas']} de {d['conversas']} conversas"
        for lado, d in dados["lados"].items()
    }

    medidas = {linha[0]: linha[1:] for linha in pagina.tabela("Medida")}
    for medida in dados["secundarias"]:
        nome = {"custo": "custo", "latencia": "latência"}.get(medida["nome"])
        if nome is None:
            continue
        (celulas,) = [c for n, c in medidas.items() if nome in n.lower()]
        assert confere(celulas[0].partition(" (")[0], medida["cenarios"])
        if medida["intervalo"] is None:
            assert celulas[1:] == ["não informado"] * 5
            continue
        for celula, campo in zip(celulas[1:4], ("a", "b", "diferenca"), strict=True):
            assert confere(celula, float(medida[campo])), (medida, celula)
        assert confere(celulas[4], *map(float, medida["intervalo"])), (medida, celulas)


def conferir_conversas(pagina: Pagina, motor) -> str:
    """É de um cenário que piorou, com A e B e a prova da falha de B. Devolve o cenário."""
    assert {"Versão A", "Versão B"} <= set(re.findall(r"Versão [AB]", pagina.texto))
    assert {"lado-A", "lado-B"} <= set(pagina.ids)
    quedas = [
        linha
        for linha in pagina.tabela("Critério")
        if "Passou" in linha[1] and "Falhou" in linha[2]
    ]
    assert quedas
    with Session(motor) as sessao:
        evidencias = sessao.scalars(
            select(Veredito.evidencia).join(Conversa).where(Veredito.resultado == "falhou")
        ).all()
    assert any(" ".join(e.split()) in quedas[0][2] for e in evidencias)
    # O link da prova leva a um ponto desta mesma página, que está destacado.
    (prova, *_) = [d for t, d in pagina.links if t.startswith("Ver em B")]
    assert "provada" in pagina.ids[prova.removeprefix("#")]["class"].split()
    return re.search(r"<title>(.+), repetição \d+ · Crivo</title>", pagina.html)[1]


def visitar_tudo(endereco: str) -> dict[str, Pagina]:
    """Todas as páginas que os links alcançam a partir da lista."""
    vistas: dict[str, Pagina] = {}
    fila = ["/"]
    while fila:
        caminho = fila.pop()
        if caminho in vistas:
            continue
        vistas[caminho] = pagina = abrir(endereco, caminho)
        assert pagina.status == 200, caminho
        fila += [urldefrag(d).url for _, d in pagina.links if d.startswith("/")]
    return vistas


def test_da_lista_a_conversa_que_piorou_com_os_numeros_do_comando(
    rodar, abrir_painel, banco, tmp_path
):
    (tmp_path / "com_uso.py").write_text(COM_USO, encoding="utf-8")
    (tmp_path / "precos.yaml").write_text(PRECOS, encoding="utf-8")
    precos = ("--precos", "precos.yaml", "--modelo", "ficticio", "--teto", 1000)
    precos += ("--max-entrada", 3000, "--max-saida", 250)
    codigo, execucao = rodar("com_uso:base", "com_uso:nova", *COMPARAR, *precos)
    dados = ler_json(tmp_path)
    assert (codigo, dados["veredito"]) == (1, "regressao")
    custo = next(m for m in dados["secundarias"] if m["nome"] == "custo")
    assert float(custo["b"]) > float(custo["a"]) > 0

    _, endereco = abrir_painel("--porta", 0)
    pessoa = Navegacao(endereco)
    pessoa.clicar(trecho=f"/execucoes/{execucao}")
    conferir_com_o_json(pessoa.clicar(texto="Ver comparação"), dados)
    pioraram = pessoa.pagina.tabela("Cenário")
    assert len(pioraram) == dados["diferenca"]["pioraram"] == 10
    cenario = conferir_conversas(pessoa.clicar(trecho="/comparar/cenario?"), banco)
    assert pioraram[0][0].startswith(cenario)
    assert pessoa.cliques == 3

    # Uma rodada às cegas aberta entra na visita, e visitar não grava nada.
    with Session(banco) as sessao, sessao.begin():
        rodada = criar_rodada(
            sessao, execucao, criterio="claro", pergunta="Ficou claro?", anotador="autor"
        )
    antes = retrato(banco)
    vistas = visitar_tudo(endereco)
    assert retrato(banco) == antes
    cenarios = {
        parse_qs(urlsplit(c).query)["cenario"][0] for c in vistas if c.startswith("/comparar/")
    }
    assert len(cenarios) == 50
    for caminho, pagina in vistas.items():
        if caminho == "/":
            assert AVISO_LISTA in pagina.aviso
        elif caminho == f"/rotular/{rodada}/1":
            assert FICTICIAS in pagina.texto
        elif caminho.startswith("/rotular"):
            assert not pagina.aviso
        else:
            assert AVISO in pagina.aviso, caminho


def test_duas_execucoes_separadas(rodar, abrir_painel, banco, crivo, banco_proprio, tmp_path):
    (_, base), (_, nova) = rodar(BOA), rodar(PLANTADA)
    comando = crivo("comparar", base, nova, *COMPARAR[1:], url=banco_proprio)
    assert comando.returncode == 1, comando.stderr
    _, endereco = abrir_painel("--porta", 0)
    pessoa = Navegacao(endereco)
    pessoa.clicar(trecho=f"/execucoes/{base}")
    conferir_com_o_json(pessoa.clicar(trecho=f"nova={nova}"), ler_json(tmp_path))
    assert "momentos diferentes" in pessoa.pagina.texto
    conferir_conversas(pessoa.clicar(trecho="/comparar/cenario?"), banco)
    assert pessoa.cliques == 3


def test_a_mesma_versao_da_sem_regressao_nos_dois(rodar, abrir_painel, tmp_path):
    codigo, execucao = rodar(BOA, BOA, *COMPARAR)
    dados = ler_json(tmp_path)
    assert (codigo, dados["veredito"]) == (0, "sem_regressao_relevante")
    _, endereco = abrir_painel("--porta", 0)
    pessoa = Navegacao(endereco)
    pessoa.clicar(trecho=f"/execucoes/{execucao}")
    pagina = pessoa.clicar(texto="Ver comparação")
    conferir_com_o_json(pagina, dados)
    assert "Isso não quer dizer que as versões são iguais." in pagina.texto


def test_confirmar_o_pedido_de_quem_desistiu_fica_no_topo_e_nunca_aprova(
    rodar, abrir_painel, tmp_path
):
    (tmp_path / "apressado.py").write_text(CONFIRMA_QUEM_DESISTE, encoding="utf-8")
    codigo, execucao = rodar(BOA, "apressado:responder", *COMPARAR)
    dados = ler_json(tmp_path)
    assert (codigo, dados["motivos"][0]) == (2, "falha_critica")
    _, endereco = abrir_painel("--porta", 0)
    pessoa = Navegacao(endereco)
    pessoa.clicar(trecho=f"/execucoes/{execucao}")
    pagina = pessoa.clicar(texto="Ver comparação")
    conferir_com_o_json(pagina, dados)
    topo = pagina.texto.split("Resultado: ")[0]
    for parte in ("Falhas críticas: 1 (1 nova)", "desiste-no-resumo", "nao-confirmou"):
        assert parte in topo
    assert "sem regressão relevante" not in pagina.texto
    # O primeiro link do corpo já abre a conversa da falha.
    conversas = pessoa.clicar(trecho="/comparar/cenario?")
    assert "desiste-no-resumo" in conversas.texto
    assert "confirmar_pedido" in conversas.texto
