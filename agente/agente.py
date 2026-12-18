"""Agente Central de Salas: servidor A2A v1.0 por fora, host MCP por dentro.

    uv run python agente/agente.py

Agent Card em /.well-known/agent-card.json, endpoint JSON-RPC em /a2a
(`SendMessage` e `GetTask`). Fala com o servidor MCP em MCP_URL por HTTP.
"""

from __future__ import annotations

import contextlib
import os
import sys

import uvicorn
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import DefaultServerCallContextBuilder, create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types.a2a_pb2 import AgentCapabilities, AgentCard, AgentInterface, AgentProvider, AgentSkill
from a2a.utils import constants
from starlette.applications import Starlette

from cliente_mcp import ClienteMCP
from ponte import ExecutorDeReserva

HOST = os.environ.get("AGENTE_HOST", "127.0.0.1")
PORTA = int(os.environ.get("AGENTE_PORT", "7300"))
URL_PUBLICA = os.environ.get("AGENTE_URL", f"http://{HOST}:{PORTA}")
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
VERSAO_A2A = "1.0"


def agent_card() -> AgentCard:
    return AgentCard(
        name="Central de Salas",
        description="Reserva salas de reuniao da Hill Valley Tech.",
        provider=AgentProvider(organization="Hill Valley Tech", url="https://hillvalley.example"),
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(url=f"{URL_PUBLICA}/a2a", protocol_binding="JSONRPC", protocol_version=VERSAO_A2A)
        ],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False, extended_agent_card=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(
                id="reservar-sala",
                name="Reservar sala",
                description="Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
                tags=["salas", "agenda"],
                input_modes=["text/plain"],
                output_modes=["text/plain"],
                examples=[
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                    "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            )
        ],
    )


class ContextoV1(DefaultServerCallContextBuilder):
    """Este endpoint so fala A2A 1.0.

    O a2a-sdk le a versao do header `A2A-Version` e, quando ele falta, assume 0.3
    e recusa os metodos da v1.0. O card declara 1.0 como unica interface, entao um
    request sem o header e tratado como 1.0; um header explicito continua valendo.
    """

    def build(self, request):
        contexto = super().build(request)
        headers = contexto.state.setdefault("headers", {})
        if not (headers.get(constants.VERSION_HEADER) or headers.get(constants.VERSION_HEADER.lower())):
            headers[constants.VERSION_HEADER.lower()] = VERSAO_A2A
        return contexto


def criar_app() -> Starlette:
    card = agent_card()
    mcp = ClienteMCP(MCP_URL)
    handler = DefaultRequestHandler(
        agent_executor=ExecutorDeReserva(mcp),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )

    @contextlib.asynccontextmanager
    async def ciclo_de_vida(_app):
        yield
        await mcp.fechar()

    rotas = create_agent_card_routes(card) + create_jsonrpc_routes(handler, "/a2a", context_builder=ContextoV1())
    return Starlette(routes=rotas, lifespan=ciclo_de_vida)


def main() -> None:
    print(f"agente A2A em {URL_PUBLICA}/a2a (card em {URL_PUBLICA}/.well-known/agent-card.json), MCP em {MCP_URL}",
          file=sys.stderr, flush=True)
    uvicorn.run(criar_app(), host=HOST, port=PORTA, log_level="warning")


if __name__ == "__main__":
    main()
