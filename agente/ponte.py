"""A ponte: o AgentExecutor que costura a Task do A2A com o MRTR do MCP.

Por fora, uma Task A2A (SUBMITTED -> WORKING -> INPUT_REQUIRED | COMPLETED |
CANCELED | FAILED). Por dentro, `tools/call` no servidor MCP. Quando o servidor
responde `input_required`, a Task vai para `TASK_STATE_INPUT_REQUIRED` e o
`requestState` fica guardado aqui, ligado ao id da Task. Quando o cliente A2A
volta com `escolha=...`, o agente repete o `tools/call` original com id novo,
levando `inputResponses` (mesma chave) e o `requestState` ecoado sem modificacao.

O agente nao decide nada de dominio: conflito, politica e alternativas sao do
servidor MCP. Ele so traduz protocolo, por regra fixa, sem LLM.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from typing import Any

import mcp_types
from a2a.helpers.proto_helpers import get_message_text, new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events.event_queue_v2 import EventQueue
from a2a.server.tasks.task_updater import TaskUpdater
from a2a.types.a2a_pb2 import Message, Part, Task, TaskState

from cliente_mcp import ClienteMCP, ErroMCP, trace_id_de

TOOL_RESERVA = "reservar_sala"
RESOURCE_POLITICA = "politica://uso"

_PEDIDO = re.compile(
    r"^\s*reservar\s+sala=(?P<sala>\S+)\s+inicio=(?P<inicio>\S+)\s+fim=(?P<fim>\S+)\s+responsavel=(?P<responsavel>.+?)\s*$"
)
_ESCOLHA = re.compile(r"^\s*escolha=(?P<valor>\S+)\s*$")
FORMATO_PEDIDO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"


@dataclass
class Pausa:
    """O que o agente guarda de uma Task interrompida. Nunca sai para o cliente A2A."""

    argumentos: dict[str, str]
    chave: str  # a chave que o servidor atribuiu em inputRequests
    request_state: str  # opaco: guardado e ecoado, nunca aberto
    alternativas: list[str]  # o enum da elicitation, na ordem em que veio
    politica: str
    trace_id: str | None


def _alternativas_do_schema(pedido: Any) -> list[str]:
    """Le o enum (ou const) da propriedade `sala` do requestedSchema da elicitation."""
    if not isinstance(pedido, mcp_types.ElicitRequest):
        return []
    schema = getattr(pedido.params, "requested_schema", None) or {}
    campo = (schema.get("properties") or {}).get("sala") or {}
    if "enum" in campo:
        return [str(v) for v in campo["enum"]]
    if "const" in campo:
        return [str(campo["const"])]
    return []


def linha_de_alternativas(alternativas: list[str]) -> str:
    return "alternativas: " + ", ".join(alternativas)


def _texto(resultado: mcp_types.CallToolResult) -> str:
    return " ".join(getattr(c, "text", "") for c in resultado.content).strip()


class Publicador:
    """Transicoes da Task, por cima do `TaskUpdater` do SDK.

    O SDK so move `status.message` para o `history` na transicao seguinte, entao a
    mensagem de um estado terminal nunca chegaria ao historico. Em estado terminal a
    mensagem e publicada primeiro num status WORKING (o SDK a leva para o historico
    na transicao) e depois no proprio estado terminal, em `status.message`. A pausa
    em INPUT_REQUIRED usa uma transicao so: a pergunta entra no historico quando a
    continuacao chega.
    """

    TERMINAIS = {TaskState.TASK_STATE_COMPLETED, TaskState.TASK_STATE_FAILED, TaskState.TASK_STATE_CANCELED}

    def __init__(self, fila: EventQueue, tarefa: Task) -> None:
        self.updater = TaskUpdater(fila, tarefa.id, tarefa.context_id)
        self.task_id = tarefa.id

    def _mensagem(self, texto: str) -> Message:
        return self.updater.new_agent_message([Part(text=texto)])

    async def estado(self, estado: TaskState, texto: str | None = None) -> None:
        if texto is not None and estado in self.TERMINAIS:
            await self.updater.update_status(TaskState.TASK_STATE_WORKING, self._mensagem(texto))
        await self.updater.update_status(estado, self._mensagem(texto) if texto is not None else None)

    async def artifact(self, nome: str, texto: str) -> None:
        await self.updater.add_artifact([Part(text=texto)], name=nome)


class ExecutorDeReserva(AgentExecutor):
    def __init__(self, mcp: ClienteMCP) -> None:
        self.mcp = mcp
        # Estado das Tasks pausadas, em memoria, por id de Task.
        self.pausas: dict[str, Pausa] = {}

    # ------------------------------------------------------------------ entrada A2A

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        assert context.message is not None
        texto = get_message_text(context.message).strip()
        headers = context.call_context.state.get("headers", {}) if context.call_context else {}
        trace_id = trace_id_de(headers.get("traceparent"))

        if context.current_task is None:
            tarefa = new_task_from_user_message(context.message)
            tarefa.id, tarefa.context_id = context.task_id, context.context_id
            await event_queue.enqueue_event(tarefa)  # TASK_STATE_SUBMITTED
            pub = Publicador(event_queue, tarefa)
            await pub.estado(TaskState.TASK_STATE_WORKING)
            await self._novo_pedido(pub, texto, trace_id)
            return

        pub = Publicador(event_queue, context.current_task)
        pausa = self.pausas.get(pub.task_id)
        if context.current_task.status.state != TaskState.TASK_STATE_INPUT_REQUIRED or pausa is None:
            # O handler do SDK ja recusa Task terminal com erro; isto cobre o resto.
            await pub.estado(TaskState.TASK_STATE_FAILED, "Task sem pergunta pendente.")
            return
        await self._continuacao(pub, pausa, texto, trace_id or pausa.trace_id)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        assert context.current_task is not None
        self.pausas.pop(context.current_task.id, None)
        await Publicador(event_queue, context.current_task).estado(TaskState.TASK_STATE_CANCELED)

    # ------------------------------------------------------------------ fluxo

    async def _novo_pedido(self, pub: Publicador, texto: str, trace_id: str | None) -> None:
        m = _PEDIDO.match(texto)
        if not m:
            await pub.estado(TaskState.TASK_STATE_FAILED, f"Pedido invalido. Formato: {FORMATO_PEDIDO}")
            return
        argumentos = m.groupdict()
        try:
            # Descoberta em runtime: a tool precisa existir no tools/list do servidor.
            tools = {t.name for t in await self.mcp.listar_tools(trace_id)}
            if TOOL_RESERVA not in tools:
                await pub.estado(TaskState.TASK_STATE_FAILED, f"O servidor MCP nao oferece a tool {TOOL_RESERVA}.")
                return
            politica = self._versao_da_politica(await self.mcp.ler_resource(RESOURCE_POLITICA, trace_id))
            resultado = await self.mcp.chamar_tool(TOOL_RESERVA, argumentos, trace_id)
        except ErroMCP as e:
            await pub.estado(TaskState.TASK_STATE_FAILED, e.message)
            return
        await self._tratar_resultado(pub, resultado, argumentos, politica, trace_id)

    async def _continuacao(self, pub: Publicador, pausa: Pausa, texto: str, trace_id: str | None) -> None:
        m = _ESCOLHA.match(texto)
        valor = m.group("valor") if m else None
        if valor == "recusar":
            resposta: dict[str, Any] = {"action": "decline"}
        elif valor in pausa.alternativas:
            resposta = {"action": "accept", "content": {"sala": valor}}
        else:
            # Escolha fora do enum: a Task continua pausada, com a mesma pergunta.
            await pub.estado(TaskState.TASK_STATE_INPUT_REQUIRED, linha_de_alternativas(pausa.alternativas))
            return

        await pub.estado(TaskState.TASK_STATE_WORKING)
        try:
            # O retry: mesmo tools/call, id novo, mesma chave, requestState intacto.
            resultado = await self.mcp.chamar_tool(
                TOOL_RESERVA,
                pausa.argumentos,
                trace_id,
                input_responses={pausa.chave: resposta},
                request_state=pausa.request_state,
            )
        except ErroMCP as e:
            self.pausas.pop(pub.task_id, None)
            await pub.estado(TaskState.TASK_STATE_FAILED, e.message)
            return
        self.pausas.pop(pub.task_id, None)
        await self._tratar_resultado(pub, resultado, pausa.argumentos, pausa.politica, trace_id)

    async def _tratar_resultado(
        self,
        pub: Publicador,
        resultado: mcp_types.CallToolResult | mcp_types.InputRequiredResult,
        argumentos: dict[str, str],
        politica: str,
        trace_id: str | None,
    ) -> None:
        # input_required do MCP -> TASK_STATE_INPUT_REQUIRED do A2A.
        if isinstance(resultado, mcp_types.InputRequiredResult):
            pedidos = resultado.input_requests or {}
            if len(pedidos) != 1 or not resultado.request_state:
                await pub.estado(TaskState.TASK_STATE_FAILED, "Resposta input_required inesperada do servidor MCP.")
                return
            chave, pedido = next(iter(pedidos.items()))
            alternativas = _alternativas_do_schema(pedido)
            if not alternativas:
                await pub.estado(TaskState.TASK_STATE_FAILED, "Elicitation sem alternativas de sala.")
                return
            self.pausas[pub.task_id] = Pausa(argumentos, chave, resultado.request_state, alternativas, politica, trace_id)
            await pub.estado(TaskState.TASK_STATE_INPUT_REQUIRED, linha_de_alternativas(alternativas))
            return

        if resultado.is_error:
            # Erro de execucao da tool: a mensagem exata vai para o historico da Task.
            await pub.estado(TaskState.TASK_STATE_FAILED, _texto(resultado))
            return

        dados = resultado.structured_content or {}
        if not dados.get("reservado"):
            motivo = dados.get("motivo") or "recusado"
            await pub.estado(TaskState.TASK_STATE_CANCELED, f"Reserva nao realizada: {motivo}.")
            return

        reserva = {
            "reserva": dados.get("reserva"),
            "sala": dados.get("sala"),
            "inicio": dados.get("inicio"),
            "fim": dados.get("fim"),
            "responsavel": dados.get("responsavel"),
            "politica": politica,
        }
        await pub.artifact("reserva", json.dumps(reserva, ensure_ascii=False))
        await pub.estado(TaskState.TASK_STATE_COMPLETED, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}.")

    # ------------------------------------------------------------------ apoio

    @staticmethod
    def _versao_da_politica(texto: str) -> str:
        primeira = (texto.splitlines() or [""])[0]
        chave, _, valor = primeira.partition(":")
        if chave.strip() != "versao" or not valor.strip():
            print(f"[agente] politica sem versao na primeira linha: {primeira!r}", file=sys.stderr)
            return ""
        return valor.strip()
