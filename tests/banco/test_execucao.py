"""Critérios 1, 2, 3 e 5 da fase, pelo comando real em processos separados."""

import re
import shutil
import uuid
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from crivo.adaptadores import carregar_agente
from crivo.banco.conexao import criar_motor
from crivo.banco.modelos import CenarioVersao, Conversa, Execucao
from crivo.cenarios import Cenario, carregar_conjunto
from crivo.execucao import ErroExecucao, executar

CENARIOS = Path(__file__).parents[2] / "cenarios" / "lanchonete"
AGENTE = "crivo.demo.lanchonete:responder"


@pytest.fixture
def sessao_propria(banco_proprio):
    motor = criar_motor(banco_proprio)
    with Session(motor) as sessao:
        yield sessao
    motor.dispose()


def id_da_execucao(processo) -> uuid.UUID:
    assert processo.returncode == 0, processo.stderr
    return uuid.UUID(re.search(r"^Execução: (\S+)$", processo.stdout, re.M)[1])


def ler_conversas(sessao, execucao_id):
    consulta = select(Conversa).where(Conversa.execucao_id == execucao_id).order_by(Conversa.ordem)
    return sessao.scalars(consulta).all()


def conteudo(conversas):
    """Tudo o que deve se repetir: ids e datas ficam de fora."""
    return [
        (
            c.cenario_versao_id,
            c.ordem,
            c.semente,
            c.encerramento,
            c.estado_final,
            c.erro,
            [(t.ordem, t.papel, t.texto, t.chamadas) for t in c.turnos],
            [(v.criterio_id, v.tipo, v.resultado, v.evidencia) for v in c.vereditos],
        )
        for c in conversas
    ]


def test_roda_o_conjunto_e_repete_igual_com_a_mesma_semente(crivo, banco_proprio, sessao_propria):
    primeira = crivo("rodar", CENARIOS, "--rotulo", "teste", url=banco_proprio)
    segunda = crivo("rodar", CENARIOS, url=banco_proprio)
    outra = crivo("rodar", CENARIOS, "--semente", -(2**63), url=banco_proprio)

    conjunto = carregar_conjunto(CENARIOS)
    criterios = sum(len(c.criterios) for c in conjunto)
    assert primeira.stdout.count("  PASSOU ") == criterios
    assert "FALHOU" not in primeira.stdout
    assert "muda-de-ideia (versão 1), encerramento: satisfeito" in primeira.stdout
    assert "Modo simulado: verifica a plataforma, não mede qualidade de LLM." in primeira.stdout

    execucao = sessao_propria.get(Execucao, id_da_execucao(primeira))
    assert (execucao.estado, execucao.rotulo, execucao.semente) == ("concluida", "teste", 42)
    conversas = ler_conversas(sessao_propria, execucao.id)
    assert [c.cenario_versao.cenario_id for c in conversas] == [c.id for c in conjunto]
    for conversa, cenario in zip(conversas, conjunto, strict=True):
        assert [v.criterio_id for v in conversa.vereditos] == [c.id for c in cenario.criterios]
        assert conversa.turnos
        assert conversa.estado_final["pedido"]["itens"]

    repetidas = ler_conversas(sessao_propria, id_da_execucao(segunda))
    assert conteudo(repetidas) == conteudo(conversas)
    diferentes = ler_conversas(sessao_propria, id_da_execucao(outra))
    assert conteudo(diferentes) != conteudo(conversas)
    assert sessao_propria.scalar(select(func.count()).select_from(CenarioVersao)) == len(conjunto)


def test_editar_cenario_nao_muda_a_execucao_antiga(crivo, banco_proprio, sessao_propria, tmp_path):
    pasta = tmp_path / "copia"
    shutil.copytree(CENARIOS, pasta)
    antiga = id_da_execucao(crivo("rodar", pasta, url=banco_proprio))

    arquivo = pasta / "pedido-simples.yaml"
    original = arquivo.read_text(encoding="utf-8")
    arquivo.write_text(original.replace("Marina Exemplo", "Marina Editada"), encoding="utf-8")
    processo = crivo("rodar", pasta, url=banco_proprio)
    nova = id_da_execucao(processo)
    assert "pedido-simples (versão 2)" in processo.stdout
    assert "muda-de-ideia (versão 1)" in processo.stdout

    def versao(execucao_id):
        conversas = ler_conversas(sessao_propria, execucao_id)
        versoes = {c.cenario_versao.cenario_id: c.cenario_versao for c in conversas}
        usada = versoes["pedido-simples"]
        return usada.numero, usada.conteudo["persona"]["nome"]

    assert versao(antiga) == (1, "Marina Exemplo")
    assert versao(nova) == (2, "Marina Editada")


def test_falha_ao_gravar_preserva_as_anteriores(crivo, banco_proprio, sessao_propria):
    # Uma restrição real no banco recusa a terceira conversa.
    sessao_propria.execute(text("ALTER TABLE conversa ADD CHECK (ordem < 2)"))
    sessao_propria.commit()
    processo = crivo("rodar", CENARIOS, url=banco_proprio)
    assert processo.returncode == 2
    assert "ficou como falhou" in processo.stderr
    assert "gravadas: 2 de 5" in processo.stderr
    assert "Traceback" not in processo.stderr

    execucao = sessao_propria.scalars(select(Execucao)).one()
    assert (execucao.estado, execucao.terminada_em is None) == ("falhou", False)
    assert str(execucao.id) in processo.stderr
    assert len(ler_conversas(sessao_propria, execucao.id)) == 2


def rodar_direto(motor, cenarios, **extra):
    opcoes = {"referencia": AGENTE, "rotulo": None, "semente": 1} | extra
    return executar(motor, cenarios, carregar_agente(AGENTE), **opcoes)


def test_ctrl_c_marca_falhou_e_propaga(sessao_propria):
    def interromper(conversa):
        raise KeyboardInterrupt

    motor = sessao_propria.get_bind()
    with pytest.raises(KeyboardInterrupt):
        rodar_direto(motor, carregar_conjunto(CENARIOS), ao_concluir=interromper)
    execucao = sessao_propria.scalars(select(Execucao)).one()
    assert execucao.estado == "falhou"
    assert len(ler_conversas(sessao_propria, execucao.id)) == 1


def test_recusa_antes_de_gravar(sessao_propria):
    motor = sessao_propria.get_bind()
    conjunto = carregar_conjunto(CENARIOS)
    sem_roteiro = Cenario.model_validate(conjunto[0].model_dump() | {"roteiro": None})
    with pytest.raises(ErroExecucao, match=f"roteiro.*{sem_roteiro.id}"):
        rodar_direto(motor, [conjunto[1], sem_roteiro])
    for semente in (2**63, -(2**63) - 1):
        with pytest.raises(ErroExecucao, match="semente"):
            rodar_direto(motor, conjunto, semente=semente)
    assert sessao_propria.scalars(select(Execucao)).all() == []
    assert sessao_propria.scalars(select(CenarioVersao)).all() == []
