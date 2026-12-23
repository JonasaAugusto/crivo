"""Único caminho de saída HTTP do Crivo: só destinos permitidos, com prazo total e corte.

O tempo limite das bibliotecas HTTP vale por bloco recebido, e um servidor que envia um byte por
vez prenderia a thread. Aqui, cada espera dura no máximo uma fatia, e entre elas são conferidos o
prazo do pedido inteiro e o corte.
"""

import errno
import functools
import ipaddress
import json
import logging
import queue
import re
import selectors
import socket
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import urlsplit

import httpcore
from pydantic import SecretStr

from crivo.config import ErroConfiguracao, chave_valida

FATIA = 0.2  # segundos
MARCA_CHAVE = "[CHAVE]"
EnderecoIP = ipaddress.IPv4Address | ipaddress.IPv6Address

PORTAS = {"http": 80, "https": 443}
LOCAIS = {"localhost", "127.0.0.1", "::1"}
_NOME = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
_NUMERO = re.compile(r"[0-9]+|0x[0-9a-f]*")
_AJUDA = "Só a própria máquina e os servidores em CRIVO_HOSTS_PERMITIDOS podem ser acessados."

# Em DEBUG, o httpcore registra os cabeçalhos recebidos, e o servidor pode repetir a chave neles.
for _nome in ("httpcore.connection", "httpcore.http11"):
    logging.getLogger(_nome).addFilter(lambda _: False)


class ErroRede(Exception):
    """Mensagem pronta para o usuário, sem corpo, chave nem destino de redirecionamento."""

    def __init__(self, mensagem: str, *, passageiro: bool = False) -> None:
        super().__init__(mensagem)
        self.passageiro = passageiro


class DestinoRecusado(ErroRede):
    """O pedido não pode sair; tentar de novo não muda nada."""


class Cortado(ErroRede):
    """O pedido foi interrompido por quem o fez."""


@dataclass(frozen=True)
class Limites:
    prazo: float  # segundos, do DNS ao último byte
    resposta: int = 1024 * 1024  # bytes do corpo


@dataclass(frozen=True)
class Destino:
    esquema: str
    host: str
    porta: int
    caminho: str

    @property
    def servidor(self) -> str:
        """Host e porta como vão na URL e no cabeçalho Host."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.porta == PORTAS[self.esquema] else f"{host}:{self.porta}"

    def __str__(self) -> str:
        return f"{self.esquema}://{self.servidor}{self.caminho}"


@dataclass(frozen=True)
class Politica:
    """Destinos aceitos: a própria máquina, em qualquer porta, e os extras, com porta exata."""

    extras: frozenset[tuple[str, int]] = frozenset()

    @classmethod
    def de_texto(cls, permitidos: str) -> Self:
        """Lê a lista de CRIVO_HOSTS_PERMITIDOS: "host:porta", separados por vírgula."""
        extras = set()
        for posicao, item in enumerate(permitidos.split(","), start=1):
            if not permitidos.strip():
                break
            nome, separador, porta = item.strip().rpartition(":")
            host = _normalizar_host(nome)
            valida = re.fullmatch(r"[0-9]{1,5}", porta) and 0 < int(porta) < 65536
            if not separador or host is None or not valida:
                # Sem repetir o item: pode ser uma URL com senha.
                raise ErroConfiguracao(
                    f"o item {posicao} de CRIVO_HOSTS_PERMITIDOS não está no formato host:porta, "
                    "como api.exemplo.com:443. Curingas e URLs completas não são aceitos."
                )
            extras.add((host, int(porta)))
        return cls(frozenset(extras))

    def conferir(self, url: str, *, com_chave: bool = False) -> Destino:
        """Valida a URL sem usar rede nem DNS."""
        # Os primeiros erros não repetem a URL: ela pode ter um segredo.
        if not re.fullmatch(r"[!-~]+", url) or "\\" in url:
            raise DestinoRecusado("a URL tem espaço ou caractere inválido.")
        if "?" in url or "#" in url:
            raise DestinoRecusado("a URL não pode ter consulta (?) nem fragmento (#).")
        try:
            partes = urlsplit(url)
            porta = partes.port
        except ValueError:
            partes, porta = None, None
        if partes is None or not partes.netloc or porta == 0:
            raise DestinoRecusado("a URL não está no formato http://servidor:porta/caminho.")
        if "@" in partes.netloc:
            raise DestinoRecusado(
                "a URL não pode ter usuário nem senha. Use uma variável CRIVO_CHAVE_*."
            )
        if partes.scheme not in PORTAS:
            raise DestinoRecusado(f"a URL precisa começar com http:// ou https://. {_AJUDA}")
        nome = partes.netloc.removesuffix(":")
        if porta is not None:
            nome = nome.rpartition(":")[0]
        host = _normalizar_host(nome)
        if host is None:
            raise DestinoRecusado(f"o servidor da URL não é um nome nem um IP comum. {_AJUDA}")
        destino = Destino(partes.scheme, host, porta or PORTAS[partes.scheme], partes.path)
        if host not in LOCAIS:
            if (host, destino.porta) not in self.extras:
                raise DestinoRecusado(f"{host}:{destino.porta} não está na lista. {_AJUDA}")
            if com_chave and destino.esquema != "https":
                raise DestinoRecusado(
                    f"a chave só pode ir para {destino.servidor} por https://. "
                    "Sem criptografia, ela só é enviada à própria máquina."
                )
        return destino


def _normalizar_host(nome: str) -> str | None:
    """Host em forma única, ou None se não for um nome ou IP escrito do jeito comum."""
    nome = nome.lower()
    entre_colchetes = nome.startswith("[") and nome.endswith("]")
    try:
        ip = ipaddress.ip_address(nome[1:-1] if entre_colchetes else nome)
    except ValueError:
        # 2130706433, 0x7f000001 e 127.1 também são IPs para o sistema, mas disfarçados.
        disfarcado = _NUMERO.fullmatch(nome.rpartition(".")[2])
        return nome if _NOME.fullmatch(nome) and not disfarcado else None
    if entre_colchetes != (ip.version == 6) or "%" in nome or ip_proibido(ip):
        return None
    return str(ip)


def ip_proibido(ip: EnderecoIP) -> bool:
    """Endereços que nunca são um servidor legítimo, como o de metadados da nuvem."""
    ip = getattr(ip, "ipv4_mapped", None) or ip
    reservado = ip.version == 4 and ip.is_reserved
    return ip.is_link_local or ip.is_multicast or ip.is_unspecified or reservado


def enviar_json(
    destino: Destino,
    corpo: dict[str, Any],
    *,
    politica: Politica,
    limites: Limites,
    chave: SecretStr | None = None,
    corte: threading.Event | None = None,
) -> Any:
    """Envia um POST e devolve o JSON da resposta. Não tenta de novo."""
    controle = _Controle(limites.prazo, corte)
    conteudo = json.dumps(corpo, allow_nan=False).encode()
    destino = politica.conferir(str(destino), com_chave=chave is not None)
    if chave is not None and not chave_valida(chave.get_secret_value()):
        raise DestinoRecusado("a chave tem caractere que não cabe no cabeçalho HTTP.")
    try:
        # Sem guardar a resposta em variável: o rastro do erro a alcançaria.
        return _ler_json(
            _trocar(destino, conteudo, chave, limites.resposta, controle), destino, chave
        )
    except ErroRede as erro:
        falha = erro
    except httpcore.ReadError:
        falha = ErroRede(f"a conexão com {destino.servidor} caiu.", passageiro=True)
    except httpcore.RemoteProtocolError:
        falha = (
            ErroRede(f"{destino.servidor} fechou a conexão antes do fim.", passageiro=True)
            if controle.fechada
            else ErroRede(f"{destino.servidor} não respondeu em HTTP válido.")
        )
    except Exception:
        falha = ErroRede(f"o pedido a {destino.servidor} falhou de forma inesperada.")
    raise _limpar(falha)


def conferir_ligacao(destino: Destino, *, politica: Politica, prazo: float = 5) -> None:
    """Só abre e fecha a conexão, para avisar cedo que o servidor está desligado."""
    destino = politica.conferir(str(destino))
    try:
        _Rede(destino, _Controle(prazo, None)).connect_tcp(destino.host, destino.porta).close()
        return
    except ErroRede as erro:
        falha = erro
    raise _limpar(falha)


def _limpar(erro: ErroRede) -> ErroRede:
    """Solta os erros e as funções de origem, que guardam o corpo e o cabeçalho com a chave.

    Deve ser usado fora do `except`; dentro dele, o Python ligaria os erros de novo.
    """
    erro.__cause__ = erro.__context__ = None
    return erro.with_traceback(None)


def _trocar(
    destino: Destino,
    conteudo: bytes,
    chave: SecretStr | None,
    maximo: int,
    controle: "_Controle",
) -> bytes:
    cabecalhos = {
        "Host": destino.servidor,
        "User-Agent": "crivo",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
        "Connection": "close",
    }
    if chave is not None:
        cabecalhos["Authorization"] = f"Bearer {chave.get_secret_value()}"
    url = httpcore.URL(
        scheme=destino.esquema, host=destino.host, port=destino.porta, target=destino.caminho or "/"
    )
    contexto = _contexto_tls() if destino.esquema == "https" else None
    with (
        httpcore.ConnectionPool(
            ssl_context=contexto, network_backend=_Rede(destino, controle)
        ) as conexoes,
        conexoes.stream("POST", url, headers=cabecalhos, content=conteudo) as resposta,
    ):
        _conferir_resposta(resposta, destino, maximo)
        dados = bytearray()
        for parte in resposta.iter_stream():
            dados += parte
            if len(dados) > maximo:
                raise _grande_demais(destino, maximo)
        return bytes(dados)


def _grande_demais(destino: Destino, maximo: int) -> ErroRede:
    return ErroRede(f"a resposta de {destino.servidor} passa do limite de {maximo} bytes.")


def _conferir_resposta(resposta: httpcore.Response, destino: Destino, maximo: int) -> None:
    """Recusa pelo cabeçalho, sem ler o corpo."""
    codigo = resposta.status
    if 300 <= codigo < 400:
        raise ErroRede(
            f"{destino.servidor} respondeu com redirecionamento ({codigo}), e o Crivo não segue "
            "redirecionamento. Configure o endereço final."
        )
    if not 200 <= codigo < 300:
        dica = " Confira a chave." if codigo in (401, 403) else ""
        raise ErroRede(
            f"{destino.servidor} respondeu com o código {codigo}.{dica}",
            passageiro=codigo in (408, 429) or codigo >= 500,
        )
    cabecalhos = {nome.lower(): valor for nome, valor in resposta.headers}
    # Pouco texto compactado pode virar gigabytes; por isso, nada é descompactado.
    if cabecalhos.get(b"content-encoding", b"identity").lower() != b"identity":
        raise ErroRede(f"{destino.servidor} enviou resposta compactada, que não foi pedida.")
    if int(cabecalhos.get(b"content-length", 0)) > maximo:  # o h11 já garante só dígitos
        raise _grande_demais(destino, maximo)


def _ler_json(dados: bytes, destino: Destino, chave: SecretStr | None) -> Any:
    segredo = chave.get_secret_value() if chave is not None else None
    if segredo:
        dados = dados.replace(segredo.encode(), MARCA_CHAVE.encode())
    try:
        valor = json.loads(dados.decode(), parse_constant=_recusar, parse_float=_finito)
        # De novo depois da leitura: no JSON, a chave pode vir com escapes, como \u0073k-1.
        return _mascarar(valor, segredo) if segredo else valor
    except (ValueError, RecursionError):
        raise ErroRede(f"a resposta de {destino.servidor} não é um JSON válido.") from None


def _mascarar(valor: Any, segredo: str) -> Any:
    if isinstance(valor, str):
        return valor.replace(segredo, MARCA_CHAVE)
    if isinstance(valor, list):
        return [_mascarar(item, segredo) for item in valor]
    if isinstance(valor, dict):
        return {_mascarar(k, segredo): _mascarar(v, segredo) for k, v in valor.items()}
    return valor


def _recusar(constante: str) -> None:
    raise ValueError(constante)


def _finito(texto: str) -> float:
    """1e999 é JSON válido, mas viraria infinito."""
    numero = float(texto)
    return _recusar(texto) if numero in (float("inf"), float("-inf")) else numero


@functools.cache
def _contexto_tls() -> ssl.SSLContext:
    return httpcore.default_ssl_context()


class _Controle:
    """Prazo e corte de um pedido inteiro."""

    def __init__(self, prazo: float, corte: threading.Event | None) -> None:
        self._prazo = prazo
        self._fim = time.monotonic() + prazo
        self._corte = corte
        self.fechada = False  # o servidor encerrou a conexão

    def fatia(self) -> float:
        """Quanto a próxima espera pode durar."""
        if self._corte is not None and self._corte.is_set():
            raise Cortado("o pedido foi interrompido.")
        restante = self._fim - time.monotonic()
        if restante <= 0:
            raise ErroRede(
                f"o servidor não terminou de responder em {self._prazo:g} s.", passageiro=True
            )
        return min(FATIA, restante)


class _Rede(httpcore.NetworkBackend):
    """Resolve o nome uma vez, confere os IPs e conecta a um deles, sem nova consulta."""

    def __init__(self, destino: Destino, controle: _Controle) -> None:
        self._destino = destino
        self._controle = controle

    def connect_tcp(self, host: str, port: int, *_: Any, **__: Any) -> httpcore.NetworkStream:
        # No Windows, uma recusa em ::1 leva 2 s, e quase todo servidor local usa 127.0.0.1.
        for ip in sorted(self._resolver(host, port), key=lambda ip: ip.version):
            try:
                return _Fluxo(_conectar(ip, port, self._controle), self._controle)
            except OSError:
                continue
        raise ErroRede(
            f"não foi possível conectar a {self._destino.servidor}. Confira se ele está ligado.",
            passageiro=True,
        )

    def _resolver(self, host: str, porta: int) -> list[EnderecoIP]:
        try:
            return [ipaddress.ip_address(host)]  # já conferido pela política
        except ValueError:
            pass
        # O DNS do sistema não aceita prazo: ele roda à parte e pode ser abandonado.
        respostas: queue.SimpleQueue[list[EnderecoIP]] = queue.SimpleQueue()
        threading.Thread(
            target=lambda: respostas.put(_consultar_dns(host, porta)), daemon=True
        ).start()
        while True:
            try:
                ips = respostas.get(timeout=self._controle.fatia())
                break
            except queue.Empty:
                continue
        if not ips:
            raise ErroRede(f"o nome {host} não foi encontrado.", passageiro=True)
        if host in LOCAIS and not all(ip.is_loopback for ip in ips):
            raise DestinoRecusado(f"{host} aponta para fora da própria máquina.")
        if any(ip_proibido(ip) for ip in ips):
            raise DestinoRecusado(f"{host} aponta para um endereço que nunca é permitido.")
        return ips


def _consultar_dns(host: str, porta: int) -> list[EnderecoIP]:
    try:
        achados = socket.getaddrinfo(host, porta, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return [ipaddress.ip_address(endereco[0]) for *_, endereco in achados]


def _conectar(ip: EnderecoIP, porta: int, controle: _Controle) -> socket.socket:
    controle.fatia()  # com prazo vencido ou corte acionado, nem começa
    familia = socket.AF_INET if ip.version == 4 else socket.AF_INET6
    sock = socket.socket(familia, socket.SOCK_STREAM)
    try:
        sock.setblocking(False)
        codigo = sock.connect_ex((str(ip), porta))
        if codigo in (0, errno.EINPROGRESS, errno.EWOULDBLOCK):
            with selectors.DefaultSelector() as seletor:
                seletor.register(sock, selectors.EVENT_WRITE)
                while not seletor.select(controle.fatia()):
                    pass
            codigo = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        if codigo:
            raise OSError(codigo, "conexão recusada")
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except BaseException:
        sock.close()
        raise
    return sock


class _Fluxo(httpcore.NetworkStream):
    def __init__(self, sock: socket.socket, controle: _Controle) -> None:
        self._sock = sock
        self._controle = controle

    def _em_fatias[T](self, operacao: Callable[[], T]) -> T:
        while True:
            self._sock.settimeout(self._controle.fatia())
            try:
                return operacao()
            except TimeoutError:
                continue

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        try:
            dados = self._em_fatias(lambda: self._sock.recv(max_bytes))
        except OSError:
            raise httpcore.ReadError from None
        self._controle.fechada = not dados
        return dados

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        try:
            while buffer:
                enviados = self._em_fatias(functools.partial(self._sock.send, buffer))
                buffer = buffer[enviados:]
        except OSError:
            # O httpcore ainda tenta ler: o servidor pode ter respondido antes de fechar.
            raise httpcore.WriteError from None

    def close(self) -> None:
        self._sock.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        try:
            self._sock = ssl_context.wrap_socket(
                self._sock, server_hostname=server_hostname, do_handshake_on_connect=False
            )
            self._em_fatias(self._sock.do_handshake)
        except ssl.SSLCertVerificationError:
            self.close()
            raise ErroRede(f"o certificado de {server_hostname} não é válido.") from None
        except OSError as erro:
            self.close()
            caiu = not isinstance(erro, ssl.SSLError) or isinstance(erro, ssl.SSLEOFError)
            raise ErroRede(
                f"não foi possível abrir a conexão criptografada com {server_hostname}. "
                "Confira se o servidor usa https.",
                passageiro=caiu,
            ) from None
        except ErroRede:
            self.close()
            raise
        return self
