"""O juiz na comparação, pelo comando: declarar antes, reprovar só calibrado e nunca aprovar.

Nenhum modelo é chamado: os julgamentos são escritos pelo teste, em banco temporário. A calibração
que vale fica só na pasta do teste, em `teste-nao-e-calibracao-real.json`.
"""

import json
import re
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from crivo.banco.modelos import Execucao
from crivo.cli import app
from crivo.cli_ptbr import executar_app
from crivo.juiz import CRITERIOS_JUIZ
from crivo.regra import RegraComparacao, para_json

SIMPLES = Path(__file__).parents[2] / "cenarios" / "lanchonete" / "pedido-simples.yaml"
PEDIDO, CORDIAL = CRITERIOS_JUIZ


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
