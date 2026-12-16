"""HTTP edge of the server: logs every request and keeps the server sessionless."""

import json
import sys

from mcp.types.version import HANDSHAKE_PROTOCOL_VERSIONS
from starlette.types import ASGIApp, Message, Receive, Scope, Send

VERSION_HEADER = b"mcp-protocol-version"
SESSION_BASED_VERSIONS = {v.encode() for v in HANDSHAKE_PROTOCOL_VERSIONS}


def log_request(body: bytes) -> None:
    """Write one JSON line to stderr. `requestState` is never printed, only its presence."""
    try:
        request = json.loads(body)
        params = request.get("params") or {}
        meta = params.get("_meta") or {}
        line = {
            "method": request.get("method"),
            "id": request.get("id"),
            "traceparent": meta.get("traceparent"),
            "target": params.get("name") or params.get("uri"),
            "retry": "requestState" in params,
            "capabilities": meta.get("io.modelcontextprotocol/clientCapabilities"),
        }
    except (ValueError, RecursionError, AttributeError):
        line = {"method": None, "id": None, "error": "body is not a JSON-RPC request"}
    print("[mcp]", json.dumps(line, ensure_ascii=False), file=sys.stderr, flush=True)


class HttpEdge:
    """Wraps the SDK app, so it also sees the requests the SDK rejects before dispatching."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return

        body = bytearray()

        async def logging_receive() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    log_request(bytes(body))
            return message

        # Without the version header, or with a pre-2026 version, the SDK serves the old
        # protocol, which accepts requests with no `_meta`. An empty value routes the request
        # to the sessionless path, which rejects it with -32602 (missing `_meta`) or -32020
        # (header mismatch).
        headers = scope["headers"]
        version = next((value for name, value in headers if name == VERSION_HEADER), None)
        if version is None or version in SESSION_BASED_VERSIONS:
            headers = [h for h in headers if h[0] != VERSION_HEADER] + [(VERSION_HEADER, b"")]
        await self.app({**scope, "headers": headers}, logging_receive, send)
