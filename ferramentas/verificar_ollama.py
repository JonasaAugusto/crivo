"""Conversa de verdade com um LLM local, pelo Ollama. É opcional e fica fora da suíte.

Uso: uv run --no-sync python ferramentas/verificar_ollama.py [--agente-ollama]
     [--semente N] [--rotulo TEXTO]

Usa o banco `crivo_ollama`, que é criado se faltar, no mesmo PostgreSQL do projeto. Nada é
apagado, nenhum modelo é baixado e nenhum pedido sai da máquina.
"""

import argparse
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import Engine, func, make_url, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.banco.conexao import ErroBanco, criar_motor, migrar
from crivo.banco.modelos import Conversa, Execucao
from crivo.banco.resumo import Resumo, resumir
from crivo.config import Config, ErroConfiguracao
from crivo.config_remota import (
    ConfigOpenAI,
    ConfigSimulador,
    carregar_agente_remoto,
    carregar_simulador,
)
from crivo.precos import ErroPrecos, TabelaPrecos, carregar_precos

RAIZ = Path(__file__).resolve().parents[1]
BANCO = "crivo_ollama"
CENARIOS = RAIZ / "cenarios" / "lanchonete"
# Um pedido comum, um item que não existe e uma desistência.
CENARIOS_DO_AGENTE = ("pedido-simples", "item-fora-do-cardapio", "desiste-no-resumo")
DESTA_MAQUINA = {"127.0.0.1", "::1", "localhost"}
TEMPO_TURNO_AGENTE = 120  # segundos; o primeiro turno espera o modelo carregar


class NaoDaParaRodar(Exception):
    """Falta algo, ou a configuração sairia da máquina ou custaria dinheiro."""


@dataclass(frozen=True)
class Medida:
    execucao_id: uuid.UUID
    estado: str
    total: int
    concluidas: int
    encerramentos: dict[str, int]
    verificadas: int
    invalidas: int
    motivos: dict[str, int]
    gasto: Decimal
    sem_custo: int  # chamadas a um LLM cujo custo não é conhecido


def conferir_config(config: ConfigSimulador | ConfigOpenAI, precos: TabelaPrecos) -> None:
    """Não faz nenhum pedido."""
    modelo = config.parametros.modelo
    if urlsplit(config.url).hostname not in DESTA_MAQUINA:
        raise NaoDaParaRodar(f"{config.url} não é desta máquina. Use http://127.0.0.1:11434/v1.")
    if modelo.endswith("cloud"):
        # O Ollama local repassa esses modelos para os servidores dele.
        raise NaoDaParaRodar(f"o modelo {modelo} roda na nuvem do Ollama, e não nesta máquina.")
    preco = precos.modelos.get(modelo)
    if preco is None:
        raise NaoDaParaRodar(f"o modelo {modelo} não está no arquivo de preços, com preço zero.")
    if not preco.gratuito:
        raise NaoDaParaRodar(f"o modelo {modelo} tem preço maior que zero.")


def conferir_modelos(url: str, modelos: Iterable[str]) -> None:
    """Pergunta ao servidor o que ele tem. Não segue redirecionamento nem usa proxy."""
    partes = urlsplit(url)
    conexao = http.client.HTTPConnection(partes.hostname or "", partes.port or 80, timeout=10)
    try:
        conexao.request("GET", f"{partes.path.rstrip('/')}/models")
        resposta = conexao.getresponse()
        dados = json.loads(resposta.read(1_000_000))
        instalados = {modelo["id"] for modelo in dados["data"]}
    except (OSError, http.client.HTTPException):
        raise NaoDaParaRodar(f"o Ollama não respondeu em {url}. Abra o Ollama.") from None
    except (ValueError, KeyError, TypeError):
        raise NaoDaParaRodar(f"o que respondeu em {url} não parece ser o Ollama.") from None
    finally:
        conexao.close()
    for modelo in modelos:
        if modelo not in instalados:
            raise NaoDaParaRodar(
                f"o modelo {modelo} não está instalado. Para baixar: ollama pull {modelo}"
            )


def preparar_banco(url: str) -> str:
    """Cria o banco, se faltar, aplica as migrações e devolve a URL dele."""
    servidor = criar_motor(url)
    if servidor.url.host not in DESTA_MAQUINA:
        raise NaoDaParaRodar("CRIVO_BANCO_URL não aponta para esta máquina.")
    try:
        with servidor.connect().execution_options(isolation_level="AUTOCOMMIT") as conexao:
            existe = conexao.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :nome"), {"nome": BANCO}
            )
            if not existe:
                conexao.execute(text(f'CREATE DATABASE "{BANCO}"'))
    except OperationalError:
        raise NaoDaParaRodar(
            "o PostgreSQL não respondeu. Execute `docker compose up -d --wait`."
        ) from None
    finally:
        servidor.dispose()
    separada = make_url(url).set(database=BANCO).render_as_string(hide_password=False)
    motor = criar_motor(separada)
    try:
        migrar(motor)
    finally:
        motor.dispose()
    return separada


def montar_comando(
    executavel: str,
    cenarios: Path,
    simulador: Path,
    precos: Path,
    rotulo: str,
    semente: int,
    agente: Path | None = None,
) -> list[str]:
    comando = [executavel, "rodar", str(cenarios), "--simulador", str(simulador)]
    comando += ["--precos", str(precos), "--concorrencia", "1", "--rotulo", rotulo]
    comando += ["--semente", str(semente)]
    if agente is not None:
        comando += ["--agente", str(agente), "--tempo-limite", str(TEMPO_TURNO_AGENTE)]
    return comando


def rodar(comando: list[str], url: str) -> int:
    """Chama o comando de verdade, em prioridade baixa. A saída dele aparece aqui."""
    opcoes = {}
    if sys.platform == "win32":
        opcoes["creationflags"] = subprocess.BELOW_NORMAL_PRIORITY_CLASS
    ambiente = os.environ | {"CRIVO_BANCO_URL": url}
    return subprocess.run(comando, cwd=RAIZ, env=ambiente, **opcoes).returncode  # noqa: S603


def _execucoes(motor: Engine) -> set[uuid.UUID]:
    with Session(motor) as sessao:
        return set(sessao.scalars(select(Execucao.id)))


def medir(motor: Engine, execucao_id: uuid.UUID, *, agente_llm: bool) -> Medida:
    with Session(motor) as sessao:
        resumo = resumir(sessao, execucao_id)
        encerramentos = sessao.execute(
            select(Conversa.encerramento, func.count())
            .where(Conversa.execucao_id == execucao_id)
            .group_by(Conversa.encerramento)
        )
        return juntar(
            resumo, {nome: quantas for nome, quantas in encerramentos}, agente_llm=agente_llm
        )


def juntar(resumo: Resumo, encerramentos: dict[str, int], *, agente_llm: bool) -> Medida:
    # A lanchonete em Python não usa modelo e, por isso, nunca informa custo.
    com_llm = {"simulador", "agente"} if agente_llm else {"simulador"}
    motivos: Counter[str] = Counter()
    for lado in resumo.simulador.values():
        motivos.update(lado.motivos)
    return Medida(
        execucao_id=resumo.execucao_id,
        estado=resumo.estado,
        total=resumo.total,
        concluidas=resumo.concluidas,
        encerramentos=encerramentos,
        verificadas=sum(lado.verificadas for lado in resumo.simulador.values()),
        invalidas=sum(lado.invalidas for lado in resumo.simulador.values()),
        motivos={motivo: n for motivo, n in motivos.items() if n},
        gasto=resumo.gasto,
        sem_custo=sum(uso.sem_custo for uso in resumo.papeis if uso.papel in com_llm),
    )


def o_que_faltou(medida: Medida, *, exigir_desistencia: bool) -> list[str]:
    faltou = []
    if medida.estado != "concluida" or medida.concluidas < medida.total:
        faltou.append(f"{medida.concluidas} de {medida.total} conversas terminaram")
    for tipo in ("erro_simulador", "erro_agente"):
        if quantas := medida.encerramentos.get(tipo):
            faltou.append(f"conversas em `{tipo}`: {quantas}")
    if exigir_desistencia and not medida.encerramentos.get("desistiu"):
        faltou.append("nenhuma conversa terminou em `desistiu`")
    if medida.gasto or medida.sem_custo:
        faltou.append(
            f"o gasto deveria ser zero: {medida.gasto.normalize():f}, com {medida.sem_custo} "
            "chamadas de custo desconhecido"
        )
    return faltou


def descrever(medida: Medida, segundos: float) -> str:
    def _listar(contagem: dict[str, int]) -> str:
        return ", ".join(f"{nome} {n}" for nome, n in sorted(contagem.items())) or "nenhum"

    taxa = f" ({medida.invalidas / medida.verificadas:.0%})" if medida.verificadas else ""
    return "\n".join(
        (
            f"Execução: {medida.execucao_id}",
            f"Conversas: {medida.concluidas} de {medida.total}",
            f"Encerramentos: {_listar(medida.encerramentos)}",
            f"Simulador inválido: {medida.invalidas} de {medida.verificadas}{taxa}",
            f"Motivos: {_listar(medida.motivos)}",
            f"Tempo total: {segundos:.0f} s",
            f"Gasto: {medida.gasto.normalize():f}",
        )
    )


def _verificar(opcoes: argparse.Namespace) -> int:
    precos = carregar_precos(opcoes.precos)
    configs: list[ConfigSimulador | ConfigOpenAI] = [carregar_simulador(opcoes.simulador)]
    if opcoes.agente_ollama:
        agente = carregar_agente_remoto(opcoes.agente)
        if not isinstance(agente, ConfigOpenAI):
            raise NaoDaParaRodar(f"{opcoes.agente} precisa ser do tipo openai.")
        configs.append(agente)
    # Todas as recusas vêm antes do primeiro pedido.
    for config in configs:
        conferir_config(config, precos)
    for config in configs:
        conferir_modelos(config.url, [config.parametros.modelo])
    executavel = shutil.which("crivo", path=Path(sys.executable).parent)
    if executavel is None:
        raise NaoDaParaRodar("o comando crivo não está instalado. Execute `uv sync --locked`.")
    config = Config.carregar(RAIZ / ".env.example", RAIZ / ".env")
    url = preparar_banco(config.banco_url.get_secret_value())

    motor = criar_motor(url)
    try:
        antes = _execucoes(motor)
        inicio = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="crivo-ollama-") as pasta:
            cenarios = CENARIOS
            if opcoes.agente_ollama:
                cenarios = Path(pasta)
                for nome in CENARIOS_DO_AGENTE:
                    shutil.copy(CENARIOS / f"{nome}.yaml", cenarios)
            codigo = rodar(
                montar_comando(
                    executavel,
                    cenarios,
                    opcoes.simulador.resolve(),
                    opcoes.precos.resolve(),
                    opcoes.rotulo,
                    opcoes.semente,
                    opcoes.agente.resolve() if opcoes.agente_ollama else None,
                ),
                url,
            )
        segundos = time.monotonic() - inicio
        novas = _execucoes(motor) - antes
        if len(novas) != 1:
            raise NaoDaParaRodar(f"o comando saiu com {codigo} e não deixou uma execução nova.")
        medida = medir(motor, novas.pop(), agente_llm=opcoes.agente_ollama)
    finally:
        motor.dispose()
    print(f"\nVerificação com o Ollama, no banco {BANCO}\n{descrever(medida, segundos)}")
    faltou = o_que_faltou(medida, exigir_desistencia=not opcoes.agente_ollama)
    if codigo:
        faltou.append(f"`crivo rodar` saiu com {codigo}")
    for item in faltou:
        print(f"Faltou: {item}.")
    return 1 if faltou else 0


def principal(argumentos: list[str] | None = None) -> int:
    for saida in (sys.stdout, sys.stderr):
        if hasattr(saida, "reconfigure"):
            saida.reconfigure(encoding="utf-8")
    leitor = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    exemplos = RAIZ / "exemplos"
    leitor.add_argument(
        "--agente-ollama",
        action="store_true",
        help="roda três cenários com o modelo do Ollama também como agente",
    )
    leitor.add_argument("--simulador", type=Path, default=exemplos / "simulador-ollama.yaml")
    leitor.add_argument("--agente", type=Path, default=exemplos / "agente-ollama.yaml")
    leitor.add_argument("--precos", type=Path, default=exemplos / "precos-locais.yaml")
    leitor.add_argument("--rotulo", default="ollama")
    leitor.add_argument("--semente", type=int, default=42, help="outra semente dá outras conversas")
    opcoes = leitor.parse_args(argumentos)
    try:
        return _verificar(opcoes)
    except (NaoDaParaRodar, ErroConfiguracaoAgente, ErroPrecos, ErroConfiguracao, ErroBanco) as e:
        print(f"Erro: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(principal())
