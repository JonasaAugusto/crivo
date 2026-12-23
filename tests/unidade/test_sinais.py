"""Tratadores de sinal, sem banco. Ctrl+C e morte com o motor ficam em test_interrupcao.py."""

import signal
import subprocess
import sys

import pytest

from crivo.sinais import parada_ordenada

SINAIS = [signal.SIGINT, signal.SIGTERM]
if sys.platform == "win32":
    SINAIS.append(signal.SIGBREAK)


@pytest.mark.parametrize("numero", SINAIS)
def test_primeiro_sinal_so_aciona_o_evento(numero, capfd):
    with parada_ordenada() as parar:
        assert not parar.is_set()
        signal.raise_signal(numero)
        assert parar.is_set()
    assert "Interrompendo..." in capfd.readouterr().err


@pytest.mark.parametrize("erro", [None, ValueError])
def test_tratadores_anteriores_voltam(erro):
    anteriores = [signal.getsignal(numero) for numero in SINAIS]
    try:
        with parada_ordenada():
            assert signal.getsignal(signal.SIGINT) is not anteriores[0]
            if erro:
                raise erro
    except ValueError:
        pass
    assert [signal.getsignal(numero) for numero in SINAIS] == anteriores


def test_sinal_ignorado_continua_ignorado():
    anterior = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        with parada_ordenada() as parar:
            signal.raise_signal(signal.SIGTERM)
            assert not parar.is_set()
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, anterior)


def test_segundo_sinal_sai_na_hora_com_130():
    codigo = """
import signal
from crivo.sinais import parada_ordenada
with parada_ordenada() as parar:
    signal.raise_signal(signal.SIGTERM)
    print("parando", parar.is_set(), flush=True)
    signal.raise_signal(signal.SIGTERM)
    print("nunca chega aqui", flush=True)
"""
    processo = subprocess.run(  # noqa: S603
        [sys.executable, "-c", codigo], capture_output=True, encoding="utf-8", timeout=30
    )
    assert processo.returncode == 130
    assert processo.stdout.strip() == "parando True"
