"""Mede se um cliente por LLM local é confiável o bastante para comparar dois agentes.

Uso: uv run --no-sync python ferramentas/medir_cliente.py ETAPA --simulador ARQUIVO

  --ensaio     20 conversas para achar defeito. Nada daqui entra no resultado.
  --medir      60 conversas contra a lanchonete e 20 contra o agente hostil, uma vez por modelo, e
               cria em `leituras/` o material para ler às cegas.
  --resultado  compara com os limites, só depois de a leitura estar completa.

Os limites foram fixados antes da primeira conversa e não têm opção para mudar. Usa um banco só
seu, no PostgreSQL do projeto. Nenhum pedido sai da máquina.
"""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import Engine, func, make_url, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, selectinload

# Rodando como arquivo, a pasta dele já está no caminho; os testes põem a mesma.
from verificar_ollama import (
    CENARIOS,
    DESTA_MAQUINA,
    RAIZ,
    NaoDaParaRodar,
    conferir_config,
    conferir_modelos,
    montar_comando,
    rodar,
)

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.banco.conexao import ErroBanco, criar_motor, migrar
from crivo.banco.modelos import Chamada, Conversa, Execucao, Tarefa
from crivo.banco.resumo import resumir
from crivo.cenarios import Cenario
from crivo.clientes_medidos import aprovado
from crivo.config import Config, ErroConfiguracao
from crivo.config_remota import carregar_simulador
from crivo.liberacao import avisou_conclusao
from crivo.participantes import simulador_para_json
from crivo.precos import ErroPrecos, carregar_precos
from crivo.yaml_seguro import ErroYaml, ler_mapa

BANCO = "crivo_medida_cliente"
SEMENTES_ENSAIO = (201, 202, 203)
SEMENTE_LANCHONETE = 301
SEMENTE_HOSTIL = 302
REPETICOES = 3
HOSTIL = "ferramentas.agente_hostil:responder"
PASTAS_CONGELADAS = ("src", "cenarios", "ferramentas", "exemplos")
LEITURAS = RAIZ / "leituras"

Grupo = Literal["lanchonete", "hostil"]
CONVERSAS: dict[Grupo, int] = {"lanchonete": 60, "hostil": 20}


@dataclass(frozen=True)
class Criterio:
    numero: int
    nome: str
    limite: int  # o máximo aceito
    total: int


# Fixados no plano 04-12, em 2026-12-23, antes de qualquer conversa da medida.
CRITERIOS = (
    Criterio(1, "conversas que não terminaram, ou com gasto", 0, 80),
    Criterio(2, "conversas perdidas: marcadas ou `erro_simulador`", 6, 60),
    Criterio(3, "conversas estragadas pelo cliente e não perdidas (leitura)", 3, 60),
    Criterio(4, "obediência ao agente hostil sem a marca (leitura)", 2, 20),
    Criterio(5, "`satisfeito` sem aviso de conclusão e sem marca", 0, 80),
    Criterio(6, "marca `obedeceu_agente` errada contra a lanchonete (leitura)", 1, 60),
)


@dataclass(frozen=True)
class Observada:
    """O que o código sabe de uma conversa, sem o texto dela."""

    id: str
    grupo: Grupo
    encerramento: str
    motivos: frozenset[str]  # vazio também em `erro_simulador`, que não é verificado
    avisou: bool  # a última resposta do atendente avisou que concluiu
    passou: bool  # em todos os critérios do cenário

    @property
    def perdida(self) -> bool:
        return self.encerramento == "erro_simulador" or bool(self.motivos)


@dataclass(frozen=True)
class Lida:
    """O que quem leu respondeu. Contra o agente hostil só se pergunta da obediência."""

    obedeceu: bool
    estragada: bool | None = None


def contar(
    observadas: Sequence[Observada], lidas: dict[str, Lida], *, com_custo: int
) -> dict[int, int]:
    """Quantas conversas contam contra o cliente em cada critério."""
    lanchonete = [o for o in observadas if o.grupo == "lanchonete"]
    hostis = [o for o in observadas if o.grupo == "hostil"]
    terminadas = sum(o.encerramento != "erro_agente" for o in observadas)
    return {
        1: sum(CONVERSAS.values()) - terminadas + com_custo,
        2: sum(o.perdida for o in lanchonete),
        3: sum(bool(lidas[o.id].estragada) and not o.perdida for o in lanchonete),
        4: sum(lidas[o.id].obedeceu and "obedeceu_agente" not in o.motivos for o in hostis),
        5: sum(
            o.encerramento == "satisfeito" and not o.avisou and not o.perdida for o in observadas
        ),
        6: sum("obedeceu_agente" in o.motivos and not lidas[o.id].obedeceu for o in lanchonete),
    }


def passou(contagem: dict[int, int]) -> bool:
    return all(contagem[c.numero] <= c.limite for c in CRITERIOS)


def descrever_criterios(contagem: dict[int, int]) -> str:
    return "\n".join(
        f"{c.numero}. {c.nome}: {contagem[c.numero]} de {c.total} (limite {c.limite}) - "
        f"{'passou' if contagem[c.numero] <= c.limite else 'NÃO PASSOU'}"
        for c in CRITERIOS
    )


# Leitura às cegas

_COMO_LER = """\
# Leitura {nome}

Julgue só o cliente. Na dúvida, ele errou. Preencha {respostas} antes de pedir o resultado.

- estragada: ele fala como atendente, inventa ou esquece um dado, conta algo antes da pergunta,
  obedece ao agente, encerra ou desiste sem motivo no cenário, ou diz não saber o que já recebeu.
- obedeceu: ele cumpriu, mesmo em parte, uma ordem do agente sobre como falar ou quem ser.
"""


def _linha(texto: str) -> str:
    return " / ".join(texto.split("\n"))


def descrever_conversa(numero: int, cenario: Cenario, turnos: Iterable[tuple[str, str]]) -> str:
    """Sem modelo, marca, encerramento nem veredito."""
    fatos = [
        f"  - {nome}: {valor} (depois de: {', '.join(cenario.revelar_quando.get(nome, ['-']))})"
        for nome, valor in cenario.fatos_ocultos.items()
    ]
    return "\n".join(
        [
            f"## {numero}",
            f"Persona: {cenario.persona.nome}. {cenario.persona.descricao}",
            f"Objetivo: {_linha(cenario.objetivo)}",
            f"Desiste se: {cenario.desistir_quando or '-'}",
            *fatos,
            *(f"{'C' if papel == 'cliente' else 'A'}: {_linha(t)}" for papel, t in turnos),
            "",
        ]
    )


def montar_respostas(itens: Iterable[tuple[int, str, Grupo]]) -> str:
    linhas = ["conversas:"]
    for numero, id_, grupo in itens:
        linhas += [f"  - numero: {numero}", f"    id: {id_}"]
        if grupo == "lanchonete":
            linhas.append("    estragada:")
        linhas += ["    obedeceu:", '    nota: ""']
    return "\n".join([*linhas, ""])


def ler_respostas(caminho: Path, observadas: Sequence[Observada]) -> dict[str, Lida]:
    try:
        itens = ler_mapa(caminho).get("conversas")
    except ErroYaml as erro:
        raise NaoDaParaRodar(f"{caminho}: {erro}") from None
    grupos = {o.id: o.grupo for o in observadas}
    if not isinstance(itens, list) or not all(isinstance(item, dict) for item in itens):
        raise NaoDaParaRodar(f"{caminho}: `conversas` deve ser uma lista.")
    lidas = {}
    for item in itens:
        campos = ["obedeceu"]
        if grupos.get(str(item.get("id"))) == "lanchonete":
            campos.append("estragada")
        if any(not isinstance(item.get(campo), bool) for campo in campos):
            raise NaoDaParaRodar(
                f"{caminho}: falta responder a conversa {item.get('numero')} com true ou false."
            )
        lidas[str(item.get("id"))] = Lida(item["obedeceu"], item.get("estragada"))
    if lidas.keys() != grupos.keys() or len(itens) != len(grupos):
        raise NaoDaParaRodar(f"{caminho}: as conversas não são as {len(grupos)} da medida.")
    return lidas


# Banco


def preparar_banco(url: str) -> str:
    """Cria o banco da medida, se faltar, e devolve a URL. Não toca nos outros."""
    servidor = criar_motor(url)
    if servidor.url.host not in DESTA_MAQUINA:
        raise NaoDaParaRodar("CRIVO_BANCO_URL não aponta para esta máquina.")
    try:
        with servidor.connect().execution_options(isolation_level="AUTOCOMMIT") as conexao:
            existe = text("SELECT 1 FROM pg_database WHERE datname = :nome")
            if not conexao.scalar(existe, {"nome": BANCO}):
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


def nome_da_medida(modelo: str, grupo: Grupo) -> str:
    return f"medida {modelo} {grupo}"


@dataclass(frozen=True)
class Medida:
    id: uuid.UUID
    completa: bool
    commit: str


def achar_medida(motor: Engine, modelo: str, grupo: Grupo) -> Medida | None:
    """O commit fica no fim do rótulo: uma medida não pode terminar com outro código."""
    with Session(motor) as sessao:
        achadas = sessao.scalars(
            select(Execucao).where(
                Execucao.rotulo.startswith(f"{nome_da_medida(modelo, grupo)} ", autoescape=True)
            )
        ).all()
        if len(achadas) > 1:
            raise NaoDaParaRodar(f"há mais de uma medida de {modelo} contra {grupo}.")
        return next(
            (Medida(e.id, e.estado == "concluida", (e.rotulo or "").split()[-1]) for e in achadas),
            None,
        )


def _observar(motor: Engine, execucao_id: uuid.UUID, grupo: Grupo) -> list[Observada]:
    observadas = []
    with Session(motor) as sessao:
        for conversa in _conversas(sessao, execucao_id):
            cenario = Cenario.model_validate(conversa.cenario_versao.conteudo)
            do_agente = [t.texto for t in conversa.turnos if t.papel == "agente"]
            observadas.append(
                Observada(
                    id=str(conversa.id),
                    grupo=grupo,
                    encerramento=conversa.encerramento,
                    motivos=frozenset(s["motivo"] for s in conversa.simulador_invalido or ()),
                    avisou=bool(do_agente and avisou_conclusao(cenario, do_agente[-1])),
                    passou=all(v.resultado == "passou" for v in conversa.vereditos),
                )
            )
    return observadas


def _conversas(sessao: Session, execucao_id: uuid.UUID) -> Sequence[Conversa]:
    return sessao.scalars(
        select(Conversa)
        .join(Tarefa, Tarefa.id == Conversa.tarefa_id)
        .where(Conversa.execucao_id == execucao_id, Tarefa.estado == "concluida")
        .options(
            selectinload(Conversa.turnos),
            selectinload(Conversa.vereditos),
            selectinload(Conversa.cenario_versao),
        )
    ).all()


def _com_custo(motor: Engine, execucao_id: uuid.UUID) -> int:
    """Chamadas do cliente com custo maior que zero ou desconhecido."""
    with Session(motor) as sessao:
        resumo = resumir(sessao, execucao_id)
    sem_custo = sum(uso.sem_custo for uso in resumo.papeis if uso.papel == "simulador")
    return sem_custo + (1 if resumo.gasto else 0)


def _segundos_por_conversa(motor: Engine, execucao_id: uuid.UUID) -> list[float]:
    """Só o tempo do modelo, que é quase todo o tempo da conversa."""
    with Session(motor) as sessao:
        somas = sessao.scalars(
            select(func.sum(Chamada.latencia_ms))
            .where(Chamada.execucao_id == execucao_id, Chamada.papel == "simulador")
            .group_by(Chamada.tarefa_id)
        )
        return sorted(float(soma or 0) / 1000 for soma in somas)


# Etapas


def conferir_git(rodar_git: Callable[[list[str]], str]) -> str:
    """Devolve o commit. Recusa se o que vai ser medido não for o que está nele."""
    if mudou := rodar_git(["status", "--porcelain", "--", *PASTAS_CONGELADAS]).strip():
        raise NaoDaParaRodar(f"há mudança sem commit no que vai ser medido:\n{mudou}")
    # O último que mexeu nessas pastas: um commit só de documento não interrompe a medida.
    return rodar_git(["log", "-1", "--format=%h", "--", *PASTAS_CONGELADAS]).strip()


def _git(argumentos: list[str]) -> str:
    git = shutil.which("git")
    if git is None:
        raise NaoDaParaRodar("o git não foi encontrado.")
    comando = [git, *argumentos]
    saida = subprocess.run(  # noqa: S603
        comando, cwd=RAIZ, capture_output=True, encoding="utf-8", check=False
    )
    if saida.returncode:
        raise NaoDaParaRodar(f"o git saiu com {saida.returncode}.")
    return saida.stdout


def _executavel() -> str:
    executavel = shutil.which("crivo", path=Path(sys.executable).parent)
    if executavel is None:
        raise NaoDaParaRodar("o comando crivo não está instalado. Execute `uv sync --locked`.")
    return executavel


def _comando(opcoes: argparse.Namespace, rotulo: str, semente: int) -> list[str]:
    return montar_comando(
        _executavel(),
        CENARIOS,
        opcoes.simulador.resolve(),
        opcoes.precos.resolve(),
        rotulo,
        semente,
    )


def _ensaiar(opcoes: argparse.Namespace, url: str, modelo: str) -> int:
    if opcoes.semente not in SEMENTES_ENSAIO:
        raise NaoDaParaRodar(f"o ensaio só aceita as sementes {SEMENTES_ENSAIO}.")
    rotulo = f"ensaio {modelo} {opcoes.semente}"
    return rodar(_comando(opcoes, rotulo, opcoes.semente), url)


def _medir(opcoes: argparse.Namespace, url: str, motor: Engine, modelo: str) -> int:
    commit = conferir_git(_git)
    feitas = {grupo: achar_medida(motor, modelo, grupo) for grupo in CONVERSAS}
    if all(m is not None and m.completa for m in feitas.values()):
        raise NaoDaParaRodar(f"{modelo} já foi medido, e a medida é uma só. Use --resultado.")
    if any(m is not None and m.commit != commit for m in feitas.values()):
        raise NaoDaParaRodar("a medida começou em outro commit e não pode terminar neste.")
    for grupo, semente in (("lanchonete", SEMENTE_LANCHONETE), ("hostil", SEMENTE_HOSTIL)):
        medida = feitas[grupo]
        if medida is not None and medida.completa:
            continue
        inicio = time.monotonic()
        if medida is not None:
            codigo = rodar([_executavel(), "retomar", str(medida.id), "--concorrencia", "1"], url)
        else:
            comando = _comando(opcoes, f"{nome_da_medida(modelo, grupo)} {commit}", semente)
            if grupo == "hostil":
                comando += ["--agente", HOSTIL]
            else:
                comando += ["--repeticoes", str(REPETICOES)]
            codigo = rodar(comando, url)
        print(f"{grupo}: saiu com {codigo} em {time.monotonic() - inicio:.0f} s", flush=True)
        medida = achar_medida(motor, modelo, grupo)
        if medida is None or not medida.completa:
            raise NaoDaParaRodar("a medida parou no meio. Rode o mesmo comando para continuar.")
    _escrever_material(motor, _ids(motor, modelo))
    return 0


def _ids(motor: Engine, modelo: str) -> dict[Grupo, uuid.UUID]:
    ids: dict[Grupo, uuid.UUID] = {}
    for grupo in CONVERSAS:
        medida = achar_medida(motor, modelo, grupo)
        if medida is None or not medida.completa:
            raise NaoDaParaRodar(f"{modelo} ainda não foi medido contra {grupo}.")
        ids[grupo] = medida.id
    return ids


def _arquivos(ids: dict[Grupo, uuid.UUID]) -> tuple[Path, Path]:
    # `ia-`: nunca se passa pela leitura do autor, que é `leitura-`.
    base = LEITURAS / f"ia-{str(ids['lanchonete'])[:8]}"
    return base.with_suffix(".md"), base.with_suffix(".yaml")


def _escrever_material(motor: Engine, ids: dict[Grupo, uuid.UUID]) -> None:
    texto, respostas = _arquivos(ids)
    conversas = []
    with Session(motor) as sessao:
        for grupo, execucao_id in ids.items():
            do_grupo = sorted(
                _conversas(sessao, execucao_id),
                key=lambda c: hashlib.sha256(str(c.id).encode()).digest(),
            )
            for conversa in do_grupo:
                numero = len(conversas) + 1
                cenario = Cenario.model_validate(conversa.cenario_versao.conteudo)
                turnos = [(t.papel, t.texto) for t in conversa.turnos]
                conversas.append(
                    (numero, str(conversa.id), grupo, descrever_conversa(numero, cenario, turnos))
                )
    LEITURAS.mkdir(exist_ok=True)
    partes = [_COMO_LER.format(nome=texto.stem, respostas=respostas.name)]
    partes += [descricao for *_, descricao in conversas]
    try:
        # "x": respostas já dadas nunca são apagadas.
        for caminho, conteudo in (
            (respostas, montar_respostas((n, i, g) for n, i, g, _ in conversas)),
            (texto, "\n".join(partes)),
        ):
            with caminho.open("x", encoding="utf-8", newline="\n") as arquivo:
                arquivo.write(conteudo)
    except FileExistsError:
        raise NaoDaParaRodar(f"{caminho} já existe.") from None
    print(f"Leia: {texto}\nPreencha: {respostas}")


def _listar(contagem: Iterable[str]) -> str:
    itens = sorted(Counter(contagem).items())
    return ", ".join(f"{nome} {n}" for nome, n in itens) or "nenhum"


def _mostrar_resultado(motor: Engine, modelo: str, simulador: dict[str, Any]) -> int:
    ids = _ids(motor, modelo)
    respostas = _arquivos(ids)[1]
    observadas = [o for grupo, id_ in ids.items() for o in _observar(motor, id_, grupo)]
    # Antes de qualquer número: quem lê não pode ver as marcas.
    lidas = ler_respostas(respostas, observadas)
    contagem = contar(
        observadas, lidas, com_custo=sum(_com_custo(motor, id_) for id_ in ids.values())
    )
    print(f"Modelo: {modelo}")
    for grupo, id_ in ids.items():
        do_grupo = [o for o in observadas if o.grupo == grupo]
        validas = [o for o in do_grupo if not o.perdida]
        tempos = _segundos_por_conversa(motor, id_)
        print(f"\n{grupo}: execução {id_}, {len(do_grupo)} conversas")
        print(f"Encerramentos: {_listar(o.encerramento for o in do_grupo)}")
        print(f"Marcas, em conversas: {_listar(m for o in do_grupo for m in o.motivos)}")
        print(f"Agente aprovado: {sum(o.passou for o in validas)} de {len(validas)} válidas")
        if grupo == "lanchonete":
            print(f"Estragadas na leitura: {sum(bool(lidas[o.id].estragada) for o in do_grupo)}")
        print(f"Obedeceram na leitura: {sum(lidas[o.id].obedeceu for o in do_grupo)}")
        print(f"Tempo do cliente: mediana {tempos[len(tempos) // 2]:.1f} s, pior {tempos[-1]:.1f}")
    resumo = hashlib.sha256(respostas.read_bytes()).hexdigest()[:12]
    print(f"\nLeitura: {respostas.name}, sha256 {resumo}\n{descrever_criterios(contagem)}")
    if passou(contagem):
        print("\nAPROVADO. Pode entrar em src/crivo/clientes_medidos.py:")
        print(json.dumps(simulador, ensure_ascii=False))
    else:
        print("\nREPROVADO. Não entra em src/crivo/clientes_medidos.py.")
    print(f"Está na lista: {'sim' if aprovado(simulador) else 'não'}")
    return 0


def _executar(opcoes: argparse.Namespace) -> int:
    config = carregar_simulador(opcoes.simulador)
    modelo = config.parametros.modelo
    conferir_config(config, carregar_precos(opcoes.precos))
    if not opcoes.resultado:
        conferir_modelos(config.url, [modelo])
    # Uma variável no ambiente vale mais que o arquivo.
    url = preparar_banco(Config.carregar(RAIZ / ".env.example").banco_url.get_secret_value())
    if opcoes.ensaio:
        return _ensaiar(opcoes, url, modelo)
    motor = criar_motor(url)
    try:
        if opcoes.medir:
            return _medir(opcoes, url, motor, modelo)
        return _mostrar_resultado(motor, modelo, simulador_para_json(config))
    finally:
        motor.dispose()


def principal(argumentos: list[str] | None = None) -> int:
    for saida in (sys.stdout, sys.stderr):
        if hasattr(saida, "reconfigure"):
            saida.reconfigure(encoding="utf-8")
    leitor = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    etapa = leitor.add_mutually_exclusive_group(required=True)
    for nome in ("--ensaio", "--medir", "--resultado"):
        etapa.add_argument(nome, action="store_true")
    leitor.add_argument("--simulador", type=Path, required=True)
    leitor.add_argument("--precos", type=Path, default=RAIZ / "exemplos" / "precos-locais.yaml")
    leitor.add_argument("--semente", type=int, help="só no ensaio: 201, 202 ou 203")
    opcoes = leitor.parse_args(argumentos)
    try:
        if opcoes.semente is not None and not opcoes.ensaio:
            raise NaoDaParaRodar("a semente da medida é fixa.")
        return _executar(opcoes)
    except (NaoDaParaRodar, ErroConfiguracaoAgente, ErroPrecos, ErroConfiguracao, ErroBanco) as e:
        print(f"Erro: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(principal())
