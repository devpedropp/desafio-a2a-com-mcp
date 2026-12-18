"""Servidor MCP da Central de Salas (Streamable HTTP, revisao 2026-07-28).

Tres tools (listar_salas, consultar_disponibilidade, reservar_sala) e um resource
(politica://uso). O conflito de horario em reservar_sala vira MRTR: o resolver
`escolha_de_sala` devolve um `Elicit`, o SDK responde `input_required` e o
`requestState` sai selado pelo `RequestStateBoundary` (AES-256-GCM, chave de
REQUEST_STATE_SECRET). Nada fica em memoria entre o `input_required` e o retry.

    REQUEST_STATE_SECRET=... uv run python servidor-mcp/servidor.py
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

import uvicorn
from pydantic import BaseModel, Field, create_model

from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.request_state import RequestStateSecurity

from log_http import LogDeRequests

DADOS = Path(__file__).resolve().parent.parent / "dados"
SAO_PAULO = timezone(timedelta(hours=-3))
JANELA_INICIO = (8, 0)
JANELA_FIM = (20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
MAX_ALTERNATIVAS = 3
# Entre 5 e 30 minutos, como pede o enunciado.
TTL_REQUEST_STATE = 10 * 60

ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"


# --------------------------------------------------------------------------- dominio

SALAS: list[dict[str, Any]] = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))
SALAS_POR_ID = {s["id"]: s for s in SALAS}
# Persistencia em memoria: reservas criadas valem ate o processo terminar.
RESERVAS: list[dict[str, Any]] = json.loads((DADOS / "reservas.json").read_text(encoding="utf-8"))
POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
POLITICA_VERSAO = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()


def _proximo_id() -> str:
    maior = max((int(r["id"].split("-")[1]) for r in RESERVAS), default=0)
    return f"res-{maior + 1:04d}"


def _parse(valor: str) -> datetime:
    try:
        dt = datetime.fromisoformat(valor)
    except (TypeError, ValueError):
        raise ToolError(f"Data invalida: {valor}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SAO_PAULO)
    return dt.astimezone(SAO_PAULO)


def _dentro_da_janela(dt: datetime) -> bool:
    return JANELA_INICIO <= (dt.hour, dt.minute) and (dt.hour, dt.minute, dt.second) <= (*JANELA_FIM, 0)


def validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Aplica as regras de sala e de politica. Erros viram isError com a mensagem exata."""
    if sala not in SALAS_POR_ID:
        raise ToolError(f"Sala inexistente: {sala}")
    ini, fi = _parse(inicio), _parse(fim)
    if fi <= ini:
        raise ToolError(ERRO_INTERVALO)
    if not (_dentro_da_janela(ini) and _dentro_da_janela(fi)) or ini.date() != fi.date():
        raise ToolError(ERRO_JANELA)
    if fi - ini > DURACAO_MAXIMA:
        raise ToolError(ERRO_DURACAO)
    return ini, fi


def conflitos(sala: str, ini: datetime, fi: datetime) -> list[dict[str, Any]]:
    return [
        r
        for r in RESERVAS
        if r["sala"] == sala and _parse(r["inicio"]) < fi and ini < _parse(r["fim"])
    ]


def alternativas(sala: str, ini: datetime, fi: datetime) -> list[str]:
    """Salas livres no intervalo, capacidade >= a pedida, ordem (capacidade, id), no maximo 3."""
    minima = SALAS_POR_ID[sala]["capacidade"]
    candidatas = [
        s
        for s in SALAS
        if s["id"] != sala and s["capacidade"] >= minima and not conflitos(s["id"], ini, fi)
    ]
    candidatas.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in candidatas[:MAX_ALTERNATIVAS]]


# --------------------------------------------------------------------------- modelos de saida

class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


def _schema_da_escolha(opcoes: list[str]) -> type[BaseModel]:
    """Schema plano da elicitation: uma propriedade `sala` restrita as alternativas.

    Gerado por chamada porque o enum depende do intervalo. Com uma alternativa so o
    pydantic emite `const`, com duas ou mais emite `enum` (o enunciado aceita os dois).
    """
    return create_model(
        "EscolhaDeSala",
        sala=(Literal[tuple(opcoes)], Field(title="Sala", description="Sala alternativa escolhida")),
    )


# --------------------------------------------------------------------------- servidor

def _seguranca_do_request_state() -> RequestStateSecurity:
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(segredo.encode()) < 32:
        sys.exit(
            "REQUEST_STATE_SECRET ausente ou curto (minimo 32 bytes). Gere com:\n"
            '  export REQUEST_STATE_SECRET="$(python3 -c \'import secrets; print(secrets.token_hex(32))\')"'
        )
    # Sem autenticacao no desafio: o estado nao e ligado a um principal.
    return RequestStateSecurity(keys=[segredo], ttl=TTL_REQUEST_STATE, bind_principal=None)


mcp = MCPServer(
    name="central-de-salas",
    version="1.0.0",
    request_state_security=_seguranca_do_request_state(),
)


@mcp.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])


@mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    ini, fi = validar(sala, inicio, fim)
    em_conflito = [ConflitoOut(**{k: r[k] for k in ("id", "inicio", "fim", "responsavel")}) for r in conflitos(sala, ini, fi)]
    return Disponibilidade(sala=sala, livre=not em_conflito, conflitos=em_conflito)


def escolha_de_sala(sala: str, inicio: str, fim: str) -> str | Elicit[BaseModel]:
    """Resolver do MRTR: decide em qual sala a reserva cai.

    Roda antes do corpo da tool, em toda rodada. Sala livre: devolve a propria sala
    e nao ha pergunta. Conflito com alternativas: devolve um `Elicit`, e o SDK
    responde `input_required` (o servidor nao chama o cliente, ele termina a resposta
    pedindo informacao). No retry o SDK confere a resposta contra o schema e contra o
    digest da pergunta selado no `requestState`.
    """
    ini, fi = validar(sala, inicio, fim)
    if not conflitos(sala, ini, fi):
        return sala
    opcoes = alternativas(sala, ini, fi)
    if not opcoes:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    return Elicit(
        "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
        _schema_da_escolha(opcoes),
    )


@mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[ElicitationResult[BaseModel], Resolve(escolha_de_sala)],
) -> ReservaOut:
    if not isinstance(escolha, AcceptedElicitation):
        # decline ou cancel: conclui normalmente, sem reservar e sem isError.
        return ReservaOut(reservado=False, motivo="recusado")

    destino = escolha.data if isinstance(escolha.data, str) else escolha.data.sala
    ini, fi = validar(destino, inicio, fim)
    if conflitos(destino, ini, fi):
        # A sala escolhida foi ocupada entre a pergunta e o retry.
        raise ToolError(f"Sala ocupada no intervalo: {destino}")

    reserva = {"id": _proximo_id(), "sala": destino, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    RESERVAS.append(reserva)
    return ReservaOut(
        reserva=reserva["id"],
        sala=destino,
        inicio=inicio,
        fim=fim,
        responsavel=responsavel,
        politica=POLITICA_VERSAO,
    )


@mcp.resource("politica://uso", name="politica-de-uso", mime_type="text/markdown",
              description="Politica de uso das salas. A primeira linha declara a versao.")
def politica_de_uso() -> str:
    return POLITICA_TEXTO


def main() -> None:
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_PORT", "7301"))
    app = mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True, host=host)
    print(f"servidor MCP central-de-salas em http://{host}:{port}/mcp", file=sys.stderr, flush=True)
    uvicorn.run(LogDeRequests(app), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
