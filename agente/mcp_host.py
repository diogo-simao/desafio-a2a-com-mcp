"""The agent as an MCP host: one client session per step of a Task."""

import secrets
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.dispatcher import CallOptions
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp.types import Implementation, TextResourceContents

CLIENT_INFO = Implementation(name="agente-central-de-salas", version="1.0.0")
CAPABILITIES = {"elicitation": {"form": {}}}
POLICY_URI = "politica://uso"
TIMEOUT_SECONDS = 30


class TaskDispatcher(JSONRPCDispatcher):
    """Last stop before the wire for every MCP request of a Task.

    It does three things the SDK client does not: carries the `traceparent` received over
    A2A, declares form elicitation only (the SDK would also declare `url`, which this agent
    cannot handle) and uses ids that never repeat, not even across sessions.
    """

    def __init__(self, read_stream: Any, write_stream: Any, traceparent: str | None) -> None:
        super().__init__(read_stream, write_stream)
        self._traceparent = traceparent

    async def send_raw_request(
        self, method: str, params: Mapping[str, Any] | None, opts: CallOptions | None = None, **internal: Any
    ) -> dict[str, Any]:
        params = dict(params or {})
        meta = {**params.get("_meta", {}), "io.modelcontextprotocol/clientCapabilities": CAPABILITIES}
        if self._traceparent:
            meta["traceparent"] = self._traceparent
        params["_meta"] = meta
        opts = {**(opts or {}), "request_id": f"req-{secrets.token_hex(6)}"}
        return await super().send_raw_request(method, params, opts, **internal)


@asynccontextmanager
async def open_session(url: str, traceparent: str | None) -> AsyncIterator[ClientSession]:
    """Connect to the MCP server.

    No elicitation callback on purpose: with one, the SDK would answer the question by itself
    and the Task would never pause. The session lasts one step of the Task because the SDK
    transport shuts down when a POST fails, so a server outage does not take the agent down.
    """
    async with streamable_http_client(url) as (read_stream, write_stream):
        dispatcher = TaskDispatcher(read_stream, write_stream, traceparent)
        async with ClientSession(
            dispatcher=dispatcher, client_info=CLIENT_INFO, read_timeout_seconds=TIMEOUT_SECONDS
        ) as session:
            await session.discover()
            yield session


async def discover_tools(session: ClientSession) -> set[str]:
    """Names of the tools the server offers right now."""
    return {tool.name for tool in (await session.list_tools()).tools}


async def read_policy_version(session: ClientSession) -> str:
    """Version declared on the first line of the policy resource."""
    content = (await session.read_resource(POLICY_URI)).contents[0]
    if not isinstance(content, TextResourceContents) or not content.text.startswith("versao:"):
        raise ValueError(f"{POLICY_URI} does not declare its version on the first line")
    return content.text.splitlines()[0].removeprefix("versao:").strip()
