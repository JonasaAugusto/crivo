from pathlib import Path

import pytest

from crivo import clientes_medidos
from crivo.clientes_medidos import ClienteMedido, aprovado
from crivo.config_remota import carregar_simulador
from crivo.participantes import simulador_para_json

EXEMPLOS = Path(__file__).parents[2] / "exemplos"


@pytest.fixture
def gravado():
    return simulador_para_json(carregar_simulador(EXEMPLOS / "simulador-ollama.yaml"))


@pytest.fixture
def lista_com(monkeypatch):
    def _lista(dados):
        campos = {campo: dados[campo] for campo in clientes_medidos._CONFERIDOS}
        medido = ClienteMedido(**campos, medido_em="2026-01-01", execucoes=("a", "b"))
        monkeypatch.setattr(clientes_medidos, "CLIENTES_MEDIDOS", (medido,))

    return _lista


def test_lista_vazia_nao_aprova_ninguem(gravado, monkeypatch):
    monkeypatch.setattr(clientes_medidos, "CLIENTES_MEDIDOS", ())
    assert not aprovado(gravado)
    assert not aprovado(None)


def test_aprova_a_mesma_configuracao(gravado, lista_com):
    lista_com(gravado)
    assert aprovado(gravado)
    # O que não muda a fala do cliente não derruba a aprovação.
    assert aprovado(gravado | {"prazo": 5})


@pytest.mark.parametrize(
    ("campo", "valor"),
    [
        ("modelo", "outro"),
        ("temperatura", 0.8),
        ("contexto", 8192),
        ("raciocinio", None),
        ("versao_prompt", "cliente@1-94a2ce8af7a6"),
        ("versao_verificador", "simulador@1"),
    ],
)
def test_qualquer_diferenca_ou_falta_reprova(gravado, lista_com, campo, valor):
    lista_com(gravado)
    assert not aprovado(gravado | {campo: valor})
    # Execução antiga, de antes de o campo existir.
    assert not aprovado({c: v for c, v in gravado.items() if c != campo})


def test_os_dois_exemplos_so_diferem_no_modelo():
    um, outro = (
        simulador_para_json(carregar_simulador(EXEMPLOS / f"simulador-ollama{fim}.yaml"))
        for fim in ("", "-qwen3-8b")
    )
    assert {campo for campo in um if um[campo] != outro[campo]} == {"modelo"}
