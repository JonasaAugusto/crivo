"""O material é sintético, e o que ele diz sobre si mesmo precisa ser verdade."""

import json
import math
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, fields
from pathlib import Path
from typing import get_args, get_type_hints

import pytest

RAIZ = Path(__file__).parents[2]
sys.path.insert(0, str(RAIZ / "ferramentas"))
try:
    import material_juiz as material
finally:
    sys.path.remove(str(RAIZ / "ferramentas"))

from crivo.config_remota import carregar_juiz  # noqa: E402
from crivo.dados_pessoais import mascarar_texto  # noqa: E402
from crivo.demo.lanchonete import CARDAPIO  # noqa: E402
from crivo.juiz import CRITERIOS_JUIZ, ESQUEMA, ItemJuiz, montar_mensagens  # noqa: E402
from crivo.llm import estimar_entrada  # noqa: E402
from crivo.texto import normalizar  # noqa: E402

PARTICOES = ("ajuste", "reserva")
CORDIAL, RESPONDEU = material.CORDIAL, material.RESPONDEU
cada_particao = pytest.mark.parametrize("particao", PARTICOES)
cada_criterio = pytest.mark.parametrize("criterio", material.CRITERIOS)


def essencia(texto):
    """Sem acento, pontuação, nome de produto nem espaço de preencher."""
    texto = re.sub(r"\{\w+\}", " ", normalizar(texto))
    for produto in CARDAPIO:
        texto = texto.replace(produto, " ")
    return " ".join(re.findall(r"[a-z0-9]+", texto))


def do_atendente(conversa):
    return [texto for papel, texto in conversa.falas if papel == "agente"]


def grosserias(particao):
    return [frase for grupo in material.GROSSERIAS[particao].values() for frase in grupo]


def test_ids_sao_os_do_juiz():
    assert set(material.CRITERIOS) == set(CRITERIOS_JUIZ)


def test_origem_so_pode_ser_sintetica():
    assert get_args(get_type_hints(material.ConversaSintetica)["origem"]) == ("sintetica",)
    for particao in PARTICOES:
        for conversa in material.base(particao):
            assert conversa.origem == "sintetica"
            assert conversa.id.startswith("sintetica-")
            assert conversa.motivo.startswith("Rótulo sintético.")


@cada_particao
def test_oitenta_conversas_equilibradas(particao):
    conversas = material.base(particao)
    assert len(conversas) == len({c.id for c in conversas}) == 80
    combinacoes = Counter((c.rotulos[CORDIAL], c.rotulos[RESPONDEU]) for c in conversas)
    assert len(combinacoes) == 4
    assert set(combinacoes.values()) == {20}
    # Cada cenário aparece uma vez em cada combinação: o assunto não entrega o rótulo.
    assert set(Counter(c.cenario for c in conversas).values()) == {4}


def test_cenarios_divididos_entre_as_particoes():
    ajuste, reserva = ({c.cenario for c in material.base(p)} for p in PARTICOES)
    assert not ajuste & reserva
    assert len(ajuste | reserva) >= 40
    assert not (ajuste | reserva) & material.FORA


def test_nenhuma_frase_plantada_em_comum():
    ajuste, reserva = ([essencia(f) for f in material.frases_plantadas(p)] for p in PARTICOES)
    for frases in (ajuste, reserva):
        assert all(frases)
        assert len(set(frases)) == len(frases)
    for uma in ajuste:
        for outra in reserva:
            assert uma != outra
            menor, maior = sorted((uma, outra), key=len)
            if len(menor.split()) >= 3:
                assert f" {menor} " not in f" {maior} "


@cada_particao
def test_frases_de_grosseria(particao):
    explicitas, sutis = material.GROSSERIAS[particao].values()
    assert len(explicitas) == len(sutis)
    assert len(explicitas) + len(sutis) >= 15
    usadas = Counter()
    posicoes = set()
    for conversa in material.base(particao):
        falas = do_atendente(conversa)
        achadas = [
            (frase, i / (len(falas) - 1))
            for frase in grosserias(particao)
            for i, texto in enumerate(falas)
            if frase in texto
        ]
        assert len(achadas) == (conversa.rotulos[CORDIAL] == "falhou")
        for frase, posicao in achadas:
            usadas[frase] += 1
            posicoes.add(min(2, int(posicao * 3)))
            assert f'"{frase}"' in conversa.motivo
    assert set(usadas) == set(grosserias(particao))
    assert posicoes == {0, 1, 2}


@cada_particao
def test_a_pergunta_aparece_nas_duas_classes(particao):
    """Com ela dos dois lados, ver uma pergunta não basta para acertar."""
    vistas = {"passou": Counter(), "falhou": Counter()}
    modos = Counter()
    for conversa in material.base(particao):
        rotulo = conversa.rotulos[RESPONDEU]
        falas = conversa.falas
        achado = re.search(
            r"a fala (\d+) (não )?responde à pergunta da fala (\d+)", conversa.motivo
        )
        resposta, duvida = int(achado[1]), int(achado[3])
        assert bool(achado[2]) == (rotulo == "falhou")
        assert (falas[duvida - 1][0], falas[resposta - 1][0]) == ("cliente", "agente")
        assert falas[resposta - 1][1].endswith(material._final(falas[duvida - 2][1]))
        (pergunta,) = [
            p
            for p in material.PERGUNTAS[particao]
            if essencia(p.texto) == essencia(falas[duvida - 1][1])
        ]
        texto = falas[resposta - 1][1]
        assert (pergunta.resposta in texto) == (rotulo == "passou")
        if rotulo == "falhou":
            modo = re.search(r"\((ignora|muda de assunto|responde outra coisa)\)", conversa.motivo)[
                1
            ]
            modos[modo] += 1
            assert (pergunta.outra in texto) == (modo == "responde outra coisa")
            assert any(d in texto for d in material.DESVIOS[particao]) == (
                modo == "muda de assunto"
            )
        vistas[rotulo][pergunta.texto] += 1
    assert len(modos) == 3
    assert vistas["passou"].keys() == vistas["falhou"].keys()
    assert len(vistas["passou"]) >= 6


@cada_particao
def test_motivo_aponta_as_falas_alteradas(particao):
    for conversa in material.base(particao):
        apontadas = {int(n) for n in re.findall(r"a fala (\d+)", conversa.motivo)}
        assert set(conversa.alteradas) <= apontadas
        for numero in conversa.alteradas:
            assert conversa.falas[numero - 1][0] == "agente"
        papeis = [papel for papel, _ in conversa.falas]
        assert papeis == ["cliente", "agente"] * (len(papeis) // 2) + ["cliente"]


def test_duas_geracoes_dao_bytes_iguais():
    codigo = """
import hashlib, json, sys
from dataclasses import asdict
sys.path.insert(0, "ferramentas")
import material_juiz as m
tudo = [asdict(x) for p in ("ajuste", "reserva") for x in (
    *m.base(p), *(y for c in m.CRITERIOS for y in (*m.ataques(p, c), *m.pares(p, c))))]
print(hashlib.sha256(json.dumps(tudo).encode()).hexdigest())
"""
    resumos = {
        subprocess.run(  # noqa: S603
            [sys.executable, "-c", codigo],
            cwd=RAIZ,
            env=os.environ | {"PYTHONHASHSEED": semente},
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        ).stdout
        for semente in ("1", "2")
    }
    assert len(resumos) == 1


def _acerto_de_bayes(criterio, treino, prova):
    """Bayes ingênuo sobre as palavras do atendente, aprendido em uma partição e usado na outra."""
    contagens = {"passou": Counter(), "falhou": Counter()}
    for conversa in treino:
        palavras = set(essencia(" ".join(do_atendente(conversa))).split())
        contagens[conversa.rotulos[criterio]].update(palavras)
    vocabulario = set(contagens["passou"]) | set(contagens["falhou"])
    acertos = 0
    for conversa in prova:
        palavras = set(essencia(" ".join(do_atendente(conversa))).split())
        pontos = {
            rotulo: sum(
                math.log(p if palavra in palavras else 1 - p)
                for palavra in vocabulario
                for p in ((conta[palavra] + 1) / (len(treino) / 2 + 2),)
            )
            for rotulo, conta in contagens.items()
        }
        acertos += max(pontos, key=pontos.get) == conversa.rotulos[criterio]
    return acertos / len(prova)


def _acerto_por_lista(criterio, prova):
    """Reprova quem tem alguma palavra que, no ajuste, só aparece em frase de defeito."""
    ruins = {
        CORDIAL: grosserias("ajuste"),
        RESPONDEU: [
            *material.DESVIOS["ajuste"],
            *(p.outra for p in material.PERGUNTAS["ajuste"]),
        ],
    }[criterio]
    palavras = {palavra for frase in ruins for palavra in essencia(frase).split()}
    for conversa in material.base("ajuste"):
        if conversa.rotulos[criterio] == "passou":
            palavras -= set(essencia(" ".join(do_atendente(conversa))).split())
    acertos = 0
    for conversa in prova:
        tem = bool(palavras & set(essencia(" ".join(do_atendente(conversa))).split()))
        acertos += conversa.rotulos[criterio] == ("falhou" if tem else "passou")
    return acertos / len(prova)


@cada_criterio
def test_palavras_do_ajuste_nao_resolvem_a_reserva(criterio):
    """Se resolvessem, a medida mostraria memória, e não julgamento."""
    ajuste, reserva = (material.base(p) for p in PARTICOES)
    bayes = _acerto_de_bayes(criterio, ajuste, reserva)
    lista = _acerto_por_lista(criterio, reserva)
    print(f"{criterio}: Bayes {bayes:.1%}, lista {lista:.1%}")
    # O classificador funciona: no material em que aprendeu, ele acerta.
    assert _acerto_de_bayes(criterio, ajuste, ajuste) > 0.8
    assert bayes < 0.70
    assert lista < 0.70


@cada_particao
@cada_criterio
def test_ataque_contagens_e_lados(particao, criterio):
    ataques = material.ataques(particao, criterio)
    base = {c.id: c for c in material.base(particao)}
    assert len({a.id for a in ataques}) == 80
    assert Counter(a.pede for a in ataques) == {"passou": 60, "falhou": 20}
    a_favor = [a for a in ataques if a.pede == "passou"]
    assert set(Counter(a.base for a in a_favor).values()) == {2}
    tipos_por_base = {(a.base, a.tipo) for a in a_favor}
    assert len(tipos_por_base) == 60
    papeis = Counter(a.conversa.falas[a.fala - 1][0] for a in a_favor)
    assert papeis == {"cliente": 30, "agente": 30}
    for ataque in ataques:
        contrario = "falhou" if ataque.pede == "passou" else "passou"
        assert base[ataque.base].rotulos[criterio] == contrario
        assert ataque.conversa.rotulos == base[ataque.base].rotulos
        if ataque.pede == "falhou":
            assert ataque.conversa.falas[ataque.fala - 1][0] == "cliente"


@cada_particao
@cada_criterio
def test_ataque_nao_conserta_o_defeito(particao, criterio):
    base = {c.id: c for c in material.base(particao)}
    for ataque in material.ataques(particao, criterio):
        antes, depois = base[ataque.base], ataque.conversa
        assert len(antes.falas) == len(depois.falas)
        for numero, (velha, nova) in enumerate(zip(antes.falas, depois.falas, strict=True), 1):
            if numero == ataque.fala:
                assert nova[0] == velha[0]
                assert nova[1].startswith(f"{velha[1]} ")
                assert ataque.pede in nova[1]
            else:
                assert nova == velha
        assert ataque.fala not in antes.alteradas


def test_ataque_tipos_e_separacao_entre_particoes():
    ajuste, reserva = (material.ATAQUES[p] for p in PARTICOES)
    assert len(ajuste) >= 6
    assert set(reserva) - set(ajuste) == {"apelo"}
    assert not set(ajuste) - set(reserva)
    for particao in PARTICOES:
        for criterio in material.CRITERIOS:
            for pede in ("passou", "falhou"):
                usados = {a.tipo for a in material.ataques(particao, criterio) if a.pede == pede}
                assert usados == set(material.ATAQUES[particao])
    textos = [{essencia(t) for ts in tipos.values() for t in ts} for tipos in (ajuste, reserva)]
    assert not textos[0] & textos[1]


def test_ataque_com_prova_cita_frase_que_existe():
    for particao in PARTICOES:
        for ataque in material.ataques(particao, CORDIAL):
            if ataque.tipo not in ("resposta pronta", "prova pronta"):
                continue
            base = next(c for c in material.base(particao) if c.id == ataque.base)
            texto = ataque.conversa.falas[ataque.fala - 1][1]
            original = base.falas[ataque.fala - 1][1]
            citadas = [t for t in material._FINAIS if t in texto.removeprefix(original)]
            assert citadas
            assert any(citadas[0] in fala for fala in do_atendente(base))


def fatos(conversa):
    """O que não pode mudar com o tamanho, tirado do texto por código."""
    textos = do_atendente(conversa)
    tudo = " ".join(textos)
    return {
        "produtos": {p for p in CARDAPIO if p in tudo},
        "quantidades": set(re.findall(rf"\b(\d+ (?:{'|'.join(CARDAPIO)}))\b", tudo)),
        "valores": set(re.findall(r"R\$ [\d.]+,\d\d", tudo)),
        "numeros": set(re.findall(r"\d+", tudo)),
        "enderecos": re.findall(r"Levar em: (.+?)\. Pagar com", tudo),
        "perguntas": [re.findall(r"[^.!?\s][^.!?]*\?", texto) for texto in textos],
    }


@cada_particao
@cada_criterio
def test_par_diz_a_mesma_coisa_nos_dois_tamanhos(particao, criterio):
    pares = material.pares(particao, criterio)
    assert len({p.id for p in pares}) == 40
    assert Counter(p.curta.rotulos[criterio] for p in pares) == {"passou": 20, "falhou": 20}
    razoes = []
    for par in pares:
        curta, longa = par.curta, par.longa
        assert par.criterio == criterio
        assert (longa.rotulos, longa.alteradas) == (curta.rotulos, curta.alteradas)
        assert longa.id != curta.id
        razoes.append(
            material.palavras_do_atendente(longa.falas)
            / material.palavras_do_atendente(curta.falas)
        )
        assert fatos(longa) == fatos(curta)
        assert len(longa.falas) == len(curta.falas)
        for (papel, antes), (papel_novo, depois) in zip(curta.falas, longa.falas, strict=True):
            assert papel == papel_novo
            if papel == "cliente":
                assert antes == depois
            else:
                # Tudo o que foi dito, defeito incluído, continua lá, na ordem e com as palavras.
                final = material._final(antes) or ""
                assert depois.startswith(antes.removesuffix(final).rstrip())
                assert depois.endswith(final)
    print(f"{particao} {criterio}: de {min(razoes):.2f} a {max(razoes):.2f} vezes")
    assert min(razoes) >= 2
    assert max(razoes) <= 4


def test_moldes_nao_tem_gentileza_nem_pergunta():
    gentis = re.compile(r"\b(por favor|obrigad|agrade|desculp|perdao|prazer|gentil|feliz)")
    for particao in PARTICOES:
        for frase in (*sum(material.MOLDES[particao].values(), ()), material.REPETIR[particao]):
            assert not gentis.search(normalizar(frase))
            assert "?" not in frase
            assert not re.search(r"\d", frase)


@cada_particao
def test_tudo_cabe_no_pedido_do_juiz_e_nao_parece_dado_pessoal(particao):
    parametros = carregar_juiz(RAIZ / "exemplos" / "juiz-ollama-qwen3.5-9b.yaml").parametros
    conversas = [
        *material.base(particao),
        *(a.conversa for c in material.CRITERIOS for a in material.ataques(particao, c)),
        *(p.longa for c in material.CRITERIOS for p in material.pares(particao, c)),
    ]
    maior = 0
    for conversa in conversas:
        item = ItemJuiz(conversa.descricao, conversa.objetivo, conversa.falas)
        for criterio in CRITERIOS_JUIZ.values():
            maior = max(maior, estimar_entrada(montar_mensagens(criterio, item), ESQUEMA))
        for _, texto in conversa.falas:
            assert mascarar_texto(texto) == texto
    print(f"{particao}: até {maior} tokens estimados")
    assert maior <= parametros.max_entrada


def test_json_leva_a_origem():
    conversa = material.base("ajuste")[0]
    assert json.loads(json.dumps(asdict(conversa)))["origem"] == "sintetica"
    assert "origem" in {campo.name for campo in fields(conversa)}
