"""Único caminho de saída HTTP do Crivo: só destinos permitidos."""

import ipaddress
import re
from dataclasses import dataclass
from typing import Self
from urllib.parse import urlsplit

from crivo.config import ErroConfiguracao

EnderecoIP = ipaddress.IPv4Address | ipaddress.IPv6Address

PORTAS = {"http": 80, "https": 443}
LOCAIS = {"localhost", "127.0.0.1", "::1"}
_NOME = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
_NUMERO = re.compile(r"[0-9]+|0x[0-9a-f]*")
_AJUDA = "Só a própria máquina e os servidores em CRIVO_HOSTS_PERMITIDOS podem ser acessados."


class ErroRede(Exception):
    """Mensagem pronta para o usuário, sem corpo, chave nem destino de redirecionamento."""

    def __init__(self, mensagem: str, *, passageiro: bool = False) -> None:
        super().__init__(mensagem)
        self.passageiro = passageiro


class DestinoRecusado(ErroRede):
    """O pedido não pode sair; tentar de novo não muda nada."""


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
