"""Host MCP do agente: um cliente JSON-RPC fino sobre Streamable HTTP (2026-07-28).

Cada request e autocontido. Nada de sessao: todo request leva no `_meta` a versao
do protocolo, as capabilities do cliente (elicitation em form mode, so ela) e o
`traceparent` da Task, e leva nos headers o espelho do corpo (`MCP-Protocol-Version`,
`Mcp-Method` e, em `tools/call` e `resources/read`, `Mcp-Name`).

Por que nao o `Client` de alto nivel do SDK: ele so anuncia elicitation quando
recebe um callback, anuncia `form` e `url` juntos, e com o callback responde a
elicitation sozinho. O agente precisa do contrario: declarar exatamente
`{"elicitation": {"form": {}}}` e enxergar o `input_required` cru, para devolver a
pergunta ao cliente A2A. As respostas sao validadas pelos tipos do proprio SDK
(`mcp_types`).
"""

from __future__ import annotations

import itertools
import re
import secrets
import sys
from typing import Any

import httpx
import mcp_types

PROTOCOLO = "2026-07-28"
CAPABILITIES = {"elicitation": {"form": {}}}
CLIENT_INFO = {"name": "agente-central-de-salas", "version": "1.0.0"}

_TRACEPARENT = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


def trace_id_de(traceparent: str | None) -> str | None:
    """Extrai o trace-id de um header W3C `traceparent` valido, ou None."""
    m = _TRACEPARENT.match((traceparent or "").strip().lower())
    if not m or m.group(2) == "0" * 32:
        return None
    return m.group(2)


def novo_traceparent(trace_id: str) -> str:
    """Mesmo trace-id, span-id novo: o agente e um salto a mais no trace."""
    return f"00-{trace_id}-{secrets.token_hex(8)}-01"


class ErroMCP(Exception):
    """Erro de protocolo (`error` de JSON-RPC) devolvido pelo servidor MCP."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"{message} ({code})")
        self.code = code
        self.message = message
        self.data = data


class ClienteMCP:
    def __init__(self, url: str) -> None:
        self.url = url
        self._http = httpx.AsyncClient(timeout=30)
        # Ids unicos no processo: o retry de um tools/call nunca reaproveita o id do original.
        self._ids = itertools.count(1)

    async def fechar(self) -> None:
        await self._http.aclose()

    async def _request(self, metodo: str, params: dict[str, Any], trace_id: str | None, nome: str | None = None) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOLO,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": CAPABILITIES,
        }
        if trace_id:
            meta["traceparent"] = novo_traceparent(trace_id)
        corpo = {"jsonrpc": "2.0", "id": next(self._ids), "method": metodo, "params": {**params, "_meta": meta}}
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOLO,
            "Mcp-Method": metodo,
        }
        if nome is not None:
            headers["Mcp-Name"] = nome
        print(
            f"[agente->mcp] method={metodo} id={corpo['id']}"
            + (f" name={nome}" if nome else "")
            + (" retry=sim" if "requestState" in params else "")
            + f" traceparent={meta.get('traceparent', '-')}",
            file=sys.stderr,
            flush=True,
        )
        try:
            resposta = await self._http.post(self.url, json=corpo, headers=headers)
        except httpx.HTTPError as e:
            raise ErroMCP(-32603, f"servidor MCP indisponivel em {self.url}: {type(e).__name__}") from None
        try:
            mensagem = resposta.json()
        except ValueError:
            raise ErroMCP(-32603, f"resposta nao-JSON do servidor MCP (HTTP {resposta.status_code})") from None
        if "error" in mensagem:
            erro = mensagem["error"] or {}
            raise ErroMCP(erro.get("code", -32603), erro.get("message", "erro desconhecido"), erro.get("data"))
        return mensagem.get("result") or {}

    async def listar_tools(self, trace_id: str | None) -> list[mcp_types.Tool]:
        resultado = await self._request("tools/list", {}, trace_id)
        return mcp_types.ListToolsResult.model_validate(resultado).tools

    async def ler_resource(self, uri: str, trace_id: str | None) -> str:
        resultado = await self._request("resources/read", {"uri": uri}, trace_id, nome=uri)
        conteudos = mcp_types.ReadResourceResult.model_validate(resultado).contents
        return "".join(getattr(c, "text", "") for c in conteudos)

    async def chamar_tool(
        self,
        nome: str,
        argumentos: dict[str, Any],
        trace_id: str | None,
        *,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> mcp_types.CallToolResult | mcp_types.InputRequiredResult:
        """Um `tools/call`. Devolve o resultado cru: `complete` ou `input_required`.

        No retry, `input_responses` e `request_state` vao dentro de `params`, com um
        id de JSON-RPC novo. O `request_state` e ecoado byte a byte, sem ser aberto.
        """
        params: dict[str, Any] = {"name": nome, "arguments": argumentos}
        if input_responses is not None:
            params["inputResponses"] = input_responses
        if request_state is not None:
            params["requestState"] = request_state
        resultado = await self._request("tools/call", params, trace_id, nome=nome)
        if resultado.get("resultType") == "input_required":
            return mcp_types.InputRequiredResult.model_validate(resultado)
        return mcp_types.CallToolResult.model_validate(resultado)
