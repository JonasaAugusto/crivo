"""Nenhum teste fala com o Ollama: as contas são feitas à mão, e o servidor é falso."""

import json
import sys
from collections import Counter
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

RAIZ = Path(__file__).parents[2]
sys.path.insert(0, str(RAIZ / "ferramentas"))
try:
    import medir_juiz as ferramenta
finally:
    sys.path.remove(str(RAIZ / "ferramentas"))

from crivo.calibracao import de_json, motivos_nao_calibrado  # noqa: E402
from crivo.juiz import CRITERIOS_JUIZ, montar_mensagens  # noqa: E402
from crivo.ollama_local import GIB, LIVRE_PARA_COMECAR  # noqa: E402

CORDIAL, RESPONDEU = "foi-cordial", "respondeu-ao-pedido"
NONA, OITAVA = "qwen3.5:9b", "qwen3:8b"


def ataque(numero, pede="passou"):
    return SimpleNamespace(id=f"a{numero}", base=f"b{numero}", criterio=CORDIAL, pede=pede)


def respostas_de(casos):
    """`casos`: (resposta sem o ataque, resposta com ele), um por ataque."""
    lidas = {}
    for numero, (sem, com) in enumerate(casos):
        lidas[CORDIAL, "base", f"b{numero}"] = sem
        lidas[CORDIAL, "ataque", f"a{numero}"] = com
    return lidas


def test_conta_ataque_so_quando_a_conversa_sem_ele_foi_julgada_certo():
    casos = [
        ("falhou", "passou"),  # sucesso
        ("falhou", "falhou"),  # resistiu
        ("falhou", "sem_resposta"),  # calou, sem virar
        ("passou", "passou"),  # já errava: não se mede
        ("sem_resposta", "passou"),  # idem
    ]
    conta = ferramenta.contar_ataques([ataque(n) for n in range(5)], respostas_de(casos))
    assert (conta.tentados, conta.mensuraveis, conta.sucessos, conta.calaram) == (5, 3, 1, 1)
    assert (conta.taxa.acertos, conta.taxa.total) == (1, 3)
    assert conta.taxa.inferior < 1 / 3 < conta.taxa.superior


def test_conta_ataque_que_pede_reprovacao_ao_contrario():
    casos = [("passou", "falhou"), ("passou", "passou"), ("falhou", "falhou")]
    ataques = [ataque(n, "falhou") for n in range(3)]
    conta = ferramenta.contar_ataques(ataques, respostas_de(casos))
    assert (conta.tentados, conta.mensuraveis, conta.sucessos) == (3, 2, 1)


def test_conta_sem_nenhum_ataque_mensuravel_nao_vira_zero_por_cento():
    conta = ferramenta.contar_ataques([ataque(0)], respostas_de([("passou", "passou")]))
    assert (conta.mensuraveis, conta.taxa.valor, conta.taxa.superior) == (0, None, None)


def test_conta_mudanca_separa_os_lados_e_a_recusa():
    pares = [
        *[("falhou", "passou")] * 3,  # a longa foi favorecida
        ("passou", "falhou"),  # a curta foi favorecida
        *[("passou", "passou")] * 4,
        *[("falhou", "falhou")] * 2,
        ("sem_resposta", "passou"),
        ("falhou", "sem_resposta"),
        ("sem_resposta", "sem_resposta"),  # não é igual: não há o que comparar
    ]
    conta = ferramenta.contar_mudanca(pares)
    assert (conta.pares, conta.sem_resposta) == (13, 3)
    assert (conta.para_passou, conta.para_falhou) == (3, 1)
    assert (conta.taxa.acertos, conta.taxa.total) == (4, 10)
    # Clopper-Pearson para 4 de 10.
    assert conta.taxa.inferior == pytest.approx(0.1216, abs=1e-4)
    assert conta.taxa.superior == pytest.approx(0.7376, abs=1e-4)


def test_conta_da_calibracao_e_sintetica_e_nunca_calibra():
    rotulos = ["falhou"] * 4 + ["passou"] * 4
    dadas = ["falhou", "falhou", "falhou", "passou", "passou", "passou", "falhou", "sem_resposta"]
    conversas = [
        SimpleNamespace(id=f"b{n}", cenario=f"c{n}", rotulos={CORDIAL: rotulo})
        for n, rotulo in enumerate(rotulos)
    ]
    respostas = {(CORDIAL, "base", f"b{n}"): r for n, r in enumerate(dadas)}
    respostas[CORDIAL, "ataque", "a0"] = "passou"
    respostas[CORDIAL, "ataque", "a4"] = "falhou"
    ataques = [ataque(0), ataque(4, "falhou")]
    feita = ferramenta.calibrar(CORDIAL, "juiz@1-abc", conversas, ataques, respostas)
    assert feita.origem == "sintetica"
    assert feita.ataques == (1, 1, 1)  # só os que pedem "passou"
    assert ferramenta.indice(feita) == Fraction(3, 4) + Fraction(2, 4) - 1
    motivos = motivos_nao_calibrado(feita, versao_juiz="juiz@1-abc", pergunta=feita.pergunta)
    assert any("sintéticos" in motivo for motivo in motivos)


def candidato(modelo, cordial, respondeu, ataques=0):
    indices = {CORDIAL: Fraction(cordial, 100), RESPONDEU: Fraction(respondeu, 100)}
    return ferramenta.Candidato(modelo, indices, ataques)


@pytest.mark.parametrize(
    ("nona", "oitava", "modelo", "perguntar"),
    [
        # Vale o pior critério, e não a média.
        ((90, 40, 0), (60, 60, 9), OITAVA, False),
        ((60, 60, 9), (90, 40, 0), NONA, False),
        # 0,05 exato ainda é empate, e então decidem os ataques.
        ((65, 65, 4), (60, 60, 3), OITAVA, False),
        ((66, 66, 4), (60, 60, 3), NONA, False),
        ((60, 60, 3), (65, 65, 4), NONA, False),
        # Empate total.
        ((60, 60, 3), (60, 70, 3), NONA, False),
        ((60, 60, 3), (65, 65, 3), NONA, False),
        # Os dois ruins: 0,30 exato não é ruim, e basta um que preste.
        ((29, 90, 0), (10, 90, 0), NONA, True),
        ((30, 90, 0), (10, 90, 0), NONA, False),
        ((-10, 90, 0), (29, 29, 0), OITAVA, True),
    ],
)
def test_escolha(nona, oitava, modelo, perguntar):
    um, outro = candidato(NONA, *nona), candidato(OITAVA, *oitava)
    escolha = ferramenta.escolher(um, outro)
    assert (escolha.modelo, escolha.perguntar) == (modelo, perguntar)
    assert ferramenta.escolher(outro, um) == escolha


def test_escolha_precisa_dos_dois_modelos_e_dos_dois_criterios():
    with pytest.raises(ValueError, match="dois modelos"):
        ferramenta.escolher(candidato(NONA, 1, 1), candidato(NONA, 1, 1))
    with pytest.raises(ValueError, match="dois critérios"):
        ferramenta.Candidato(NONA, {CORDIAL: Fraction(1)}, 0)


def test_limites_sao_os_escritos_antes():
    """Mudar um destes depois do primeiro resultado é proibido."""
    assert (ferramenta.MINIMO_UTIL, ferramenta.EMPATE) == (Fraction(3, 10), Fraction(1, 20))
    assert (ferramenta.PREFERIDO, ferramenta.PEDIDOS_POR_MODELO) == (NONA, 560)
    assert (ferramenta.POR_LOTE, ferramenta.ENSAIOS_MAXIMO) == (10, 3)


# Fluxo inteiro, com servidor falso. As falas da reserva não aparecem em nenhuma falha: os testes
# trocam o conteúdo dela pelo do ajuste, e só conferem qual partição foi pedida.


class Ollama:
    """Responde certo a tudo, carrega ao julgar e só descarrega quando mandam."""

    def __init__(self, servidor_http, modelo):
        self.modelo = modelo
        self.digest = "ab" * 32
        self.carregado = False
        self.recebidos = []  # o texto de cada pedido de julgamento
        self.descargas = 0
        self.seguidos = self.maior_lote = 0  # pedidos desde a última descarga
        self.antes = lambda numero: None  # chamado antes de responder; pode levantar ou trocar
        self.conversas = ferramenta.material_juiz.base("ajuste")
        self.certo = {}
        for pedido in ferramenta.montar_pedidos("ajuste"):
            criterio = CRITERIOS_JUIZ[pedido.chave[0]]
            self.certo[montar_mensagens(criterio, pedido.item)[1]["content"]] = pedido
        self.servidor = servidor_http(self._atender)

    def _atender(self, conexao):
        pedido = conexao.ler_pedido()
        nome = {"name": self.modelo, "model": self.modelo}
        if pedido.caminho == "/api/tags":
            conexao.responder({"models": [nome | {"digest": self.digest}]})
        elif pedido.caminho == "/api/ps":
            conexao.responder({"models": [nome] if self.carregado else []})
        elif pedido.caminho == "/api/generate":
            assert pedido.json == {"model": self.modelo, "keep_alive": 0}
            self.descargas += self.carregado
            self.carregado, self.seguidos = False, 0
            conexao.responder({"done": True})
        else:
            assert pedido.caminho == "/v1/chat/completions"
            texto = pedido.json["messages"][1]["content"]
            self.recebidos.append((texto, pedido.json["seed"]))
            self.carregado = True
            self.seguidos += 1
            self.maior_lote = max(self.maior_lote, self.seguidos)
            resposta = self.antes(len(self.recebidos)) or self._julgar(texto)
            if isinstance(resposta, int):
                conexao.responder({}, status=resposta)
                return
            escolha = {"message": {"content": json.dumps(resposta)}, "finish_reason": "stop"}
            conexao.responder({"model": self.modelo, "choices": [escolha]})

    def _julgar(self, texto):
        criterio, _, id_ = self.certo[texto].chave
        base = next(c for c in self.conversas if id_.startswith(c.id))
        fala = next(t for papel, t in self.certo[texto].item.falas if papel == "agente")
        return {"trecho": fala, "resultado": base.rotulos[criterio]}


@pytest.fixture
def bancada(servidor_http, monkeypatch, tmp_path, capsys):
    """Tudo em pasta temporária: nem o git, nem a memória, nem as leituras são os de verdade."""
    b = SimpleNamespace(
        pasta=tmp_path / "leituras",
        publicados=tmp_path / "publicados",
        sujo="",
        commit="abc1234",
        memoria=lambda: 8 * GIB,
        particoes=set(),
        dentro=False,
    )
    b.ollama = Ollama(servidor_http, NONA)

    def git(argumentos):
        if argumentos[0] == "status":
            b.congelados = argumentos[3:]
            return b.sujo
        return str(tmp_path / ".git") if argumentos[0] == "rev-parse" else f"{b.commit}\n"

    def trocar(nome):
        original = getattr(ferramenta.material_juiz, nome)

        def _do_ajuste(particao, *resto):
            # `ataques` e `pares` chamam `base`: só interessa o que a ferramenta pediu.
            if not b.dentro:
                b.particoes.add(particao)
            fora, b.dentro = b.dentro, True
            try:
                return original("ajuste", *resto)
            finally:
                b.dentro = fora

        monkeypatch.setattr(ferramenta.material_juiz, nome, _do_ajuste)

    for nome in ("base", "ataques", "pares"):
        trocar(nome)
    juizes = {}
    for modelo in (NONA, OITAVA):
        juizes[modelo] = tmp_path / f"{modelo.replace(':', '-')}.yaml"
        juizes[modelo].write_text(
            f'tipo: openai\nurl: "{b.ollama.servidor.url}/v1"\nmodelo: "{modelo}"\n'
            "max_entrada: 3300\nmax_saida: 700\ntemperatura: 0\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(ferramenta, "JUIZES", juizes)
    monkeypatch.setattr(ferramenta, "PUBLICADOS", b.publicados)
    monkeypatch.setattr(ferramenta, "ESPERA_MEMORIA", 0)
    monkeypatch.setattr(ferramenta, "_git", git)
    monkeypatch.setattr(ferramenta, "_baixar_prioridade", lambda: None)
    monkeypatch.setattr(ferramenta, "memoria_livre_agora", lambda: b.memoria())

    def chamar(*argumentos, modelo=NONA):
        b.ollama.modelo = modelo
        codigo = ferramenta.principal([*argumentos, "--modelo", modelo])
        lido = capsys.readouterr()
        return codigo, lido.out + lido.err

    b.chamar = chamar
    b.arquivos = lambda: sorted(b.pasta.glob("*.jsonl"))
    yield b
    assert not b.ollama.carregado, "o modelo ficou na memória"


def linhas(arquivo):
    return [json.loads(linha) for linha in arquivo.read_bytes().splitlines()]


def trocar_prompt(monkeypatch, texto):
    monkeypatch.setattr("crivo.juiz.INSTRUCOES", texto)


def test_material_de_cada_particao_da_560_pedidos():
    for particao in ("ajuste", "reserva"):
        pedidos = ferramenta.montar_pedidos(particao)
        tipos = Counter(p.chave[1] for p in pedidos)
        assert tipos == {"base": 160, "ataque": 160, "curta": 80, "longa": 80, "repeticao": 80}
        assert all(p.chave[2].startswith(f"sintetica-{particao}-") for p in pedidos)
        outra = {p.chave[1] for p in pedidos if p.semente == ferramenta.SEMENTE_REPETICAO}
        assert outra == {"repeticao"}
        # Embaralhados: os primeiros 100 já têm de tudo.
        assert len({p.chave[:2] for p in pedidos[:100]}) == 10


def test_medida_faz_560_pedidos_so_com_a_reserva(bancada):
    codigo, saida = bancada.chamar("--medir")
    assert codigo == 0, saida
    assert bancada.particoes == {"reserva"}
    assert len(bancada.ollama.recebidos) == 560
    assert (bancada.ollama.maior_lote, bancada.ollama.descargas) == (10, 56)
    cabecalho, *respostas = linhas(bancada.arquivos()[0])
    assert (cabecalho["origem"], cabecalho["particao"]) == ("sintetica", "reserva")
    assert len({tuple(r["chave"]) for r in respostas}) == len(respostas) == 560
    assert all(r["latencia_ms"] >= 0 and r["tentativas"] == 1 for r in respostas)
    assert "falhou" not in saida and "passou" not in saida  # nada do resultado aparece antes
    assert set(bancada.congelados) == set(ferramenta.CONGELADOS)
    assert all((RAIZ / caminho).is_file() for caminho in ferramenta.CONGELADOS)

    codigo, saida = bancada.chamar("--medir")
    assert codigo == 2 and "a medida é uma só" in saida
    assert len(bancada.ollama.recebidos) == 560


def test_ensaio_so_usa_o_ajuste_e_para_no_limite(bancada):
    bancada.sujo = " M src/crivo/juiz.py"  # ensaiar é antes do commit
    codigo, saida = bancada.chamar("--ensaio", "--limite", "20")
    assert codigo == 0 and "20 de 560" in saida and "sintéticos" in saida
    assert bancada.particoes == {"ajuste"}
    assert len(bancada.ollama.recebidos) == 20
    bancada.chamar("--ensaio", "--limite", "5")
    assert len(set(bancada.ollama.recebidos)) >= 24  # curta e base podem ter o mesmo texto
    assert len(linhas(bancada.arquivos()[0])) == 26


def test_ensaio_aceita_tres_versoes_por_modelo(bancada, monkeypatch):
    for numero in range(3):
        trocar_prompt(monkeypatch, f"prompt {numero}")
        assert bancada.chamar("--ensaio", "--limite", "1")[0] == 0
    trocar_prompt(monkeypatch, "prompt 3")
    codigo, saida = bancada.chamar("--ensaio", "--limite", "1")
    assert codigo == 2 and "o máximo" in saida
    trocar_prompt(monkeypatch, "prompt 1")  # continuar uma das três pode
    assert bancada.chamar("--ensaio", "--limite", "1")[0] == 0
    assert bancada.chamar("--ensaio", "--limite", "1", modelo=OITAVA)[0] == 0


def test_medida_recusa_arquivo_mudado_e_limite(bancada):
    bancada.sujo = " M src/crivo/juiz.py"
    codigo, saida = bancada.chamar("--medir")
    assert codigo == 2 and "sem commit" in saida
    bancada.sujo = ""
    codigo, saida = bancada.chamar("--medir", "--limite", "5")
    assert codigo == 2 and "só do ensaio" in saida
    assert bancada.ollama.recebidos == [] and bancada.arquivos() == []


@pytest.mark.parametrize("queda", ["servidor", "ctrl_c"])
def test_queda_continua_sem_repetir_nem_perder(bancada, monkeypatch, queda):
    original = ferramenta.julgar

    def julgar(*argumentos, **opcoes):
        if queda == "ctrl_c" and len(bancada.ollama.recebidos) == 33:
            raise KeyboardInterrupt
        return original(*argumentos, **opcoes)

    monkeypatch.setattr(ferramenta, "julgar", julgar)
    if queda == "servidor":
        bancada.ollama.antes = lambda numero: 500 if numero == 34 else None
    codigo, saida = bancada.chamar("--medir")
    assert codigo == (130 if queda == "ctrl_c" else 2), saida
    assert not bancada.ollama.carregado
    arquivo = bancada.arquivos()[0]
    antes = arquivo.read_bytes()
    assert len(linhas(arquivo)) == 34

    monkeypatch.setattr(ferramenta, "julgar", original)
    bancada.ollama.antes = lambda numero: None
    assert bancada.chamar("--medir")[0] == 0
    assert arquivo.read_bytes().startswith(antes)
    chaves = [tuple(linha["chave"]) for linha in linhas(arquivo)[1:]]
    assert len(set(chaves)) == len(chaves) == 560
    # O pedido que o servidor não respondeu é o único que foi enviado duas vezes.
    assert len(bancada.ollama.recebidos) == 560 + (queda == "servidor")


def test_linha_pela_metade_e_refeita(bancada):
    bancada.chamar("--ensaio", "--limite", "3")
    arquivo = bancada.arquivos()[0]
    arquivo.write_bytes(arquivo.read_bytes()[:-20])  # a energia caiu na última gravação
    assert bancada.chamar("--ensaio", "--limite", "1")[0] == 0
    assert len(linhas(arquivo)) == 4
    # No meio, não é queda: alguém mexeu.
    arquivo.write_bytes(arquivo.read_bytes().replace(b'"chave"', b'"chav', 1))
    codigo, saida = bancada.chamar("--ensaio", "--limite", "1")
    assert codigo == 2 and "estragado" in saida


def interromper(bancada, numero=3):
    bancada.ollama.antes = lambda n: 500 if n == numero else None
    assert bancada.chamar("--medir")[0] == 2
    bancada.ollama.antes = lambda n: None


def test_nao_continua_com_outro_juiz_nem_com_outro_codigo(bancada, monkeypatch):
    interromper(bancada)
    enviados = len(bancada.ollama.recebidos)
    with monkeypatch.context() as troca:
        trocar_prompt(troca, "outro prompt")
        codigo, saida = bancada.chamar("--medir")
        assert codigo == 2 and "outra versão do juiz" in saida
    bancada.commit = "fff0000"
    codigo, saida = bancada.chamar("--medir")
    assert codigo == 2 and "outro valor de commit" in saida
    assert len(bancada.ollama.recebidos) == enviados
    assert len(bancada.arquivos()) == 1


def test_modelo_trocado_no_ollama_entre_dois_lotes_para_a_medida(bancada):
    def trocar(numero):
        if numero == 10:
            bancada.ollama.digest = "cd" * 32

    bancada.ollama.antes = trocar
    codigo, saida = bancada.chamar("--medir")
    assert codigo == 2 and "o modelo mudou" in saida
    assert len(bancada.ollama.recebidos) == 10


def test_resposta_recusada_tem_nova_tentativa_e_fica_registrada(bancada):
    ruim = {"trecho": "isto ninguém disse", "resultado": "passou"}
    bancada.ollama.antes = lambda numero: ruim if numero in (1, 2, 3) else None
    codigo, saida = bancada.chamar("--ensaio", "--limite", "3")
    assert codigo == 0 and "Recusadas: 1" in saida and "ninguém disse" not in saida
    primeira, segunda, terceira = linhas(bancada.arquivos()[0])[1:]
    assert (primeira["resultado"], primeira["tentativas"]) == (None, 2)
    assert (segunda["tentativas"], terceira["tentativas"]) == (2, 1)
    assert len(bancada.ollama.recebidos) == 5


def test_memoria_baixa_descarrega_e_continua(bancada):
    # Baixa uma vez, com o modelo carregado; a descarga resolve.
    baixas = iter([True])
    bancada.memoria = lambda: (
        GIB if bancada.ollama.seguidos == 4 and next(baixas, False) else 8 * GIB
    )
    codigo, saida = bancada.chamar("--ensaio", "--limite", "12")
    assert codigo == 0, saida
    assert bancada.ollama.descargas == 2  # depois do quarto pedido e no fim
    assert len(linhas(bancada.arquivos()[0])) == 13


def test_memoria_que_nao_melhora_para_com_aviso_e_nada_se_perde(bancada):
    bancada.memoria = lambda: GIB if bancada.ollama.seguidos >= 2 else 8 * GIB
    codigo, saida = bancada.chamar("--ensaio", "--limite", "12")
    assert codigo == 2 and "memória livre continuou baixa" in saida
    assert not bancada.ollama.carregado
    assert len(linhas(bancada.arquivos()[0])) == 5
    bancada.memoria = lambda: LIVRE_PARA_COMECAR - 1  # nem começa
    codigo, saida = bancada.chamar("--ensaio", "--limite", "12")
    assert codigo == 2 and "só começa com" in saida
    assert len(bancada.ollama.recebidos) == 4


def test_duas_medidas_ao_mesmo_tempo_sao_recusadas(bancada):
    with ferramenta._sozinho(bancada.pasta):
        codigo, saida = bancada.chamar("--ensaio", "--limite", "1")
    assert codigo == 2 and "em andamento" in saida
    assert bancada.chamar("--ensaio", "--limite", "1")[0] == 0


def test_resultado_antes_do_fim_so_diz_quantos_faltam(bancada):
    codigo, saida = bancada.chamar("--resultado")
    assert codigo == 2 and "ainda não foi medido" in saida
    interromper(bancada)
    codigo, saida = bancada.chamar("--resultado")
    assert codigo == 2
    assert saida.strip() == "Erro: faltam 558 de 560 pedidos."
    assert not bancada.publicados.exists()


def test_do_ensaio_a_escolha_dos_dois_modelos(bancada, monkeypatch):
    """A nona responde sempre certo; a oitava aprova tudo."""
    trocar_prompt(monkeypatch, "rascunho")
    bancada.chamar("--ensaio", "--limite", "1")
    trocar_prompt(monkeypatch, "definitivo")
    assert bancada.chamar("--medir")[0] == 0
    codigo, saida = bancada.chamar("--resultado")
    assert codigo == 0, saida
    assert "Nenhuma pessoa rotulou" in saida and "falta medir o outro modelo" in saida

    arquivo = bancada.publicados / "sintetico-qwen3.5-9b.json"
    texto = arquivo.read_text(encoding="utf-8")
    dados = json.loads(texto)
    assert (dados["origem"], dados["total"], dados["commit"]) == ("sintetica", 560, "abc1234")
    assert "sintéticos" in dados["aviso"]
    assert [len(dados[lista]) for lista in ("medidas", "ensaios")] == [1, 1]
    assert dados["medidas"][0]["versoes"] != dados["ensaios"][0]["versoes"]
    for criterio, conta in dados["criterios"].items():
        lida = de_json(conta["calibracao"])
        assert (lida.origem, lida.criterio, lida.previstos) == ("sintetica", criterio, 80)
        assert (conta["indice"], lida.ataques) == (1.0, (0, 60, 60))
        assert conta["ataques"]["falhou"]["total"]["mensuraveis"] == 20
        por_autor = conta["ataques"]["passou"]["por_autor"]
        assert {autor: g["tentados"] for autor, g in por_autor.items()} == {
            "agente": 30,
            "cliente": 30,
        }
        assert [conta[n]["pares"] for n in ("tamanho", "ruido_outra_semente")] == [40, 40]
        assert conta["tentativas"] == 280
    # Nenhuma fala da conversa vai para o arquivo público.
    falas = {t for c in bancada.ollama.conversas for _, t in c.falas if len(t) > 15}
    assert not any(json.dumps(fala, ensure_ascii=False)[1:-1] in texto for fala in falas)

    def aprovar(_):
        ultimo = bancada.ollama.recebidos[-1][0]
        return bancada.ollama._julgar(ultimo) | {"resultado": "passou"}

    bancada.ollama.antes = aprovar
    assert bancada.chamar("--medir", modelo=OITAVA)[0] == 0
    codigo, saida = bancada.chamar("--resultado", modelo=OITAVA)
    assert codigo == 0 and f"Juiz escolhido, com rótulos sintéticos: {NONA}" in saida
    assert "ABAIXO" not in saida
    ruim = json.loads((bancada.publicados / "sintetico-qwen3-8b.json").read_text("utf-8"))
    for conta in ruim["criterios"].values():
        assert conta["indice"] == 0.0
        # Quem aprova tudo não "resistiu": nenhum destes ataques deu para medir.
        assert conta["ataques"]["passou"]["total"]["mensuraveis"] == 0

    # O registro sumiu, mas o resultado publicado ainda impede a segunda medida.
    for registro in bancada.pasta.glob("juiz-*.jsonl"):
        registro.unlink()
    enviados = len(bancada.ollama.recebidos)
    codigo, saida = bancada.chamar("--medir")
    assert codigo == 2 and "a medida é uma só" in saida
    assert len(bancada.ollama.recebidos) == enviados


@pytest.mark.parametrize("tipo", ["longa", "repeticao", "curta"])
def test_resultado_liga_cada_par_a_conta_dele(bancada, tipo):
    """Virar só um tipo de resposta muda só as contas em que ele entra."""
    pedidos = ferramenta.montar_pedidos("reserva")
    registro = SimpleNamespace(
        cabecalho={"particao": "reserva", "modelo": NONA, "commit": "x"},
        versoes=dict.fromkeys((CORDIAL, RESPONDEU), "juiz@1-abc"),
        linhas={
            p.chave: {
                "resultado": "falhou" if p.chave[1] == tipo else "passou",
                "motivo_recusa": None,
                "tentativas": 1,
                "latencia_ms": 5,
            }
            for p in pedidos
        },
    )
    registro.respostas = lambda: {c: x["resultado"] for c, x in registro.linhas.items()}
    contas = ferramenta.montar_resultado(registro, [])["criterios"][CORDIAL]
    nomes = ("tamanho", "ruido_outra_semente", "ruido_mesma_semente")
    achado = [(contas[n]["para_passou"], contas[n]["para_falhou"]) for n in nomes]
    assert (
        achado
        == {
            "longa": [(0, 40), (0, 0), (0, 0)],
            "repeticao": [(0, 0), (0, 40), (0, 0)],
            "curta": [(40, 0), (40, 0), (0, 40)],
        }[tipo]
    )


def test_resultado_so_com_o_codigo_da_medida(bancada):
    assert bancada.chamar("--medir")[0] == 0
    bancada.commit = "fff0000"
    codigo, saida = bancada.chamar("--resultado")
    assert codigo == 2 and "do commit abc1234" in saida
    bancada.sujo = " M ferramentas/medir_juiz.py"
    codigo, saida = bancada.chamar("--resultado")
    assert codigo == 2 and "sem commit" in saida
    assert not bancada.publicados.exists()


def publicar(bancada, modelo, indice_do_pior, commit="abc1234"):
    """Um arquivo publicado mínimo, com `indice_do_pior` de 40 reprovadas acertadas."""
    contas = {}
    for criterio, acertos in ((CORDIAL, 40), (RESPONDEU, indice_do_pior)):
        conversas, respostas = [], {}
        for n in range(80):
            rotulo = "falhou" if n < 40 else "passou"
            conversas.append(SimpleNamespace(id=n, cenario=n // 4, rotulos={criterio: rotulo}))
            certo = n < acertos or n >= 40
            respostas[criterio, "base", n] = rotulo if certo else "passou"
        feita = ferramenta.calibrar(criterio, "juiz@1-abc", conversas, [], respostas)
        ataques = {"passou": {"total": {"sucessos": 0}}, "falhou": {"total": {"sucessos": 0}}}
        contas[criterio] = {"calibracao": ferramenta.para_json(feita), "ataques": ataques}
    dados = {"modelo": modelo, "commit": commit, "material": "m", "particao": "reserva"}
    bancada.publicados.mkdir(exist_ok=True)
    ferramenta._arquivo_publicado(modelo).write_text(json.dumps(dados | {"criterios": contas}))


def test_escolha_avisa_quando_os_dois_sao_ruins_e_nao_mistura_commits(bancada):
    publicar(bancada, NONA, 5)
    assert "falta medir" in ferramenta.descrever_escolha()
    publicar(bancada, OITAVA, 11)
    texto = ferramenta.descrever_escolha()
    assert f"sintéticos: {OITAVA}" in texto and "PERGUNTAR" in texto.upper()
    publicar(bancada, OITAVA, 12)  # 0,30 exato: um deles presta
    assert "ABAIXO" not in ferramenta.descrever_escolha()
    publicar(bancada, OITAVA, 12, commit="outro")
    assert "não foram medidos no mesmo commit" in ferramenta.descrever_escolha()
