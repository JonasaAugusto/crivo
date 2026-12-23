"""Cria execuções e conduz as conversas delas em paralelo, até terminar ou poder ser retomada."""

import queue
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Protocol

from pydantic import ValidationError
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from crivo.adaptadores import ErroConfiguracaoAgente
from crivo.agentes_remotos import criar_agente_remoto
from crivo.avaliadores import avaliar
from crivo.banco.conexao import criar_motor
from crivo.banco.fila import (
    ExecucaoEmUso,
    TarefaPerdida,
    TarefaRetirada,
    Trava,
    concluir_tarefa,
    criar_tarefas,
    planejar_tarefas,
    recuperar_tarefas,
    retirar_tarefa,
    trava_execucao,
)
from crivo.banco.modelos import (
    CenarioVersao,
    Conversa,
    EstadoExecucao,
    Execucao,
    Lado,
    Tarefa,
)
from crivo.banco.modelos import Veredito as VereditoGravado
from crivo.banco.orcamento import absorver_orfas
from crivo.banco.repositorio import DadosLado, criar_execucao, mudar_estado, registrar_versao
from crivo.cenarios import Cenario
from crivo.config_remota import (
    ConfigAgente,
    ConfigOpenAI,
    ConfigSimulador,
    de_json,
    descrever,
    para_json,
)
from crivo.contratos import AgenteTestado, PararConversa, ResultadoConversa, Veredito
from crivo.conversa import conversar
from crivo.dados_pessoais import mascarar_texto, proteger
from crivo.isolamento import AgenteIsolado
from crivo.medidor import MedidorBanco, TetoAtingido
from crivo.participantes import (
    CLIENTE,
    MedidorProtegido,
    Simulador,
    com_maximos,
    conferir_acesso,
    simulador_de_json,
    simulador_para_json,
)
from crivo.precos import PERFIL_ROTEIRO, PerfilChamada, TabelaPrecos, conferir_declaracao
from crivo.rede import Politica
from crivo.usuario_simulado import UsuarioRoteirizado

# A coluna é BIGINT com sinal.
SEMENTE_MINIMA, SEMENTE_MAXIMA = -(2**63), 2**63 - 1
REPETICOES_MAXIMAS = 50
TEMPO_TURNO_MAXIMO = 600
CONCORRENCIA_MAXIMA = 16
MOTIVO_USUARIO = "Interrompida pelo usuário."
# No Windows, uma espera sem prazo na thread principal não atende ao Ctrl+C.
_ESPERA = 0.2
_INTERVALO_POSSE = 0.5
# Conversas sem nenhuma fala válida do cliente por LLM que bastam para parar.
_CONVERSAS_SEM_FALA = 3


class ErroExecucao(Exception):
    pass


@dataclass(frozen=True)
class LadoConfig:
    """Uma versão do agente e o que foi declarado sobre as chamadas dela.

    Com `config`, o agente é remoto, e `agente` é só a descrição dele. Na API da OpenAI, o modelo
    e os máximos que faltarem aqui saem da configuração.
    """

    agente: str
    modelo: str | None = None
    max_entrada: int | None = None
    max_saida: int | None = None
    config: ConfigAgente | None = None  # None = função Python


@dataclass(frozen=True)
class ConfigExecucao:
    lados: dict[Lado, LadoConfig]  # só A, ou A e B
    rotulo: str | None = None
    semente: int = 42
    repeticoes: int = 1
    tempo_turno: int = 60
    teto: Decimal | None = None
    precos: TabelaPrecos | None = None
    simulador: ConfigSimulador | None = None  # None = o cliente segue o roteiro


class AgenteGerenciado(AgenteTestado, Protocol):
    def iniciar(self) -> None: ...

    def matar(self) -> None:
        """Corta o que estiver em andamento. É o único método chamado de outra thread."""
        ...

    def fechar(self) -> None: ...


# Recebe a referência e o tempo limite por turno, em segundos.
FabricaAgente = Callable[[str, int], AgenteGerenciado]


def agente_isolado(referencia: str, tempo_turno: int) -> AgenteGerenciado:
    return AgenteIsolado(referencia, tempo_turno=tempo_turno)


def _criar_agente(
    referencia: str,
    config: ConfigAgente | None,
    tempo_turno: int,
    fabrica: FabricaAgente,
    politica: Politica,
) -> AgenteGerenciado:
    if config is None:
        return fabrica(referencia, tempo_turno)
    return criar_agente_remoto(config, politica=politica, tempo_turno=tempo_turno)


@dataclass(frozen=True)
class ConversaConcluida:
    versao: int
    resultado: ResultadoConversa
    vereditos: list[Veredito]
    lado: Lado
    repeticao: int


@dataclass(frozen=True)
class ResumoExecucao:
    """Números da execução inteira, e não só desta chamada."""

    execucao_id: uuid.UUID
    estado: EstadoExecucao
    motivo: str | None
    total: int
    concluidas: int
    criterios_passaram: int
    criterios_falharam: int  # inclui os não avaliáveis


def _conferir_faixa(nome: str, valor: int, minimo: int, maximo: int) -> None:
    if not minimo <= valor <= maximo:
        raise ErroExecucao(f"{nome} precisa ficar entre {minimo} e {maximo}.")


def _conferir_cenarios(cenarios: list[Cenario], *, exigir_roteiro: bool) -> None:
    if not cenarios:
        raise ErroExecucao("Nenhum cenário para rodar.")
    sem_roteiro = [c.id for c in cenarios if c.roteiro is None]
    if exigir_roteiro and sem_roteiro:
        raise ErroExecucao(
            f"O modo simulado exige o campo roteiro. Falta em: {', '.join(sem_roteiro)}."
        )


def _completar_lado(lado: LadoConfig) -> LadoConfig:
    if lado.config is None:
        return lado
    config = com_maximos(lado.config, lado.max_entrada, lado.max_saida)
    lado = replace(lado, agente=descrever(config), config=config)
    if not isinstance(config, ConfigOpenAI):
        return lado
    parametros = config.parametros
    if lado.modelo not in (None, parametros.modelo):
        raise ErroExecucao("O modelo declarado para o agente é diferente do da configuração dele.")
    return replace(
        lado,
        modelo=parametros.modelo,
        max_entrada=parametros.max_entrada,
        max_saida=parametros.max_saida,
    )


def _dados_lado(lado: LadoConfig) -> DadosLado:
    config = None if lado.config is None else para_json(lado.config)
    return DadosLado(**vars(lado) | {"config": config})


def criar(
    motor: Engine,
    cenarios: list[Cenario],
    config: ConfigExecucao,
    *,
    fabrica: FabricaAgente = agente_isolado,
    politica: Politica | None = None,
) -> uuid.UUID:
    """Confere tudo, grava a execução com a fila completa e devolve o id. Não conversa.

    Tudo o que pode ser recusado é recusado antes da primeira gravação, inclusive um agente que
    não carrega ou um serviço desligado. `fabrica` só vale para agentes em Python. Sem `politica`,
    só a própria máquina pode ser acessada. Lança ErroExecucao, ErroPrecos ou
    ErroConfiguracaoAgente.
    """
    if set(config.lados) not in ({"A"}, {"A", "B"}):
        raise ErroExecucao("A execução precisa do lado A, sozinho ou com o lado B.")
    _conferir_faixa("A semente", config.semente, SEMENTE_MINIMA, SEMENTE_MAXIMA)
    _conferir_faixa("O número de repetições", config.repeticoes, 1, REPETICOES_MAXIMAS)
    _conferir_faixa("O tempo limite, em segundos,", config.tempo_turno, 1, TEMPO_TURNO_MAXIMO)
    _conferir_cenarios(cenarios, exigir_roteiro=config.simulador is None)
    politica = politica or Politica()
    lados = {nome: _completar_lado(lado) for nome, lado in config.lados.items()}
    # Antes de qualquer conexão, inclusive a de outro participante.
    for lado in lados.values():
        if lado.config is not None:
            conferir_acesso(lado.config, politica, "agente")
    if config.simulador is not None:
        conferir_acesso(config.simulador, politica, CLIENTE)
    for lado in lados.values():
        conferir_declaracao(
            modelo=lado.modelo,
            max_entrada=lado.max_entrada,
            max_saida=lado.max_saida,
            tabela=config.precos,
            teto=config.teto,
        )
    if config.simulador is not None:
        simulador = Simulador.conferir(
            config.simulador, politica=politica, tabela=config.precos, teto=config.teto
        )
        simulador.conferir_ligacao()
    for lado in lados.values():
        agente = _criar_agente(lado.agente, lado.config, config.tempo_turno, fabrica, politica)
        try:
            agente.iniciar()
        except ErroConfiguracaoAgente as erro:
            if lado.config is None:  # a mensagem do agente em Python já diz o que é
                raise
            raise ErroConfiguracaoAgente(_explicar(erro)) from None
        finally:
            agente.fechar()

    precos = config.precos
    try:
        with Session(motor) as sessao, sessao.begin():
            # Em ordem de id, como pede registrar_versao.
            ordenados = sorted(cenarios, key=lambda c: c.id)
            versoes = [(c.id, registrar_versao(sessao, c).id) for c in ordenados]
            execucao_id = criar_execucao(
                sessao,
                lados={nome: _dados_lado(lado) for nome, lado in lados.items()},
                rotulo=config.rotulo,
                semente=config.semente,
                repeticoes=config.repeticoes,
                tempo_turno_s=config.tempo_turno,
                teto=config.teto,
                modo="simulado" if config.simulador is None else "llm",
                simulador=(
                    None if config.simulador is None else simulador_para_json(config.simulador)
                ),
                **({} if precos is None else {"moeda": precos.moeda, "precos": precos.para_json()}),
            ).id
            planejadas = planejar_tarefas(
                versoes,
                semente=config.semente,
                lados=tuple(sorted(config.lados)),
                repeticoes=config.repeticoes,
            )
            criar_tarefas(sessao, execucao_id, planejadas)
    except SQLAlchemyError as erro:
        raise ErroExecucao(
            f"Falha ao criar a execução no banco ({type(erro).__name__}). Nada foi gravado."
        ) from erro
    return execucao_id


@dataclass(frozen=True)
class _Preparo:
    """O que as threads precisam saber, lido do banco e nunca dos arquivos."""

    agentes: dict[Lado, tuple[str, ConfigAgente | None]]
    simulador: Simulador | None  # None = roteiro
    politica: Politica
    perfis: dict[Lado, PerfilChamada]
    tabela: TabelaPrecos | None
    tempo_turno: int
    cenarios: Mapping[int, tuple[Cenario, int]]  # id da versão -> cenário e número
    pendentes: int


def _ler_cenarios(sessao: Session, execucao_id: uuid.UUID) -> dict[int, tuple[Cenario, int]]:
    usadas = select(Tarefa.cenario_versao_id).where(
        Tarefa.execucao_id == execucao_id, Tarefa.estado != "concluida"
    )
    cenarios = {}
    for versao in sessao.scalars(select(CenarioVersao).where(CenarioVersao.id.in_(usadas))):
        try:
            cenario = Cenario.model_validate(versao.conteudo)
        except ValidationError:
            raise ErroExecucao(
                f"O cenário {versao.cenario_id}, versão {versao.numero}, foi gravado em um formato "
                "que esta versão do Crivo não lê. Crie uma nova execução."
            ) from None
        cenarios[versao.id] = cenario, versao.numero
    return cenarios


def _preparar(
    sessao: Session,
    execucao_id: uuid.UUID,
    teto: Decimal | None,
    max_entrada: int | None,
    max_saida: int | None,
    politica: Politica,
) -> _Preparo:
    """Recupera o que um processo morto deixou e marca a execução como rodando. Exige a trava."""
    # Antes de ler o gasto: a reserva órfã passa a contar nele.
    recuperar_tarefas(sessao, execucao_id)
    absorver_orfas(sessao, execucao_id)
    execucao = sessao.get(Execucao, execucao_id, with_for_update=True)
    if execucao is None:
        raise ErroExecucao(f"A execução {execucao_id} não existe.")
    if execucao.estado == "concluida":
        raise ErroExecucao(f"A execução {execucao_id} já está concluída. Não há o que retomar.")
    if execucao.estado == "falhou":
        raise ErroExecucao(
            f"A execução {execucao_id} falhou em uma versão antiga do Crivo e não pode ser "
            "retomada. Crie uma nova execução."
        )

    com_modelo = [lado for lado in execucao.lados if lado.modelo is not None]
    # Sem nenhum modelo, a conferência abaixo recebe os máximos e os recusa com a explicação.
    for lado in com_modelo or execucao.lados:
        lado.max_entrada = lado.max_entrada if max_entrada is None else max_entrada
        lado.max_saida = lado.max_saida if max_saida is None else max_saida
    tabela = None if execucao.precos is None else TabelaPrecos.de_json(execucao.precos)
    perfis = {
        lado.lado: conferir_declaracao(
            modelo=lado.modelo,
            max_entrada=lado.max_entrada,
            max_saida=lado.max_saida,
            tabela=tabela,
            teto=execucao.teto if teto is None else teto,
        )
        for lado in execucao.lados
    }
    agentes = {}
    for lado in execucao.lados:
        config = None
        if lado.config is not None:
            config = com_maximos(de_json(lado.config), lado.max_entrada, lado.max_saida)
            conferir_acesso(config, politica, "agente")
        agentes[lado.lado] = lado.agente, config
    simulador = None
    if execucao.simulador is not None:
        config = simulador_de_json(execucao.simulador)
        if config is None:
            raise ErroExecucao(
                f"A execução {execucao_id} foi criada com outra versão das instruções ou do "
                "verificador do cliente simulado. Terminá-la agora misturaria conversas que não "
                "se comparam. Crie uma nova execução."
            )
        simulador = Simulador.conferir(
            config,
            politica=politica,
            tabela=tabela,
            teto=execucao.teto if teto is None else teto,
        )
    if teto is not None:
        if teto <= execucao.gasto:
            raise ErroExecucao(
                f"O teto precisa ser maior que o gasto atual, de {execucao.gasto:f} "
                f"{execucao.moeda}."
            )
        execucao.teto = teto
    sessao.flush()  # mudar_estado relê a linha
    mudar_estado(sessao, execucao_id, "rodando")
    return _Preparo(
        agentes=agentes,
        simulador=simulador,
        politica=politica,
        perfis=perfis,
        tabela=tabela,
        tempo_turno=execucao.tempo_turno_s,
        cenarios=_ler_cenarios(sessao, execucao_id),
        pendentes=sessao.scalar(
            select(func.count())
            .select_from(Tarefa)
            .where(Tarefa.execucao_id == execucao_id, Tarefa.estado != "concluida")
        ),
    )


def _explicar(erro: BaseException) -> str:
    """Motivo gravado e exibido. Nunca traz SQL, conteúdo de conversa nem dados da conexão."""
    if isinstance(erro, KeyboardInterrupt):
        return MOTIVO_USUARIO
    if isinstance(erro, ErroConfiguracaoAgente):
        # Pode ter a mensagem de um erro do próprio agente, com dados de alguém.
        return mascarar_texto(f"O agente não iniciou. {erro}")
    if isinstance(erro, PararConversa | TarefaPerdida):
        return str(erro)
    if isinstance(erro, OperationalError | InterfaceError):
        return f"O banco falhou ou a conexão com ele caiu ({type(erro).__name__})."
    return f"Erro no Crivo: {type(erro).__name__}."


class _Corrida:
    """Uma passagem pela fila, com várias threads. Exige a trava da execução.

    As threads só conversam e gravam conversas. Avisos, paradas e o estado final são da thread
    principal.
    """

    def __init__(
        self,
        motor: Engine,
        execucao_id: uuid.UUID,
        preparo: _Preparo,
        trava: Trava,
        *,
        ao_concluir: Callable[[ConversaConcluida], None] | None,
        parar: threading.Event,
        fabrica: FabricaAgente,
    ) -> None:
        self._motor = motor
        self._execucao_id = execucao_id
        self._preparo = preparo
        self._trava = trava
        self._conferir_posse_em = 0.0
        self._ao_concluir = ao_concluir
        self._parar = parar
        self._fabrica = fabrica
        self._cadeado = threading.Lock()
        self._agentes: list[AgenteGerenciado] = []
        # Dois sinais: a pausa só impede novas conversas; o corte também encerra as em andamento.
        self._pausar = threading.Event()
        self._motivo_pausa: str | None = None
        self._cortar = threading.Event()
        self._causa: str | None = None
        self._cliente_falou = False
        self._sem_fala = 0
        # Cada conclusão e, por último, a própria thread, quando ela termina.
        self._avisos: queue.SimpleQueue[ConversaConcluida | threading.Thread] = queue.SimpleQueue()

    def rodar(self, concorrencia: int) -> ResumoExecucao:
        falha: BaseException | None = None
        threads: list[threading.Thread] = []
        try:
            for _ in range(min(concorrencia, self._preparo.pendentes)):
                thread = threading.Thread(target=self._trabalhar, daemon=True)
                thread.start()
                threads.append(thread)
        except BaseException as erro:
            falha = erro
            self._interromper(_explicar(erro))
        # A trava só pode ser solta depois que todas as threads terminarem. Por isso, nem um
        # segundo Ctrl+C sai deste laço: ele já está cortando tudo.
        while any(thread.is_alive() for thread in threads) or not self._avisos.empty():
            try:
                self._acompanhar(avisar=falha is None)
            except BaseException as erro:
                falha = falha or erro
                self._interromper(_explicar(erro))
        if self._parar.is_set():  # as threads podem ter saído antes de o laço notar
            self._interromper(MOTIVO_USUARIO)
        try:
            resumo = self._finalizar()
        except SQLAlchemyError as erro:
            if falha is None:
                raise ErroExecucao(
                    f"{self._causa or 'As conversas terminaram.'} Não foi possível gravar o estado "
                    f"final no banco ({type(erro).__name__}). A execução {self._execucao_id} pode "
                    f"ser retomada com `crivo retomar {self._execucao_id}`."
                ) from None
        except ErroExecucao:
            if falha is None:
                raise
        if falha is not None:
            raise falha
        return resumo

    def _acompanhar(self, *, avisar: bool) -> None:
        """Um passo da thread principal."""
        if self._parar.is_set():
            self._interromper(MOTIVO_USUARIO)
        if time.monotonic() >= self._conferir_posse_em:
            # Sem a trava, outro processo pode assumir e refazer as conversas em andamento.
            if not self._trava.vale():
                self._interromper("A conexão que garantia a posse da execução caiu.")
            self._conferir_posse_em = time.monotonic() + _INTERVALO_POSSE
        if self._cortar.is_set():
            # Repetido a cada passo: um agente pode nascer logo depois do corte anterior.
            with self._cadeado:
                agentes = list(self._agentes)
            for agente in agentes:
                with suppress(Exception):  # um que resista não protege os demais
                    agente.matar()
        try:
            aviso = self._avisos.get(timeout=_ESPERA)
        except queue.Empty:
            return
        if isinstance(aviso, threading.Thread):
            aviso.join(_ESPERA)
        elif avisar and self._ao_concluir is not None:
            self._ao_concluir(aviso)

    def _interromper(self, motivo: str) -> None:
        """Corta tudo. Só a primeira causa fica, porque as outras costumam ser efeito dela."""
        with self._cadeado:
            if not self._cortar.is_set():
                self._causa = motivo
                self._cortar.set()

    def _deve_sair(self) -> bool:
        return self._cortar.is_set() or self._pausar.is_set() or self._parar.is_set()

    def _trabalhar(self) -> None:
        # Criados nesta thread: no Linux, o processo do agente morre junto com quem o criou.
        agentes: dict[Lado, AgenteGerenciado] = {}
        try:
            while not self._deve_sair() and self._fazer_proxima(agentes):
                pass
        except TetoAtingido as erro:
            with self._cadeado:
                self._motivo_pausa = self._motivo_pausa or str(erro)
            self._pausar.set()
        except BaseException as erro:
            self._interromper(_explicar(erro))
        finally:
            for agente in agentes.values():
                try:
                    agente.fechar()
                except Exception as erro:
                    self._interromper(_explicar(erro))
            self._avisos.put(threading.current_thread())

    def _fazer_proxima(self, agentes: dict[Lado, AgenteGerenciado]) -> bool:
        """Faz uma conversa. False se não há mais o que fazer.

        Ao sair sem concluir, a tarefa fica como `rodando`; `_finalizar` a devolve.
        """
        with Session(self._motor) as sessao, sessao.begin():
            tarefa = retirar_tarefa(sessao, self._execucao_id)
        if tarefa is None:
            return False
        cenario, numero = self._preparo.cenarios[tarefa.cenario_versao_id]
        agente = agentes.get(tarefa.lado)
        if agente is None:
            agente = _criar_agente(
                *self._preparo.agentes[tarefa.lado],
                self._preparo.tempo_turno,
                self._fabrica,
                self._preparo.politica,
            )
            agentes[tarefa.lado] = agente
            with self._cadeado:
                self._agentes.append(agente)
        # Fora da conversa, onde um agente que não carrega viraria erro_agente.
        agente.iniciar()
        resultado = self._conversar(tarefa, cenario, agente)
        if resultado.encerramento == "erro_agente" and self._cortar.is_set():
            return False  # o corte pode ter causado o erro
        # Os critérios julgam o texto original; daqui em diante, só existe o mascarado.
        resultado, vereditos = proteger(cenario, resultado, avaliar(cenario, resultado))
        with Session(self._motor) as sessao, sessao.begin():
            concluir_tarefa(sessao, tarefa, resultado, vereditos)
        self._avisos.put(
            ConversaConcluida(numero, resultado, vereditos, tarefa.lado, tarefa.repeticao)
        )
        self._vigiar_cliente(resultado)
        return True

    def _vigiar_cliente(self, resultado: ResultadoConversa) -> None:
        """Para se o cliente por LLM nunca funcionou, em vez de gastar a fila inteira.

        É o caso de um endereço errado que responde 200 com outra coisa. As conversas perdidas
        ficam concluídas: assim, cada retomada avança, mesmo que a falha seja só dos cenários.
        """
        with self._cadeado:
            if resultado.turnos:
                self._cliente_falou = True
            elif resultado.encerramento == "erro_simulador":
                self._sem_fala += 1
            parar = not self._cliente_falou and self._sem_fala >= _CONVERSAS_SEM_FALA
        if parar:
            self._interromper(
                f"O cliente simulado não deu nenhuma fala válida em {_CONVERSAS_SEM_FALA} "
                f"conversas. Última falha: {resultado.erro} Se o endereço ou o modelo "
                "dele estiver errado, crie uma nova execução: a retomada usa os mesmos."
            )

    def _conversar(
        self, tarefa: TarefaRetirada, cenario: Cenario, agente: AgenteGerenciado
    ) -> ResultadoConversa:
        simulador = self._preparo.simulador
        perfis = {
            "agente": self._preparo.perfis[tarefa.lado],
            "simulador": PERFIL_ROTEIRO if simulador is None else simulador.perfil,
        }
        tabela = self._preparo.tabela
        medidor = MedidorBanco(self._motor, tarefa, perfis, tabela, self._cortar)
        return conversar(
            cenario,
            agente,
            (
                UsuarioRoteirizado(cenario, tarefa.semente)
                if simulador is None
                else simulador.criar_usuario(cenario, tarefa.semente, self._cortar)
            ),
            # Com a tentativa, um agente que guarda estado não mistura duas delas.
            conversa_id=f"{self._execucao_id}:{tarefa.id}:{tarefa.tentativa}",
            semente=tarefa.semente,
            medidor=MedidorProtegido(medidor, tabela),
            esperar=self._cortar.wait,
            verificar_cliente=simulador is not None,
        )

    def _finalizar(self) -> ResumoExecucao:
        """Grava como a execução parou, com todas as threads já terminadas."""
        try:
            return self._gravar_com_posse()
        except SQLAlchemyError:
            self._motor.dispose()  # as conexões guardadas também podem ter caído
            return self._gravar_com_posse()

    def _gravar_com_posse(self) -> ResumoExecucao:
        if self._trava.vale():
            return self._gravar_final()
        try:
            with trava_execucao(self._motor, self._execucao_id, espera=1):
                return self._gravar_final()
        except ExecucaoEmUso:
            raise ErroExecucao(
                f"A conexão que garantia a posse da execução {self._execucao_id} caiu, e outro "
                "processo a assumiu. Este parou sem alterar o estado dela. Acompanhe com "
                f"`crivo resumo {self._execucao_id}`."
            ) from None

    def _gravar_final(self) -> ResumoExecucao:
        with Session(self._motor) as sessao, sessao.begin():
            recuperar_tarefas(sessao, self._execucao_id)
            absorver_orfas(sessao, self._execucao_id)
            resumo = _resumir(sessao, self._execucao_id)
            faltam = resumo.total - resumo.concluidas
            if resumo.estado == "rodando":  # senão, já foi gravado, por aqui ou por outro processo
                if not faltam:
                    mudar_estado(sessao, self._execucao_id, "concluida")
                elif self._causa is None and self._motivo_pausa is not None:
                    mudar_estado(sessao, self._execucao_id, "pausada_por_teto", self._motivo_pausa)
                else:
                    motivo = self._causa or f"Restaram {faltam} conversas na fila."
                    mudar_estado(sessao, self._execucao_id, "interrompida", motivo)
                resumo = _resumir(sessao, self._execucao_id)
        return resumo


def _resumir(sessao: Session, execucao_id: uuid.UUID) -> ResumoExecucao:
    estado, motivo = sessao.execute(
        select(Execucao.estado, Execucao.motivo).where(Execucao.id == execucao_id)
    ).one()
    total, concluidas = sessao.execute(
        select(func.count(), func.count().filter(Tarefa.estado == "concluida")).where(
            Tarefa.execucao_id == execucao_id
        )
    ).one()
    passou = VereditoGravado.resultado == "passou"
    passaram, falharam = sessao.execute(
        select(func.count().filter(passou), func.count().filter(~passou))
        .select_from(VereditoGravado)
        .join(Conversa, Conversa.id == VereditoGravado.conversa_id)
        .where(Conversa.execucao_id == execucao_id)
    ).one()
    return ResumoExecucao(execucao_id, estado, motivo, total, concluidas, passaram, falharam)


def continuar(
    motor: Engine,
    execucao_id: uuid.UUID,
    *,
    concorrencia: int = 4,
    teto: Decimal | None = None,
    max_entrada: int | None = None,
    max_saida: int | None = None,
    ao_concluir: Callable[[ConversaConcluida], None] | None = None,
    parar: threading.Event | None = None,
    fabrica: FabricaAgente = agente_isolado,
    politica: Politica | None = None,
) -> ResumoExecucao:
    """Faz as conversas que faltam. Serve para uma execução nova e para retomar uma parada.

    `teto` e os máximos substituem os gravados; os máximos valem para os lados com modelo.
    `politica` vale para esta passagem, e não a que criou a execução; sem ela, só a própria máquina.
    `ao_concluir` roda na thread de quem chamou, na ordem em que as conversas terminam.

    Uma parada prevista volta no resumo, em `estado` e `motivo`. Lança ErroExecucao,
    ErroPrecos ou ErroConfiguracaoAgente quando a execução não pode continuar, e repassa a exceção
    de `ao_concluir` e o Ctrl+C depois de deixar tudo pronto para retomar.
    """
    _conferir_faixa("A concorrência", concorrencia, 1, CONCORRENCIA_MAXIMA)
    # Uma por thread, a da thread principal e a da trava.
    proprio = criar_motor(
        motor.url.render_as_string(hide_password=False), conexoes=concorrencia + 2
    )
    try:
        with trava_execucao(proprio, execucao_id) as trava:
            with Session(proprio) as sessao, sessao.begin():
                preparo = _preparar(
                    sessao, execucao_id, teto, max_entrada, max_saida, politica or Politica()
                )
            return _Corrida(
                proprio,
                execucao_id,
                preparo,
                trava,
                ao_concluir=ao_concluir,
                parar=parar or threading.Event(),
                fabrica=fabrica,
            ).rodar(concorrencia)
    except ExecucaoEmUso as erro:
        raise ErroExecucao(f"{erro} Acompanhe com `crivo resumo {execucao_id}`.") from erro
    finally:
        proprio.dispose()
