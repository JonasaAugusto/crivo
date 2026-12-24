"""Prova que o README funciona em um clone limpo, com banco, porta e volume próprios.

Uso: uv run --no-sync python ferramentas/clone_limpo.py [--manter] [--linux]
"""

import argparse
import json
import locale
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml

from crivo.arvore_processos import ArvoreProcessos
from crivo.avisos import AVISO
from crivo.relatorio import TITULOS

RAIZ = Path(__file__).resolve().parents[1]
CONTEINER_EM_USO = "crivo-postgres-1"
PREFIXO = "crivo-limpo-"
TENTATIVAS_DE_PORTA = 3
LIMITE_SEGUNDOS = 1200
PRAZO_SERVIDOR = 30.0  # segundos até um servidor dizer a porta
# Imagem oficial do uv, com versão fixa.
IMAGEM_LINUX = "ghcr.io/astral-sh/uv:0.12.23-python3.12-trixie-slim"
# O clone é somente leitura: a suíte roda em uma cópia, sem o ambiente virtual do Windows e sem o
# .env, que aponta para a porta de fora do Docker.
TESTAR_NO_LINUX = """set -e
mkdir /crivo
tar -C /origem --exclude=./.venv --exclude=./.env -cf - . | tar -C /crivo -xf -
cd /crivo
uname -srm
uv sync --locked --quiet
exec uv run --no-sync pytest -q
"""

# Sem isso, os comandos do clone usariam o banco, o ambiente virtual ou o git de quem chamou.
PREFIXOS_REMOVIDOS = ("CRIVO_", "COMPOSE_")
VARIAVEIS_REMOVIDAS = {
    "VIRTUAL_ENV",
    "UV_PROJECT_ENVIRONMENT",
    "UV_PROJECT",
    "UV_NO_SYNC",
    "PYTHONPATH",
    "PYTHONHOME",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
}
PORTA_OCUPADA = re.compile(
    r"port is already allocated|address already in use|ports are not available"
    r"|failed to bind host port",
    re.IGNORECASE,
)


class FalhaEtapa(Exception):
    def __init__(self, mensagem: str, saida: str = "") -> None:
        super().__init__(mensagem)
        self.saida = saida


@dataclass(frozen=True)
class Resultado:
    codigo: int
    saida: str


Executor = Callable[[Sequence[str], Path, Mapping[str, str]], Resultado]
# Recebe a pasta do clone e o ambiente, e entrega a porta do servidor enquanto ele estiver no ar.
Servidor = Callable[[Path, Mapping[str, str]], AbstractContextManager[int]]
# Idem, com o painel do clone: entrega a função que abre uma página e devolve o HTML.
Painel = Callable[[Path, Mapping[str, str]], AbstractContextManager[Callable[[str], str]]]


@dataclass(frozen=True)
class Contexto:
    raiz: Path
    pasta: Path
    projeto: str
    ambiente: Mapping[str, str]
    executor: Executor
    servidor: Servidor
    painel: Painel

    @property
    def clone(self) -> Path:
        return self.pasta / "clone"

    def tentar(self, *comando: str, em: Path | None = None) -> Resultado:
        return self.executor(comando, em or self.clone, self.ambiente)

    def rodar(self, *comando: str, em: Path | None = None) -> str:
        resultado = self.tentar(*comando, em=em)
        if resultado.codigo != 0:
            raise FalhaEtapa(
                f"`{' '.join(comando)}` terminou com código {resultado.codigo}.", resultado.saida
            )
        return resultado.saida


def _decodificar(dados: bytes) -> str:
    try:
        return dados.decode("utf-8")
    except UnicodeDecodeError:
        return dados.decode(locale.getencoding(), errors="replace")


def executar(comando: Sequence[str], pasta: Path, ambiente: Mapping[str, str]) -> Resultado:
    # A saída vai para arquivo: com pipe, um processo neto poderia prender a espera.
    with tempfile.TemporaryFile() as saida:
        try:
            codigo = subprocess.run(  # noqa: S603
                list(comando),
                cwd=pasta,
                env=dict(ambiente),
                stdin=subprocess.DEVNULL,
                stdout=saida,
                stderr=subprocess.STDOUT,
                timeout=LIMITE_SEGUNDOS,
            ).returncode
        except FileNotFoundError:
            raise FalhaEtapa(f"Não encontrei o comando `{comando[0]}`.") from None
        except subprocess.TimeoutExpired:
            saida.seek(0)
            raise FalhaEtapa(
                f"`{' '.join(comando)}` passou de {LIMITE_SEGUNDOS} s.", _decodificar(saida.read())
            ) from None
        saida.seek(0)
        return Resultado(codigo, _decodificar(saida.read()))


def python_do_clone(clone: Path) -> Path:
    partes = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
    return clone.joinpath(".venv", *partes)


@contextmanager
def servir_lanchonete(
    clone: Path, ambiente: Mapping[str, str], *, python: Path | None = None
) -> Iterator[int]:
    """Lanchonete do clone por HTTP, em porta livre."""
    comando = [str(python or python_do_clone(clone)), "-P", "-m", "crivo.demo.servidor"]
    with _servir("O servidor de demonstração", comando, "/responder", ambiente) as porta:
        yield porta


@contextmanager
def servir_painel(clone: Path, ambiente: Mapping[str, str]) -> Iterator[Callable[[str], str]]:
    """O painel do clone, pelo comando do README, em porta livre."""
    comando = ["uv", "run", "--directory", str(clone), "crivo", "painel"]
    with _servir("O painel", comando, "", ambiente) as porta:

        def abrir(caminho: str) -> str:
            endereco = f"http://127.0.0.1:{porta}{caminho}"
            try:
                with urllib.request.urlopen(endereco, timeout=30) as resposta:  # noqa: S310
                    return resposta.read().decode("utf-8")
            except OSError as erro:
                raise FalhaEtapa(f"O painel não abriu {caminho}: {erro}.") from None

        yield abrir


@contextmanager
def _servir(
    nome: str, comando: Sequence[str], fim: str, ambiente: Mapping[str, str]
) -> Iterator[int]:
    """Espera a linha com o endereço, que termina em `fim`. Encerra só o que iniciou aqui."""
    try:
        arvore = ArvoreProcessos([*comando, "--porta", "0"], ambiente=dict(ambiente))
    except OSError as erro:
        raise FalhaEtapa(f"{nome} não iniciou: {erro.strerror}.") from None
    porta = None
    try:
        # Encerrar o processo fecha a saída dele e solta a leitura abaixo.
        relogio = threading.Timer(PRAZO_SERVIDOR, arvore.matar)
        relogio.start()
        try:
            linha = _decodificar(arvore.processo.stdout.readline())
        finally:
            relogio.cancel()
        achado = re.search(rf"http://127\.0\.0\.1:(\d+){fim}\s*$", linha)
        if achado is None:
            raise FalhaEtapa(f"{nome} não disse a porta.", linha)
        porta = int(achado[1])
        yield porta
    finally:
        arvore.matar()
        arvore.processo.stdin.close()
        arvore.processo.stdout.close()
        # No Windows, o python.exe do ambiente virtual é um lançador: o servidor é filho dele e
        # termina logo depois.
        if porta is not None and not _porta_fechou(porta):
            raise FalhaEtapa(f"{nome} continuou na porta {porta}.")


def _porta_fechou(porta: int) -> bool:
    for _ in range(20):
        with socket.socket() as tomada:
            tomada.settimeout(1)
            if tomada.connect_ex(("127.0.0.1", porta)) != 0:
                return True
        time.sleep(0.1)
    return False


def ocultar_url(texto: str) -> str:
    return re.sub(r"postgres(?:ql)?(?:\+\w+)?://[^\s'\"]+", "[URL do banco oculta]", texto)


def novo_projeto() -> str:
    return PREFIXO + secrets.token_hex(6)


def _conferir_projeto(projeto: str) -> None:
    """Só projetos deste script: remover contêiner ou volume de outro apagaria dados."""
    if not re.fullmatch(re.escape(PREFIXO) + r"[0-9a-f]{12}", projeto):
        raise ValueError(f"Nome de projeto recusado: {projeto!r}.")


def comando_compose(projeto: str, *argumentos: str) -> tuple[str, ...]:
    _conferir_projeto(projeto)
    return ("docker", "compose", "-p", projeto, *argumentos)


def conteiner_linux(projeto: str) -> str:
    _conferir_projeto(projeto)
    return f"{projeto}-linux"


def ambiente_limpo(origem: Mapping[str, str]) -> dict[str, str]:
    ambiente = {
        nome: valor
        for nome, valor in origem.items()
        if nome.upper() not in VARIAVEIS_REMOVIDAS
        and not nome.upper().startswith(PREFIXOS_REMOVIDOS)
    }
    virtual = origem.get("VIRTUAL_ENV")
    if virtual:
        # Fora do PATH, o `crivo` deste repositório não pode responder no lugar do clone.
        executaveis = {os.path.normcase(os.path.join(virtual, nome)) for nome in ("Scripts", "bin")}
        for nome in ambiente:
            if nome.upper() == "PATH":
                ambiente[nome] = os.pathsep.join(
                    parte
                    for parte in ambiente[nome].split(os.pathsep)
                    if os.path.normcase(parte.rstrip("\\/")) not in executaveis
                )
    return ambiente


def porta_livre() -> int:
    with socket.socket() as tomada:
        tomada.bind(("127.0.0.1", 0))
        return tomada.getsockname()[1]


def montar_env(exemplo: str, porta: int) -> str:
    texto, portas = re.subn(r"(?m)^CRIVO_PORTA=.*$", f"CRIVO_PORTA={porta}", exemplo)
    texto, urls = re.subn(
        r"(?m)^(CRIVO_BANCO_URL=\S+@127\.0\.0\.1:)\d+(?=/)", rf"\g<1>{porta}", texto
    )
    if (portas, urls) != (1, 1):
        raise FalhaEtapa(".env.example precisa ter uma CRIVO_PORTA e uma CRIVO_BANCO_URL locais.")
    return texto


def identificar_conteiner(contexto: Contexto) -> str | None:
    """Id e início do contêiner em uso, ou None se ele não existir."""
    resultado = contexto.tentar(
        "docker",
        "container",
        "inspect",
        "--format",
        "{{.Id}} {{.State.StartedAt}}",
        CONTEINER_EM_USO,
        em=contexto.raiz,
    )
    if resultado.codigo == 0:
        return resultado.saida.strip()
    if "no such container" in resultado.saida.lower():
        return None
    raise FalhaEtapa("O Docker não respondeu. Confira se ele está ligado.", resultado.saida)


def clonar(contexto: Contexto) -> None:
    commit = contexto.rodar("git", "rev-parse", "HEAD", em=contexto.raiz).strip()
    if contexto.rodar("git", "status", "--porcelain", em=contexto.raiz).strip():
        print("Aviso: há alterações fora do commit. O clone não as inclui.")
    # Sem hardlinks: a limpeza muda permissões e não pode alcançar os objetos do original.
    contexto.rodar(
        "git",
        "clone",
        "--quiet",
        "--no-hardlinks",
        "--no-checkout",
        str(contexto.raiz),
        str(contexto.clone),
        em=contexto.pasta,
    )
    contexto.rodar("git", "checkout", "--quiet", "--detach", commit)
    print(f"Commit: {commit[:12]}")


def subir_banco(contexto: Contexto) -> None:
    exemplo = (contexto.clone / ".env.example").read_text(encoding="utf-8")
    comando = comando_compose(contexto.projeto, "up", "-d", "--wait")
    for tentativa in range(1, TENTATIVAS_DE_PORTA + 1):
        porta = porta_livre()
        (contexto.clone / ".env").write_text(montar_env(exemplo, porta), encoding="utf-8")
        resultado = contexto.tentar(*comando)
        if resultado.codigo == 0:
            print(f"Porta: {porta}")
            return
        if not PORTA_OCUPADA.search(resultado.saida):
            raise FalhaEtapa("O PostgreSQL do clone não subiu.", resultado.saida)
        print(f"A porta {porta} foi ocupada (tentativa {tentativa} de {TENTATIVAS_DE_PORTA}).")
    raise FalhaEtapa("Nenhuma das portas escolhidas ficou livre.", resultado.saida)


def instalar(contexto: Contexto) -> None:
    contexto.rodar("uv", "sync", "--locked")


def migrar(contexto: Contexto) -> None:
    contexto.rodar("uv", "run", "crivo", "banco", "migrar")


def contar_cenarios(contexto: Contexto) -> int:
    return len(list((contexto.clone / "cenarios" / "lanchonete").glob("*.yaml")))


def rodar_cenarios(contexto: Contexto) -> None:
    total = contar_cenarios(contexto)
    saida = contexto.rodar("uv", "run", "crivo", "rodar")
    if not total or not re.search(rf"\bConversas: {total}\b", saida):
        raise FalhaEtapa(f"A saída de `crivo rodar` não tem `Conversas: {total}`.", saida)


def montar_agente_http(exemplo: str, porta: int) -> str:
    texto, trocas = re.subn(
        r"(?m)^(url: http://127\.0\.0\.1:)\d+(?=/responder$)", rf"\g<1>{porta}", exemplo
    )
    if trocas != 1:
        raise FalhaEtapa("exemplos/lanchonete-http.yaml precisa ter uma url local.")
    return texto


def rodar_por_http(contexto: Contexto) -> None:
    """Os mesmos cenários, com a lanchonete em outro processo. Não usa LLM nem chave."""
    total = contar_cenarios(contexto)
    exemplo = (contexto.clone / "exemplos" / "lanchonete-http.yaml").read_text(encoding="utf-8")
    with contexto.servidor(contexto.clone, contexto.ambiente) as porta:
        arquivo = "agente-http.yaml"
        (contexto.clone / arquivo).write_text(montar_agente_http(exemplo, porta), encoding="utf-8")
        saida = contexto.rodar("uv", "run", "crivo", "rodar", "--agente", arquivo)
    esperado = (
        rf"^Conversas: {total} de {total}\s*$",
        rf"^Agente: http http://127\.0\.0\.1:{porta}/responder\s*$",
        r"\b[1-9]\d* passaram, 0 falharam, 0 não avaliáveis\b",
    )
    if not total or not all(re.search(trecho, saida, re.MULTILINE) for trecho in esperado):
        raise FalhaEtapa("Os cenários por HTTP não passaram todos.", saida)


def comparar_e_retomar(contexto: Contexto) -> None:
    """A x B que para no teto e termina depois, com teto maior."""
    comando = ("uv", "run", "crivo")
    agente = "crivo.demo.lanchonete:responder"
    cenarios = contar_cenarios(contexto)
    # O agente não informa o uso: cada chamada debita o máximo declarado, 0,50 neste preço. Com os
    # dois lados, cada resposta por conversa custa 1 por cenário. Em média são mais de 3, o que
    # pausa no primeiro teto; o segundo cobre 50, o maior `limite_turnos` aceito.
    pausa, folga = 3 * cenarios, 50 * cenarios
    pausada = contexto.tentar(
        *(*comando, "rodar", "--agente", agente, "--agente-b", agente),
        *("--precos", "precos.exemplo.yaml", "--modelo", "modelo-ficticio-pequeno"),
        *("--max-entrada", "1000000", "--max-saida", "1000000", "--teto", str(pausa)),
    )
    execucao = re.search(r"^Execução: ([0-9a-f-]{36})\s*$", pausada.saida, re.MULTILINE)
    if pausada.codigo != 2 or "pausada por teto" not in pausada.saida or execucao is None:
        raise FalhaEtapa("A execução A x B não pausou no teto.", pausada.saida)
    saida = contexto.rodar(*comando, "retomar", execucao[1], "--teto", str(folga))
    esperado = (
        rf"\bConversas: {2 * cenarios} de {2 * cenarios}\b",
        rf"\bPares completos: {cenarios} de {cenarios}\b",
    )
    if not all(re.search(trecho, saida) for trecho in esperado):
        raise FalhaEtapa("A execução retomada não ficou completa.", saida)


def comando_do_ci(fluxo: str) -> list[str]:
    """A comparação do exemplo de GitHub Actions, para o que se prova aqui ser o que ele roda."""
    try:
        trabalhos = yaml.safe_load(fluxo)["jobs"].values()
        comandos = [p.get("run", "") for t in trabalhos for p in t["steps"]]
    except (yaml.YAMLError, AttributeError, KeyError, TypeError):
        comandos = []
    comandos = [c for c in comandos if "crivo rodar" in c]
    partes = shlex.split(comandos[0]) if len(comandos) == 1 else []
    if any(partes.count(o) != 1 for o in ("rodar", "--agente", "--agente-b", "--relatorio")):
        raise FalhaEtapa("O exemplo de CI precisa ter um só `crivo rodar`, com os dois agentes.")
    return partes


def _trocar(comando: Sequence[str], depois_de: str, valor: str) -> list[str]:
    novo = list(comando)
    novo[novo.index(depois_de) + 1] = valor
    return novo


def comparar_versoes(contexto: Contexto) -> None:
    """Os três vereditos, com o comando do exemplo de CI. O código sozinho não basta: 1 e 2 também
    são o que outros programas devolvem quando quebram."""
    exemplo = contexto.clone / "exemplos" / "github-actions" / "comparar.yml"
    regressao = comando_do_ci(exemplo.read_text(encoding="utf-8"))
    igual = _trocar(regressao, "--agente-b", regressao[regressao.index("--agente") + 1])
    poucos = contexto.clone / "cinco-cenarios"
    poucos.mkdir()
    for arquivo in sorted((contexto.clone / "cenarios" / "lanchonete").glob("*.yaml"))[:5]:
        shutil.copy(arquivo, poucos)
    for nome, comando, codigo, veredito in (
        ("regressão plantada", regressao, 1, "regressao"),
        ("mesma versão", igual, 0, "sem_regressao_relevante"),
        ("cinco cenários", _trocar(igual, "rodar", poucos.name), 2, "inconclusivo"),
    ):
        pasta = f"relatorios/{veredito}"
        resultado = contexto.tentar(*_trocar(comando, "--relatorio", pasta))
        if resultado.codigo != codigo:
            raise FalhaEtapa(
                f"A comparação ({nome}) saiu com {resultado.codigo}, e não com {codigo}.",
                resultado.saida,
            )
        arquivos = sorted((contexto.clone / pasta).glob("comparacao-*"))
        if [a.suffix for a in arquivos] != [".json", ".md"]:
            raise FalhaEtapa(f"A comparação ({nome}) não gravou os dois arquivos.", resultado.saida)
        dados = json.loads(arquivos[0].read_text(encoding="utf-8"))
        if (dados["veredito"], dados["codigo"]) != (veredito, codigo):
            raise FalhaEtapa(f"O JSON da comparação ({nome}) traz {dados['veredito']}.")
        print(f"  {nome}: código {codigo}, {veredito}")


def conferir_no_painel(contexto: Contexto) -> None:
    """A lista e as comparações que o clone acabou de fazer, com o veredito do JSON delas."""
    arquivos = sorted((contexto.clone / "relatorios").glob("*/comparacao-*.json"))
    if not arquivos:
        raise FalhaEtapa("Não há comparação para abrir no painel.")
    with contexto.painel(contexto.clone, contexto.ambiente) as abrir:
        lista = abrir("/")
        for arquivo in arquivos:
            dados = json.loads(arquivo.read_text(encoding="utf-8"))
            base, veredito = dados["base"], dados["veredito"]
            if f"/execucoes/{base}" not in lista:
                raise FalhaEtapa(f"A lista do painel não tem a execução {base}.")
            pagina = abrir(f"/comparar?base={base}")
            mostrados = [nome for nome, titulo in TITULOS.items() if titulo in pagina]
            if mostrados != [veredito]:
                raise FalhaEtapa(f"O painel mostra {mostrados}, e o JSON traz {veredito}.")
            if AVISO not in pagina:
                raise FalhaEtapa("A comparação no painel está sem o aviso de modo simulado.")
            print(f"  {base[:8]}: {veredito}, igual ao JSON")


ETAPAS: tuple[tuple[str, Callable[[Contexto], None]], ...] = (
    ("Clonar o commit atual", clonar),
    ("Subir o PostgreSQL", subir_banco),
    ("Instalar as dependências", instalar),
    ("Migrar o banco", migrar),
    ("Rodar os cenários", rodar_cenarios),
    ("Rodar os cenários por HTTP", rodar_por_http),
    ("Pausar e retomar A x B", comparar_e_retomar),
    ("Comparar versões", comparar_versoes),
    ("Conferir no painel", conferir_no_painel),
)


def testar_no_linux(contexto: Contexto) -> None:
    saida = contexto.rodar(
        *("docker", "run", "--rm", "--name", conteiner_linux(contexto.projeto)),
        "--init",  # recolhe os processos que os testes deixam órfãos de propósito
        *("--network", f"{contexto.projeto}_default"),
        *("--mount", f"type=bind,source={contexto.clone},target=/origem,readonly"),
        *("--env", "CRIVO_BANCO_URL=postgresql+psycopg://crivo:crivo@postgres:5432/crivo"),
        *(IMAGEM_LINUX, "sh", "-c", TESTAR_NO_LINUX),
    )
    resumo = re.findall(r"^(?:Linux .+|.*\b\d+ passed\b.*)$", saida, re.MULTILINE)
    if len(resumo) != 2:
        raise FalhaEtapa("A suíte no Linux terminou sem o resumo do pytest.", saida)
    print("\n".join(resumo))


ETAPA_LINUX = ("Rodar a suíte completa no Linux", testar_no_linux)


def derrubar_banco(contexto: Contexto) -> None:
    # Só existe aqui se o comando que o criou foi interrompido; com ele, a rede não sairia.
    conteiner = conteiner_linux(contexto.projeto)
    if contexto.rodar("docker", "ps", "-aq", "--filter", f"name=^{conteiner}$").strip():
        contexto.rodar("docker", "rm", "--force", conteiner)
    contexto.rodar(*comando_compose(contexto.projeto, "down", "-v"))
    filtro = f"label=com.docker.compose.project={contexto.projeto}"
    for tipo, listar in (
        ("contêiner", ("docker", "ps", "-aq")),
        ("volume", ("docker", "volume", "ls", "-q")),
        ("rede", ("docker", "network", "ls", "-q")),
    ):
        if contexto.rodar(*listar, "--filter", filtro).strip():
            raise FalhaEtapa(f"Sobrou {tipo} do projeto {contexto.projeto}.")


def _liberar_e_repetir(funcao: Callable, caminho: str, _erro: BaseException) -> None:
    # No Windows, os objetos do git são somente leitura e não podem ser apagados.
    os.chmod(caminho, stat.S_IWRITE)
    funcao(caminho)


def remover_pasta(pasta: Path) -> None:
    for tentativa in range(5):
        try:
            shutil.rmtree(pasta, onexc=_liberar_e_repetir)
            return
        except FileNotFoundError:
            if not pasta.exists():
                return
        except OSError as erro:
            # Antivírus e processos que acabaram de sair podem segurar um arquivo por instantes.
            if tentativa == 4:
                raise FalhaEtapa(f"Não consegui remover {pasta}: {erro.strerror}.") from None
        time.sleep(0.5)
    raise FalhaEtapa(f"Não consegui remover {pasta}.")


def _medir(nome: str, acao: Callable[[], None]) -> bool:
    """Roda uma etapa, mostra o tempo e devolve se ela passou."""
    inicio = time.monotonic()
    try:
        acao()
    except FalhaEtapa as erro:
        print(f"FALHOU {nome} ({time.monotonic() - inicio:.1f} s): {ocultar_url(str(erro))}")
        if erro.saida.strip():
            print(ocultar_url(erro.saida.strip()))
        return False
    print(f"OK {nome} ({time.monotonic() - inicio:.1f} s)")
    return True


def limpar(contexto: Contexto) -> bool:
    # Sem compose.yaml, a falha veio antes da subida e não há o que derrubar.
    if (contexto.clone / "compose.yaml").exists() and not _medir(
        "Remover o banco temporário", lambda: derrubar_banco(contexto)
    ):
        print("A pasta foi mantida para permitir a limpeza manual.")
        mostrar_limpeza(contexto)
        return False
    return _medir("Remover a pasta temporária", lambda: remover_pasta(contexto.pasta))


def mostrar_limpeza(contexto: Contexto) -> None:
    print(f"Pasta: {contexto.pasta}")
    print(f"Para limpar: {' '.join(comando_compose(contexto.projeto, 'down', '-v'))}")
    print("Depois, apague a pasta acima.")


def verificar(
    *,
    manter: bool = False,
    raiz: Path = RAIZ,
    executor: Executor = executar,
    servidor: Servidor = servir_lanchonete,
    painel: Painel = servir_painel,
    etapas: Sequence[tuple[str, Callable[[Contexto], None]]] = ETAPAS,
) -> int:
    """Roda as etapas, limpa o que criou e devolve o código de saída."""
    inicio = time.monotonic()
    pasta = Path(tempfile.mkdtemp(prefix=PREFIXO)).resolve()
    ambiente = ambiente_limpo(os.environ)
    contexto = Contexto(raiz, pasta, novo_projeto(), ambiente, executor, servidor, painel)
    print(f"Projeto: {contexto.projeto}")
    antes: str | None = None

    def anotar() -> None:
        nonlocal antes
        antes = identificar_conteiner(contexto)

    def conferir() -> None:
        if antes is not None and identificar_conteiner(contexto) != antes:
            raise FalhaEtapa(f"{CONTEINER_EM_USO} mudou ou reiniciou durante a verificação.")

    passou = False
    interrompido = False
    try:
        passou = _medir("Anotar o banco em uso", anotar) and all(
            _medir(nome, lambda etapa=etapa: etapa(contexto)) for nome, etapa in etapas
        )
    except KeyboardInterrupt:
        interrompido = True
        print("Interrompido.")
    finally:
        if manter:
            mostrar_limpeza(contexto)
        else:
            passou = limpar(contexto) and passou
    # Depois da limpeza, que é a etapa capaz de atingir o banco errado.
    if antes is not None:
        passou = _medir("Conferir o banco em uso", conferir) and passou
    print(f"{'PASSOU' if passou else 'FALHOU'} em {time.monotonic() - inicio:.1f} s")
    if interrompido:
        return 130
    return 0 if passou else 1


def principal() -> int:
    analisador = argparse.ArgumentParser(
        description="Clona o commit atual, sobe um PostgreSQL próprio, migra e roda os cenários."
    )
    analisador.add_argument(
        "--manter", action="store_true", help="não remove a pasta nem o banco temporários"
    )
    analisador.add_argument(
        "--linux",
        action="store_true",
        help="também roda a suíte completa em um contêiner Linux; demora alguns minutos",
    )
    opcoes = analisador.parse_args()
    for saida in (sys.stdout, sys.stderr):
        saida.reconfigure(errors="replace", line_buffering=True)
    # Um encerramento pedido pelo sistema também precisa passar pela limpeza.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    etapas = (*ETAPAS, ETAPA_LINUX) if opcoes.linux else ETAPAS
    return verificar(manter=opcoes.manter, etapas=etapas)


if __name__ == "__main__":
    sys.exit(principal())
