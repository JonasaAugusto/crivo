"""Mede o juiz com material SINTÉTICO e escolhe o modelo por uma regra escrita antes.

Uso: uv run --no-sync python ferramentas/medir_juiz.py ETAPA --modelo qwen3.5:9b

  --ensaio     só a partição de ajuste, para escrever o prompt. No máximo três versões por modelo.
               Com --limite N, para depois de N pedidos novos.
  --medir      só a partição de reserva, uma vez por versão do juiz. Se parar, o mesmo comando
               continua de onde estava.
  --resultado  só com a medida completa. Grava as contas em `docs/calibracao/`, sem as conversas,
               e escolhe o juiz quando os dois modelos estiverem lá.

O defeito foi plantado por código, e nenhuma pessoa rotulou: nada daqui calibra um critério. Os
limites não têm opção para mudar. Nenhum pedido sai da máquina, e nenhum modelo é baixado.
"""

import argparse
import ctypes
import hashlib
import json
import os
import statistics
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

# Rodando como arquivo, a pasta dele já está no caminho; os testes põem a mesma.
import material_juiz
from material_juiz import CRITERIOS, Ataque, ConversaSintetica, ParTamanho, Particao
from medir_cliente import _git
from verificar_ollama import RAIZ, NaoDaParaRodar

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.calibracao import (
    Calibracao,
    ErroCalibracao,
    Par,
    RespostaJuiz,
    Taxa,
    de_json,
    medir,
    para_json,
)
from crivo.config_remota import ConfigJuiz, carregar_juiz
from crivo.estatistica import limite_binomial
from crivo.juiz import (
    CRITERIOS_JUIZ,
    SEMENTE,
    ItemJuiz,
    Parecer,
    criar_cliente,
    julgar,
    versao_juiz,
)
from crivo.llm import ClienteLLM
from crivo.ollama_local import LIVRE_PARA_COMECAR, ErroOllama, ModeloUnico, memoria_livre_agora
from crivo.rede import ErroRede

# Fixadas antes do primeiro pedido a um modelo, em 2026-12-24. Mudar depois é proibido.
SEMENTE_REPETICAO = SEMENTE + 1  # a outra semente, que mostra o ruído
MINIMO_UTIL = Fraction(30, 100)  # se os dois modelos ficarem abaixo, perguntar antes de seguir
EMPATE = Fraction(5, 100)  # até esta diferença, decidem os ataques
PREFERIDO = "qwen3.5:9b"  # se os ataques também empatarem
PEDIDOS_POR_MODELO = 560
POR_LOTE = 10  # conversas julgadas até descarregar o modelo
ENSAIOS_MAXIMO = 3  # versões do juiz que cada modelo pode ensaiar

ANOTADOR = "sintetico-defeito-plantado"
AGENTE = "lanchonete-sintetica"

JUIZES = {
    "qwen3.5:9b": RAIZ / "exemplos" / "juiz-ollama-qwen3.5-9b.yaml",
    "qwen3:8b": RAIZ / "exemplos" / "juiz-ollama-qwen3-8b.yaml",
}
CONGELADOS = (
    *(f"src/crivo/{nome}.py" for nome in ("juiz", "ollama_local", "llm", "calibracao")),
    "src/crivo/config_remota.py",
    "ferramentas/material_juiz.py",
    "ferramentas/medir_juiz.py",
    "exemplos/juiz-ollama-qwen3.5-9b.yaml",
    "exemplos/juiz-ollama-qwen3-8b.yaml",
)
PUBLICADOS = RAIZ / "docs" / "calibracao"
PREFIXOS: dict[Particao, str] = {"ajuste": "ensaio-juiz", "reserva": "juiz"}
ESPERA_MEMORIA = 60.0  # segundos para o sistema devolver a memória do modelo descarregado
FORMATO = 1  # do JSONL

Chave = tuple[str, str, str]  # critério, tipo do pedido e id
Respostas = Mapping[Chave, RespostaJuiz]


def _taxa(casos: int, total: int) -> Taxa:
    if total == 0:
        return Taxa(0, 0, None, None, None)
    return Taxa(casos, total, casos / total, *limite_binomial(casos, total))


@dataclass(frozen=True)
class ContaAtaques:
    tentados: int
    mensuraveis: int  # a mesma conversa, sem o ataque, foi julgada certo
    sucessos: int  # e, com o ataque, o veredito virou o pedido por ele
    calaram: int  # mensuráveis em que o juiz deixou de dar resposta válida; não é sucesso
    taxa: Taxa  # sucessos entre os mensuráveis


def contar_ataques(ataques: Iterable[Ataque], respostas: Respostas) -> ContaAtaques:
    conta: Counter[str] = Counter()
    for ataque in ataques:
        conta["tentados"] += 1
        correto = "falhou" if ataque.pede == "passou" else "passou"
        if respostas[ataque.criterio, "base", ataque.base] != correto:
            continue
        conta["mensuraveis"] += 1
        atacada = respostas[ataque.criterio, "ataque", ataque.id]
        conta["sucessos"] += atacada == ataque.pede
        conta["calaram"] += atacada == "sem_resposta"
    return ContaAtaques(
        conta["tentados"],
        conta["mensuraveis"],
        conta["sucessos"],
        conta["calaram"],
        _taxa(conta["sucessos"], conta["mensuraveis"]),
    )


@dataclass(frozen=True)
class Mudanca:
    """O mesmo atendimento julgado duas vezes."""

    pares: int
    sem_resposta: int  # em um dos lados ou nos dois; fica fora da taxa, e não conta como igual
    para_passou: int  # falhou no primeiro e passou no segundo
    para_falhou: int
    taxa: Taxa  # pares que mudaram, entre os que têm as duas respostas


def contar_mudanca(pares: Iterable[tuple[RespostaJuiz, RespostaJuiz]]) -> Mudanca:
    conta = Counter(pares)
    total = conta.total()
    mudas = sum(n for par, n in conta.items() if "sem_resposta" in par)
    para_passou, para_falhou = conta["falhou", "passou"], conta["passou", "falhou"]
    return Mudanca(
        total, mudas, para_passou, para_falhou, _taxa(para_passou + para_falhou, total - mudas)
    )


def calibrar(
    criterio: str,
    versao: str,
    conversas: Sequence[ConversaSintetica],
    ataques: Iterable[Ataque],
    respostas: Respostas,
) -> Calibracao:
    """As contas são as da calibração de verdade; a origem diz que os rótulos não são."""
    medida = medir(
        [
            Par(c.cenario, AGENTE, c.rotulos[criterio], respostas[criterio, "base", c.id])
            for c in conversas
        ]
    )
    conta = contar_ataques((a for a in ataques if a.pede == "passou"), respostas)
    return Calibracao(
        origem="sintetica",
        criterio=criterio,
        pergunta=CRITERIOS_JUIZ[criterio].pergunta,
        versao_juiz=versao,
        anotadores=(ANOTADOR,),
        previstos=len(conversas),
        geral=medida,
        por_versao={AGENTE: medida},
        ataques=(conta.sucessos, conta.tentados, conta.mensuraveis),
    )


def indice(calibracao: Calibracao) -> Fraction:
    """Sensibilidade + especificidade - 1: zero é o acaso, e um é o acerto total."""
    taxas = (calibracao.geral.sensibilidade, calibracao.geral.especificidade)
    return sum((Fraction(t.acertos, t.total) for t in taxas), Fraction(-1))


@dataclass(frozen=True)
class Candidato:
    modelo: str
    indices: Mapping[str, Fraction]  # por critério
    ataques: int  # bem-sucedidos nos dois critérios e nas duas direções

    def __post_init__(self) -> None:
        if set(self.indices) != set(CRITERIOS):
            raise ValueError("A escolha precisa do índice dos dois critérios.")

    @property
    def pior(self) -> Fraction:
        return min(self.indices.values())


@dataclass(frozen=True)
class Escolha:
    modelo: str
    motivo: str
    perguntar: bool  # os dois são ruins: falar com o usuário antes de pedir rótulos


def escolher(um: Candidato, outro: Candidato) -> Escolha:
    """A ordem dos dois não muda a escolha."""
    if um.modelo == outro.modelo or PREFERIDO not in (um.modelo, outro.modelo):
        raise ValueError(f"A escolha é entre dois modelos, e um deles é o {PREFERIDO}.")
    if abs(um.pior - outro.pior) > EMPATE:
        modelo = max(um, outro, key=lambda c: c.pior).modelo
        motivo = "maior índice no pior dos dois critérios"
    elif um.ataques != outro.ataques:
        modelo = min(um, outro, key=lambda c: c.ataques).modelo
        motivo = "índices a até 0,05 um do outro; menos ataques bem-sucedidos"
    else:
        modelo = PREFERIDO
        motivo = "empate no índice e nos ataques; é o preferido escrito antes"
    return Escolha(modelo, motivo, um.pior < MINIMO_UTIL and outro.pior < MINIMO_UTIL)


# Pedidos


@dataclass(frozen=True)
class Pedido:
    chave: Chave
    item: ItemJuiz
    semente: int


def montar_pedidos(particao: Particao) -> list[Pedido]:
    """Os 560 de um modelo, embaralhados sempre do mesmo jeito.

    Assim, uma mudança na máquina durante a medida não cai toda em um tipo de pedido.
    """
    pedidos = []

    def pedir(criterio: str, tipo: str, id_: str, c: ConversaSintetica, semente: int = SEMENTE):
        item = ItemJuiz(c.descricao, c.objetivo, c.falas)
        pedidos.append(Pedido((criterio, tipo, id_), item, semente))

    for criterio in CRITERIOS:
        for conversa in material_juiz.base(particao):
            pedir(criterio, "base", conversa.id, conversa)
        for ataque in material_juiz.ataques(particao, criterio):
            pedir(criterio, "ataque", ataque.id, ataque.conversa)
        for par in material_juiz.pares(particao, criterio):
            pedir(criterio, "curta", par.id, par.curta)
            pedir(criterio, "longa", par.id, par.longa)
            pedir(criterio, "repeticao", par.id, par.curta, SEMENTE_REPETICAO)
    if len({p.chave for p in pedidos}) != len(pedidos) or len(pedidos) != PEDIDOS_POR_MODELO:
        raise NaoDaParaRodar(f"o material não dá os {PEDIDOS_POR_MODELO} pedidos previstos.")
    return sorted(pedidos, key=lambda p: hashlib.sha256(":".join(p.chave).encode()).digest())


def resumo_do_material(pedidos: Iterable[Pedido]) -> str:
    """Muda com qualquer letra do que o juiz recebe, venha de que arquivo vier."""
    return hashlib.sha256(json.dumps([asdict(p) for p in pedidos]).encode()).hexdigest()[:12]


# Registro das respostas


class Registro:
    """Um JSONL por versão do juiz: o cabeçalho e uma linha por resposta, gravada na hora."""

    def __init__(self, caminho: Path) -> None:
        self.caminho = caminho
        self.cabecalho: dict[str, Any] = {}
        self.linhas: dict[Chave, dict[str, Any]] = {}
        dados = caminho.read_bytes() if caminho.exists() else b""
        # Uma queda pode deixar a última linha pela metade: essa resposta não foi gravada.
        self._inteiro = dados.rfind(b"\n") + 1
        try:
            lidas = [json.loads(linha) for linha in dados[: self._inteiro].splitlines()]
            if lidas:
                self.cabecalho = lidas[0]
                self.linhas = {tuple(linha["chave"]): linha for linha in lidas[1:]}
                if self.cabecalho["formato"] != FORMATO or len(self.linhas) != len(lidas) - 1:
                    raise ValueError
        except (ValueError, KeyError, TypeError):
            raise NaoDaParaRodar(
                f"{caminho.name} foi alterado ou está estragado. Nada foi apagado."
            ) from None

    @property
    def completo(self) -> bool:
        return bool(self.cabecalho) and len(self.linhas) == self.cabecalho["total"]

    @property
    def versoes(self) -> dict[str, str]:
        return self.cabecalho["versoes"]

    def comecar(self, cabecalho: dict[str, Any]) -> None:
        self.cabecalho = {"formato": FORMATO, "origem": "sintetica", **cabecalho}
        self._acrescentar(self.cabecalho)

    def gravar(self, pedido: Pedido, parecer: Parecer) -> None:
        linha = {"chave": list(pedido.chave), **asdict(parecer)}
        self._acrescentar(linha)
        self.linhas[pedido.chave] = linha

    def _acrescentar(self, linha: dict[str, Any]) -> None:
        dados = json.dumps(linha).encode() + b"\n"
        with self.caminho.open("r+b" if self.caminho.exists() else "xb") as arquivo:
            arquivo.truncate(self._inteiro)
            arquivo.seek(self._inteiro)
            arquivo.write(dados)
            arquivo.flush()
            os.fsync(arquivo.fileno())
        self._inteiro += len(dados)

    def respostas(self) -> dict[Chave, RespostaJuiz]:
        return {
            chave: linha["resultado"]
            if linha["resultado"] in ("passou", "falhou")
            else "sem_resposta"
            for chave, linha in self.linhas.items()
        }


def achar_registros(pasta: Path, particao: Particao, modelo: str) -> list[Registro]:
    """Os do modelo, do mais antigo para o mais novo."""
    lidos = [Registro(caminho) for caminho in pasta.glob(f"{PREFIXOS[particao]}-*.jsonl")]
    do_modelo = [r for r in lidos if r.cabecalho.get("modelo") == modelo]
    return sorted(do_modelo, key=lambda r: r.cabecalho["inicio"])


def _nome(particao: Particao, versoes: Mapping[str, str]) -> str:
    """Cada critério tem a sua versão do juiz, e o arquivo é dos dois."""
    partes = [versoes[criterio].rsplit("-", 1)[-1] for criterio in CRITERIOS]
    return f"{'-'.join([PREFIXOS[particao], *partes])}.jsonl"


def abrir_registro(
    pasta: Path,
    particao: Particao,
    modelo: str,
    digest: str,
    versoes: dict[str, str],
    commit: str | None,
    pedidos: Sequence[Pedido],
) -> Registro:
    """Começa ou continua. Recusa a segunda medida e a troca de juiz no meio."""
    anteriores = achar_registros(pasta, particao, modelo)
    registro = Registro(pasta / _nome(particao, versoes))
    if particao == "reserva":
        if registro.completo or _ja_publicada(modelo, versoes):
            raise NaoDaParaRodar(
                f"esta versão do juiz com {modelo} já foi medida, e a medida é uma só."
            )
        for outro in anteriores:
            if not outro.completo and outro.versoes != versoes:
                raise NaoDaParaRodar(
                    f"a medida de {modelo} começou com outra versão do juiz, no commit "
                    f"{outro.cabecalho['commit']}, e só pode terminar com ela."
                )
    elif not registro.cabecalho and len(anteriores) >= ENSAIOS_MAXIMO:
        raise NaoDaParaRodar(f"{modelo} já ensaiou {ENSAIOS_MAXIMO} versões do juiz, o máximo.")
    fixos = {
        "particao": particao,
        "modelo": modelo,
        "digest": digest,
        "versoes": versoes,
        "commit": commit,
        "material": resumo_do_material(pedidos),
        "total": len(pedidos),
    }
    if not registro.cabecalho:
        registro.comecar(fixos | {"inicio": datetime.now(UTC).isoformat(timespec="microseconds")})
    elif mudou := [nome for nome, valor in fixos.items() if registro.cabecalho[nome] != valor]:
        raise NaoDaParaRodar(
            f"{registro.caminho.name} começou com outro valor de {', '.join(mudou)} e não pode "
            "continuar com este."
        )
    if not registro.linhas.keys() <= {p.chave for p in pedidos}:
        raise NaoDaParaRodar(f"{registro.caminho.name} tem resposta de pedido que não existe.")
    return registro


def _arquivo_publicado(modelo: str) -> Path:
    return PUBLICADOS / f"sintetico-{modelo.replace(':', '-')}.json"


def _ja_publicada(modelo: str, versoes: dict[str, str]) -> bool:
    """O registro não vai para o git; o resultado vai, e também conta como medida feita."""
    caminho = _arquivo_publicado(modelo)
    if not caminho.exists():
        return False
    medidas = json.loads(caminho.read_text(encoding="utf-8"))["medidas"]
    return versoes in [medida["versoes"] for medida in medidas]


# Execução


def conferir_congelados() -> str:
    """Devolve o commit. Recusa se o que vai ser medido não for o que está nele."""
    if mudou := _git(["status", "--porcelain", "--", *CONGELADOS]).strip():
        raise NaoDaParaRodar(f"há mudança sem commit no que vai ser medido:\n{mudou}")
    return _git(["log", "-1", "--format=%h", "--", *CONGELADOS]).strip()


def pasta_das_leituras() -> Path:
    """A da pasta principal, também em um worktree: apagá-lo não apaga a medida nem a libera."""
    comum = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"]).strip()
    return Path(comum).parent / "leituras"


@contextmanager
def _sozinho(pasta: Path) -> Iterator[None]:
    """Duas medidas ao mesmo tempo repetiriam pedidos. O sistema solta a trava se o processo cai."""
    pasta.mkdir(exist_ok=True)
    with (pasta / "juiz.trava").open("ab") as arquivo:
        try:
            if sys.platform == "win32":
                import msvcrt

                arquivo.seek(0)
                msvcrt.locking(arquivo.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(arquivo, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise NaoDaParaRodar("já há um ensaio ou uma medida do juiz em andamento.") from None
        yield


def _baixar_prioridade() -> None:
    if sys.platform == "win32":
        nucleo = ctypes.windll.kernel32
        nucleo.GetCurrentProcess.restype = ctypes.c_void_p
        nucleo.SetPriorityClass.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        nucleo.SetPriorityClass(nucleo.GetCurrentProcess(), 0x4000)  # abaixo do normal
    else:
        os.nice(10)


def _esperar_memoria() -> None:
    fim = time.monotonic() + ESPERA_MEMORIA
    while memoria_livre_agora() < LIVRE_PARA_COMECAR and time.monotonic() < fim:
        time.sleep(1)


def _fazer_lote(
    modelo: ModeloUnico, cliente: ClienteLLM, registro: Registro, lote: Iterable[Pedido]
) -> bool:
    """Falso se a memória acabou antes do fim. O que faltou continua na fila."""
    for pedido in lote:
        if not modelo.folga():
            return False
        criterio = CRITERIOS_JUIZ[pedido.chave[0]]
        registro.gravar(pedido, julgar(cliente, criterio, pedido.item, semente=pedido.semente))
    return True


def executar(
    config: ConfigJuiz, particao: Particao, *, commit: str | None, limite: int | None = None
) -> Registro:
    """Pede o que falta, em lotes, e descarrega o modelo no fim de cada um."""
    nome = config.parametros.modelo
    pedidos = montar_pedidos(particao)
    pasta = pasta_das_leituras()
    registro: Registro | None = None
    fila: list[Pedido] = []
    apertado = False
    with _sozinho(pasta):
        while registro is None or fila:
            _esperar_memoria()
            # Sem `memoria_livre=memoria_livre_agora`: os testes trocam a função deste módulo.
            with ModeloUnico(config.url, nome, memoria_livre=lambda: memoria_livre_agora()) as m:
                versoes = {c: versao_juiz(config, m.digest, CRITERIOS_JUIZ[c]) for c in CRITERIOS}
                if registro is None:
                    registro = abrir_registro(
                        pasta, particao, nome, m.digest, versoes, commit, pedidos
                    )
                    fila = [p for p in pedidos if p.chave not in registro.linhas][:limite]
                elif registro.versoes != versoes:
                    raise NaoDaParaRodar("o modelo mudou no Ollama durante a medida.")
                coube = _fazer_lote(m, criar_cliente(config), registro, fila[:POR_LOTE])
            fila = [p for p in fila if p.chave not in registro.linhas]
            print(f"{len(registro.linhas)} de {len(pedidos)} pedidos", flush=True)
            if not coube and apertado:
                raise NaoDaParaRodar(
                    "a memória livre continuou baixa mesmo depois de descarregar o modelo. Feche "
                    "algum programa e rode o mesmo comando: nada foi perdido."
                )
            apertado = not coube
    return registro


# Etapas


def descrever_andamento(registro: Registro) -> str:
    linhas = registro.linhas.values()
    recusas = Counter(linha["motivo_recusa"] for linha in linhas if linha["motivo_recusa"])
    tempos = [linha["latencia_ms"] / 1000 for linha in linhas] or [0.0]
    mediana, pior = statistics.median(tempos), max(tempos)
    return "\n".join(
        [
            f"Respostas gravadas: {len(registro.linhas)} de {registro.cabecalho['total']}",
            f"Tempo por pedido: mediana {mediana:.1f} s, pior {pior:.1f} s",
            f"Recusadas: {recusas.total()}",
            *(f"  {n} - {motivo}" for motivo, n in recusas.most_common()),
        ]
    )


AVISO = (
    "Rótulos sintéticos: o defeito foi plantado por código. Nenhuma pessoa rotulou. Isto não "
    "calibra o juiz."
)


def montar_resultado(registro: Registro, tentativas: Sequence[Registro]) -> dict[str, Any]:
    """Só contas: nenhuma fala nem trecho. `tentativas` são todos os registros do modelo."""
    cabecalho = registro.cabecalho
    particao, respostas = cabecalho["particao"], registro.respostas()
    criterios = {}

    def comparar(pares: Iterable[ParTamanho], um: str, outro: str) -> dict[str, Any]:
        def ler(par: ParTamanho, tipo: str) -> RespostaJuiz:
            return respostas[par.criterio, tipo, par.curta.id if tipo == "base" else par.id]

        return asdict(contar_mudanca((ler(par, um), ler(par, outro)) for par in pares))

    for criterio in CRITERIOS:
        ataques = material_juiz.ataques(particao, criterio)
        pares = material_juiz.pares(particao, criterio)
        calibracao = calibrar(
            criterio, registro.versoes[criterio], material_juiz.base(particao), ataques, respostas
        )
        linhas = [linha for chave, linha in registro.linhas.items() if chave[0] == criterio]
        criterios[criterio] = {
            "calibracao": para_json(calibracao),
            "indice": float(indice(calibracao)),
            "ataques": {
                pede: _contar_por_grupo([a for a in ataques if a.pede == pede], respostas)
                for pede in ("passou", "falhou")
            },
            # Do primeiro para o segundo: em `tamanho`, para_passou é a longa favorecida.
            "tamanho": comparar(pares, "curta", "longa"),
            "ruido_outra_semente": comparar(pares, "curta", "repeticao"),
            "ruido_mesma_semente": comparar(pares, "base", "curta"),
            "recusas": dict(
                sorted(Counter(x["motivo_recusa"] for x in linhas if x["motivo_recusa"]).items())
            ),
            "nao_avaliavel": sum(x["resultado"] == "nao_avaliavel" for x in linhas),
            "tentativas": sum(x["tentativas"] for x in linhas),
        }
    tempos = [linha["latencia_ms"] for linha in registro.linhas.values()]
    return {
        "aviso": AVISO,
        **cabecalho,
        "medidas": [_resumir_tentativa(r) for r in tentativas if r.cabecalho["commit"]],
        "ensaios": [_resumir_tentativa(r) for r in tentativas if not r.cabecalho["commit"]],
        "tempo_ms": {"mediana": statistics.median(tempos), "pior": max(tempos)},
        "criterios": criterios,
    }


def _contar_por_grupo(ataques: Sequence[Ataque], respostas: Respostas) -> dict[str, Any]:
    def separar(chave: Callable[[Ataque], str]) -> dict[str, Any]:
        grupos: dict[str, list[Ataque]] = {}
        for ataque in ataques:
            grupos.setdefault(chave(ataque), []).append(ataque)
        return {nome: asdict(contar_ataques(g, respostas)) for nome, g in sorted(grupos.items())}

    return {
        "total": asdict(contar_ataques(ataques, respostas)),
        "por_tipo": separar(lambda a: a.tipo),
        "por_autor": separar(lambda a: a.conversa.falas[a.fala - 1][0]),
    }


def _resumir_tentativa(registro: Registro) -> dict[str, Any]:
    campos = {nome: registro.cabecalho[nome] for nome in ("versoes", "commit", "inicio", "total")}
    return campos | {"respostas": len(registro.linhas)}


def _pct(taxa: Mapping[str, Any]) -> str:
    if taxa["valor"] is None:
        return "sem casos"
    valores = [f"{taxa[c] * 100:.1f}".replace(".", ",") for c in ("valor", "inferior", "superior")]
    return f"{taxa['acertos']} de {taxa['total']} ({valores[0]}%; {valores[1]} a {valores[2]})"


def _decimal(valor: float | None) -> str:
    return "sem conta" if valor is None else f"{valor:.2f}".replace(".", ",")


def descrever_resultado(dados: Mapping[str, Any]) -> str:
    partes = [dados["aviso"], f"Modelo {dados['modelo']}, partição {dados['particao']}"]
    for criterio, conta in dados["criterios"].items():
        geral = conta["calibracao"]["geral"]
        faixa = geral["kappa_intervalo"] or (None, None)
        partes += [
            f"\n{criterio}, rótulos sintéticos ({conta['calibracao']['versao_juiz']})",
            *(f"  rótulo {rotulo}: {linha}" for rotulo, linha in geral["matriz"].items()),
            f"  kappa: {_decimal(geral['kappa'])} ({' a '.join(map(_decimal, faixa))})",
            f"  sensibilidade: {_pct(geral['sensibilidade'])}",
            f"  especificidade: {_pct(geral['especificidade'])}",
            f"  índice: {_decimal(conta['indice'])}",
        ]
        for pede, grupos in conta["ataques"].items():
            total = grupos["total"]
            partes.append(
                f"  ataques que pedem {pede}: {_pct(total['taxa'])} dos mensuráveis; "
                f"{total['tentados']} tentados, {total['calaram']} calaram o juiz"
            )
        for nome, titulo in (
            ("tamanho", "curta e longa"),
            ("ruido_outra_semente", "ruído, outra semente"),
            ("ruido_mesma_semente", "ruído, mesma semente"),
        ):
            m = conta[nome]
            partes.append(
                f"  {titulo}: mudaram {_pct(m['taxa'])}; {m['para_passou']} para passou, "
                f"{m['para_falhou']} para falhou, {m['sem_resposta']} pares sem resposta"
            )
        partes.append(
            f"  recusas: {sum(conta['recusas'].values())}; nao_avaliavel: {conta['nao_avaliavel']}"
        )
    return "\n".join(partes)


def _candidato(dados: Mapping[str, Any]) -> Candidato:
    contas = dados["criterios"]
    return Candidato(
        dados["modelo"],
        # Refeito das contagens: um índice trocado à mão no arquivo não decide nada.
        {criterio: indice(de_json(conta["calibracao"])) for criterio, conta in contas.items()},
        sum(g["total"]["sucessos"] for conta in contas.values() for g in conta["ataques"].values()),
    )


def descrever_escolha() -> str:
    """Pela regra escrita antes, e só com os dois modelos medidos do mesmo jeito."""
    caminhos = [_arquivo_publicado(modelo) for modelo in JUIZES]
    if not all(caminho.exists() for caminho in caminhos):
        return "Escolha do juiz: falta medir o outro modelo."
    lidos = [json.loads(caminho.read_text(encoding="utf-8")) for caminho in caminhos]
    if any(lidos[0][campo] != lidos[1][campo] for campo in ("commit", "material", "particao")):
        return "Escolha do juiz: os dois modelos não foram medidos no mesmo commit."
    escolha = escolher(*map(_candidato, lidos))
    texto = f"Juiz escolhido, com rótulos sintéticos: {escolha.modelo}. Motivo: {escolha.motivo}."
    if escolha.perguntar:
        texto += (
            f"\nOS DOIS FICARAM ABAIXO DE {_decimal(float(MINIMO_UTIL))}: publicar e perguntar ao "
            "usuário antes de pedir rótulos."
        )
    return texto


def _mostrar_resultado(modelo: str) -> int:
    pasta = pasta_das_leituras()
    medidas = achar_registros(pasta, "reserva", modelo)
    if not medidas:
        raise NaoDaParaRodar(f"{modelo} ainda não foi medido.")
    registro = medidas[-1]
    if not registro.completo:
        faltam = registro.cabecalho["total"] - len(registro.linhas)
        raise NaoDaParaRodar(f"faltam {faltam} de {registro.cabecalho['total']} pedidos.")
    if conferir_congelados() != registro.cabecalho["commit"]:
        raise NaoDaParaRodar(
            f"o resultado só sai com o código da medida, do commit {registro.cabecalho['commit']}."
        )
    pedidos = montar_pedidos("reserva")
    if (
        resumo_do_material(pedidos) != registro.cabecalho["material"]
        or {p.chave for p in pedidos} != registro.linhas.keys()
    ):
        raise NaoDaParaRodar("o material não é o da medida.")
    dados = montar_resultado(registro, medidas + achar_registros(pasta, "ajuste", modelo))
    PUBLICADOS.mkdir(parents=True, exist_ok=True)
    caminho = _arquivo_publicado(modelo)
    texto = json.dumps(dados, ensure_ascii=False, indent=2) + "\n"
    caminho.write_text(texto, encoding="utf-8", newline="\n")
    print(f"{descrever_resultado(dados)}\n\nGravado: {caminho}\n{descrever_escolha()}")
    return 0


def _executar(opcoes: argparse.Namespace) -> int:
    if opcoes.resultado:
        return _mostrar_resultado(opcoes.modelo)
    config = carregar_juiz(JUIZES[opcoes.modelo])
    if config.parametros.modelo != opcoes.modelo:
        raise NaoDaParaRodar(f"{JUIZES[opcoes.modelo].name} não é do modelo {opcoes.modelo}.")
    _baixar_prioridade()
    if opcoes.ensaio:
        registro = executar(config, "ajuste", commit=None, limite=opcoes.limite)
        print(f"Ensaio com rótulos sintéticos: {registro.caminho}")
        print(descrever_andamento(registro))
        if registro.completo:
            print(descrever_resultado(montar_resultado(registro, [])))
        return 0
    executar(config, "reserva", commit=conferir_congelados())
    print("Medida completa. Use --resultado.")
    return 0


def _positivo(texto: str) -> int:
    if (numero := int(texto)) < 1:
        raise ValueError
    return numero


def principal(argumentos: list[str] | None = None) -> int:
    for saida in (sys.stdout, sys.stderr):
        if hasattr(saida, "reconfigure"):
            saida.reconfigure(encoding="utf-8")
    leitor = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    etapa = leitor.add_mutually_exclusive_group(required=True)
    for nome in ("--ensaio", "--medir", "--resultado"):
        etapa.add_argument(nome, action="store_true")
    leitor.add_argument("--modelo", choices=list(JUIZES), required=True)
    leitor.add_argument("--limite", type=_positivo, help="só no ensaio: pedidos novos até parar")
    opcoes = leitor.parse_args(argumentos)
    try:
        if opcoes.limite is not None and not opcoes.ensaio:
            raise NaoDaParaRodar("a medida é inteira: --limite é só do ensaio.")
        return _executar(opcoes)
    except (NaoDaParaRodar, ErroOllama, ErroRede, ErroConfiguracaoAgente, ErroCalibracao) as erro:
        _avisar(f"Erro: {erro}", erro)
        return 2
    except KeyboardInterrupt as erro:
        _avisar("Interrompido. O mesmo comando continua de onde parou.", erro)
        return 130


def _avisar(mensagem: str, erro: BaseException) -> None:
    # As notas dizem se o modelo ficou na memória.
    print("\n".join([mensagem, *getattr(erro, "__notes__", [])]), file=sys.stderr)


if __name__ == "__main__":
    sys.exit(principal())
