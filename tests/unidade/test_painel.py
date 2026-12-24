"""O painel antes de qualquer tela: modelos, estilo, texto hostil e proteções, sem banco."""

import hashlib
import re
from pathlib import Path

import pytest

import crivo.painel

PASTA = Path(crivo.painel.__file__).parent
MODELOS = sorted((PASTA / "modelos").rglob("*.html"))
ESTILOS = sorted((PASTA / "estaticos").rglob("*.css"))

PROIBIDO = {
    "escape desligado": r"\|\s*safe\b|Markup|autoescape",
    "estilo no HTML": r"\sstyle\s*=|<style\b",
    "evento no HTML": r"\son\w+\s*=|hx-on|javascript:",
    "script embutido": r"<script\b(?![^>]*\ssrc=)",
    "endereço externo": r"https?:|(?:src|href|action|hx-\w+)\s*=\s*[\"']?//",
}


def achados(texto):
    return [nome for nome, padrao in PROIBIDO.items() if re.search(padrao, texto, re.IGNORECASE)]


@pytest.mark.parametrize("modelo", MODELOS, ids=lambda m: m.name)
def test_modelo_nao_tem_script_estilo_nem_endereco_externo(modelo):
    assert achados(modelo.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "trecho",
    [
        "{{ fala | safe }}",
        "{% autoescape false %}",
        '<p style="color: red">',
        '<a onclick="x()">',
        "<script>x()</script>",
        '<script src="https://cdn.example/x.js"></script>',
        '<img src="//cdn.example/x.png">',
        '<a href="javascript:x()">',
    ],
)
def test_a_busca_por_trecho_proibido_acha_cada_um(trecho):
    assert achados(trecho)


def test_codigo_do_painel_nao_desliga_o_escape():
    for arquivo in PASTA.rglob("*.py"):
        texto = arquivo.read_text(encoding="utf-8")
        assert not re.search(r"Markup|autoescape=(?!True)", texto), arquivo.name


def test_estilo_nao_busca_nada_de_fora():
    for arquivo in ESTILOS:
        assert not re.search(r"url\(|@import", arquivo.read_text(encoding="utf-8")), arquivo.name


def test_htmx_e_o_arquivo_publicado():
    dados = (PASTA / "estaticos" / "htmx.min.js").read_bytes()
    esperado = "d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717"
    assert hashlib.sha256(dados).hexdigest() == esperado
    licenca = (PASTA / "estaticos" / "LICENCA-htmx.txt").read_text(encoding="utf-8")
    assert licenca.startswith("Zero-Clause BSD")


def _cores():
    """As cores de cada tema; o escuro só troca parte delas."""
    estilo = (PASTA / "estaticos" / "estilo.css").read_text(encoding="utf-8")
    claro, escuro = (
        dict(re.findall(r"--([\w-]+): (#[0-9a-f]{6});", bloco))
        for bloco in re.findall(r":root \{(.*?)\}", estilo, re.DOTALL)
    )
    return {"claro": claro, "escuro": claro | escuro}


def _contraste(uma, outra):
    """Razão de contraste da WCAG 2."""

    def luminancia(cor):
        canais = (int(cor[i : i + 2], 16) / 255 for i in (1, 3, 5))
        r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in canais)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    menor, maior = sorted((luminancia(uma), luminancia(outra)))
    return (maior + 0.05) / (menor + 0.05)


@pytest.mark.parametrize("tema", ["claro", "escuro"])
def test_contraste_do_texto_nos_dois_temas(tema):
    cores = _cores()[tema]
    textos = ("texto", "apoio", "ligacao", "passou", "falhou", "nao-avaliavel")
    pares = [(texto, fundo) for texto in textos for fundo in ("fundo", "papel")]
    pares += [("aviso-texto", "aviso-fundo"), ("topo-texto", "topo-fundo")]
    pares += [("topo-marca", "topo-fundo")]
    fracos = {par: r for par in pares if (r := _contraste(*(cores[c] for c in par))) < 4.5}
    assert fracos == {}


def test_conta_do_contraste():
    assert _contraste("#000000", "#ffffff") == pytest.approx(21)
    assert _contraste("#777777", "#ffffff") == pytest.approx(4.48, abs=0.01)
