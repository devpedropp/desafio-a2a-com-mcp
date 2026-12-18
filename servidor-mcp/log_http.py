"""Registro de cada request MCP no stderr, na borda HTTP.

Fica antes do SDK de proposito: assim ate os requests que o transporte recusa
(sem `_meta` obrigatorio, header divergente) aparecem no log com metodo, id e
traceparent.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send


def _linha(corpo: bytes, status: int | None) -> str:
    try:
        msg: Any = json.loads(corpo or b"null")
    except ValueError:
        msg = None
    mensagens = msg if isinstance(msg, list) else [msg]
    partes = []
    for m in mensagens:
        if not isinstance(m, dict):
            partes.append("corpo=<nao-json>")
            continue
        params = m.get("params") if isinstance(m.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        extra = ""
        if m.get("method") == "tools/call":
            extra = f" name={params.get('name')}"
            if "requestState" in params:
                extra += " retry=sim"
        elif m.get("method") == "resources/read":
            extra = f" uri={params.get('uri')}"
        partes.append(
            f"method={m.get('method')} id={json.dumps(m.get('id'))}{extra} "
            f"traceparent={meta.get('traceparent', '-')}"
        )
    agora = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    return f"[mcp {agora}] " + " | ".join(partes) + f" http={status}"


class LogDeRequests:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        pedacos: list[bytes] = []
        mais = True
        while mais:
            mensagem = await receive()
            if mensagem["type"] != "http.request":
                break
            pedacos.append(mensagem.get("body", b""))
            mais = mensagem.get("more_body", False)
        corpo = b"".join(pedacos)
        entregue = False

        async def receive_reposto() -> Message:
            nonlocal entregue
            if not entregue:
                entregue = True
                return {"type": "http.request", "body": corpo, "more_body": False}
            return await receive()

        status: dict[str, int | None] = {"v": None}

        async def send_espiado(mensagem: Message) -> None:
            if mensagem["type"] == "http.response.start":
                status["v"] = mensagem["status"]
                print(_linha(corpo, status["v"]), file=sys.stderr, flush=True)
            await send(mensagem)

        await self.app(scope, receive_reposto, send_espiado)
