from importlib.metadata import version

import crivo


def test_versao_do_pacote_igual_a_dos_metadados():
    assert crivo.__version__ == version("crivo")
