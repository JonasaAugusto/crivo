"""O exemplo de GitHub Actions: seguro de copiar, e com um comando que o Crivo aceita."""

import re
import shlex
from pathlib import Path

import pytest
import yaml

from crivo.cenarios import carregar_conjunto
from crivo.cli import app
from crivo.cli_ptbr import executar_app
from crivo.regra import MINIMO_CENARIOS

RAIZ = Path(__file__).parents[2]
TEXTO = (RAIZ / "exemplos" / "github-actions" / "comparar.yml").read_text(encoding="utf-8")
# BaseLoader: o YAML 1.1 leria a chave `on` como verdadeiro.
FLUXO = yaml.load(TEXTO, Loader=yaml.BaseLoader)  # noqa: S506
(TRABALHO,) = FLUXO["jobs"].values()
PASSOS = TRABALHO["steps"]


def passo_com(trecho: str) -> dict:
    (passo,) = [p for p in PASSOS if trecho in p.get("run", "")]
    return passo


def test_so_le_o_repositorio_e_nao_usa_segredo():
    assert FLUXO["permissions"] == {"contents": "read"}
    assert "permissions" not in TRABALHO
    assert set(FLUXO["on"]) == {"pull_request", "workflow_dispatch"}
    assert not re.search(r"secrets|github\.token|GITHUB_TOKEN", TEXTO)
    (checkout,) = [p for p in PASSOS if p.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"]["persist-credentials"] == "false"


def test_nada_esconde_a_falha_nem_roda_sem_limite():
    assert "continue-on-error" not in TEXTO
    assert "|| " not in TEXTO
    assert 0 < int(TRABALHO["timeout-minutes"]) <= 30


def test_nada_de_fora_entra_no_shell():
    comandos = [p["run"] for p in PASSOS if "run" in p]
    assert len(comandos) == 4
    assert not any("${{" in comando for comando in comandos)


def test_acoes_presas_ao_commit_com_a_versao_ao_lado():
    usos = re.findall(r"^\s*(?:- )?uses:\s*(.+)$", TEXTO, re.MULTILINE)
    assert len(usos) == sum("uses" in p for p in PASSOS) > 0
    for uso in usos:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", uso), uso


def test_postgres_igual_ao_do_compose():
    compose = yaml.safe_load((RAIZ / "compose.yaml").read_text(encoding="utf-8"))
    do_compose = compose["services"]["postgres"]
    servico = TRABALHO["services"]["postgres"]
    assert servico["image"] == do_compose["image"]
    assert servico["env"] == do_compose["environment"]
    # Sem isto, a migração começaria antes de o banco atender.
    assert f'--health-cmd "{do_compose["healthcheck"]["test"][1]}"' in servico["options"]


def test_comando_e_aceito_pela_cli(monkeypatch, capsys):
    prefixo, argumentos = "uv run --no-sync crivo ", shlex.split(passo_com("crivo rodar")["run"])
    assert argumentos[:4] == prefixo.split()
    argumentos = argumentos[4:]
    assert argumentos[0] == "rodar"
    opcoes = dict(zip(argumentos[2:], argumentos[3:], strict=False))
    assert opcoes["--repeticoes"] == "3"
    assert {"--semente", "--agente", "--agente-b", "--comparar", "--relatorio"} <= set(opcoes)
    assert len(carregar_conjunto(RAIZ / argumentos[1])) >= MINIMO_CENARIOS

    # Parar só no banco, que aqui não existe, mostra que todo o resto foi aceito.
    monkeypatch.chdir(RAIZ)
    monkeypatch.setenv("CRIVO_BANCO_URL", "postgresql+psycopg://crivo:crivo@127.0.0.1:1/crivo")
    assert executar_app(app, argumentos) == 3
    assert "docker compose up" in capsys.readouterr().err


@pytest.mark.parametrize("trecho", ["crivo banco migrar", "uv sync --locked"])
def test_prepara_antes_de_comparar(trecho):
    assert PASSOS.index(passo_com(trecho)) < PASSOS.index(passo_com("crivo rodar"))


def test_relatorio_sai_tambem_quando_a_comparacao_falha():
    publicar = passo_com("GITHUB_STEP_SUMMARY")
    assert PASSOS.index(publicar) > PASSOS.index(passo_com("crivo rodar"))
    assert publicar["if"] == "${{ !cancelled() }}"
    pasta = re.search(r"--relatorio (\S+)", passo_com("crivo rodar")["run"])[1]
    assert f"cat {pasta}/*.md" in publicar["run"]
