import pytest
from alembic import command
from alembic.migration import MigrationContext
from sqlalchemy import CheckConstraint, Engine, inspect, text
from sqlalchemy.exc import IntegrityError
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

SENHA = "s3nha%40secreta"


def _revisao(motor: Engine) -> str | None:
    with motor.connect() as conexao:
        return MigrationContext.configure(conexao).get_current_revision()


def test_banco_vazio_chega_a_ultima_versao_e_repetir_nao_muda_nada(motor_vazio):
    assert _revisao(motor_vazio) is None
    migrar(motor_vazio)
    assert _revisao(motor_vazio) == "0001"
    assert set(inspect(motor_vazio).get_table_names()) == {*Base.metadata.tables, "alembic_version"}

    with Session(motor_vazio) as sessao:
        sessao.add(CenarioVersao(cenario_id="a", numero=1, hash="h", conteudo={}))
        sessao.commit()
    migrar(motor_vazio)
    assert _revisao(motor_vazio) == "0001"
    with Session(motor_vazio) as sessao:
        assert sessao.query(CenarioVersao).count() == 1


def test_modelos_e_migracao_sao_equivalentes(motor):
    with motor.connect() as conexao:
        command.check(config_alembic(conexao))


def test_restricoes_check_sao_as_dos_modelos(motor):
    # O `check` do Alembic não compara restrições CHECK.
    inspetor = inspect(motor)
    for nome, tabela in Base.metadata.tables.items():
        no_banco = {c["name"]: c["sqltext"] for c in inspetor.get_check_constraints(nome)}
        nos_modelos = {
            str(c.name): str(c.sqltext)
            for c in tabela.constraints
            if isinstance(c, CheckConstraint)
        }
        assert no_banco.keys() == nos_modelos.keys()
        for restricao, regra in nos_modelos.items():
            assert _textos(no_banco[restricao]) == _textos(regra)


def _textos(regra: str) -> set[str]:
    return set(regra.split("'")[1::2])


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
