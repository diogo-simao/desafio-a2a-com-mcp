"""The agent as an A2A server: Agent Card, `SendMessage` and `GetTask` over JSON-RPC 2.0.

    python agente/agent.py
"""

import asyncio
import json
import os
import re
import sys
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from bridge import Bridge
from task import INPUT_REQUIRED, SUBMITTED, Task

HOST = "127.0.0.1"
PORT = int(os.environ.get("AGENT_PORT", "7300"))
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
A2A_VERSION = "1.0"
TRACEPARENT_PATTERN = re.compile(r"[0-9a-f]{2}-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}")

# (JSON-RPC code, reason). Only the A2A-specific errors carry a reason.
PARSE_ERROR = (-32700, None)
INVALID_REQUEST = (-32600, None)
METHOD_NOT_FOUND = (-32601, None)
INVALID_PARAMS = (-32602, None)
TASK_NOT_FOUND = (-32001, "TASK_NOT_FOUND")
UNSUPPORTED_OPERATION = (-32004, "UNSUPPORTED_OPERATION")
CONTENT_TYPE_NOT_SUPPORTED = (-32005, "CONTENT_TYPE_NOT_SUPPORTED")
VERSION_NOT_SUPPORTED = (-32009, "VERSION_NOT_SUPPORTED")

AGENT_CARD = {
    "name": "Central de Salas",
    "description": "Reserva salas de reuniao da Hill Valley Tech.",
    "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
    "version": "1.0.0",
    "supportedInterfaces": [
        {"url": f"http://{HOST}:{PORT}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": A2A_VERSION}
    ],
    "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [
        {
            "id": "reservar-sala",
            "name": "Reservar sala",
            "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
            "tags": ["salas", "agenda"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
            "examples": [
                "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
            ],
        }
    ],
}

bridge = Bridge(MCP_URL)
tasks: dict[str, Task] = {}
running_steps: set[asyncio.Task] = set()


class A2AError(Exception):
    def __init__(self, kind: tuple[int, str | None], message: str) -> None:
        super().__init__(message)
        self.code, self.reason = kind

    def to_wire(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": str(self)}
        if self.reason:
            error_type = "type.googleapis.com/google.rpc.ErrorInfo"
            error["data"] = [{"@type": error_type, "reason": self.reason, "domain": "a2a-protocol.org"}]
        return error


def find_task(task_id: Any) -> Task:
    task = tasks.get(task_id) if isinstance(task_id, str) else None
    if task is None:
        raise A2AError(TASK_NOT_FOUND, "Task not found")
    return task


def read_history_length(params: dict[str, Any]) -> int | None:
    length = params.get("historyLength")
    if length is not None and (not isinstance(length, int) or length < 0):
        raise A2AError(INVALID_PARAMS, "historyLength must be a non-negative integer")
    return length


def read_message(params: dict[str, Any]) -> tuple[dict[str, Any], str]:
    message = params.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("messageId"), str):
        raise A2AError(INVALID_PARAMS, "params.message must be an object with a messageId")
    if message.get("role") != "ROLE_USER":
        raise A2AError(INVALID_PARAMS, "params.message.role must be ROLE_USER")
    if not all(isinstance(message.get(name, ""), str) for name in ("taskId", "contextId")):
        raise A2AError(INVALID_PARAMS, "taskId and contextId must be strings")
    parts = message.get("parts")
    if not isinstance(parts, list) or not parts:
        raise A2AError(INVALID_PARAMS, "params.message.parts must have at least one part")
    if not all(isinstance(part, dict) and isinstance(part.get("text"), str) for part in parts):
        raise A2AError(CONTENT_TYPE_NOT_SUPPORTED, "Only text parts are supported")
    return message, " ".join(part["text"] for part in parts).strip()


async def send_message(params: dict[str, Any], traceparent: str | None) -> dict[str, Any]:
    message, text = read_message(params)
    configuration = params.get("configuration") or {}
    if not isinstance(configuration, dict):
        raise A2AError(INVALID_PARAMS, "params.configuration must be an object")
    history_length = read_history_length(configuration)

    if message.get("taskId"):
        task = find_task(message["taskId"])
        if message.get("contextId") and message["contextId"] != task.context_id:
            raise A2AError(INVALID_PARAMS, "contextId does not match the Task")
        if task.state != INPUT_REQUIRED:
            raise A2AError(UNSUPPORTED_OPERATION, f"Task is in {task.state} and does not accept messages")
        task.traceparent = traceparent or task.traceparent
        task.history.append(message)
        answer = bridge.accept_choice(task, text)
        if answer is None:
            return {"task": task.to_wire(history_length)}
        step = bridge.resume(task, answer)
    else:
        task = Task(traceparent=traceparent)
        if message.get("contextId"):
            task.context_id = message["contextId"]
        tasks[task.id] = task
        task.history.append(message)
        task.move_to(SUBMITTED)
        step = bridge.start(task, text)

    # The step runs on its own so the client can ask for an immediate reply and follow it with GetTask.
    running = asyncio.create_task(step)
    running_steps.add(running)
    running.add_done_callback(running_steps.discard)
    if not configuration.get("returnImmediately"):
        await running
    return {"task": task.to_wire(history_length)}


async def get_task(params: dict[str, Any], traceparent: str | None) -> dict[str, Any]:
    return {"task": find_task(params.get("id")).to_wire(read_history_length(params))}


METHODS = {"SendMessage": send_message, "GetTask": get_task}
NOT_OFFERED = {"SendStreamingMessage", "SubscribeToTask", "GetExtendedAgentCard"}


async def dispatch(request: Request, body: Any) -> dict[str, Any]:
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
        raise A2AError(INVALID_REQUEST, "Body must be a JSON-RPC 2.0 request")
    if not isinstance(body.get("id"), str | int):
        raise A2AError(INVALID_REQUEST, "The request must have an id")
    # The spec assumes 0.3 when the header is missing, but the challenge examples do not send it.
    version = request.headers.get("a2a-version")
    if version and version != A2A_VERSION:
        raise A2AError(VERSION_NOT_SUPPORTED, f"Only A2A {A2A_VERSION} is supported")
    if body["method"] in NOT_OFFERED:
        raise A2AError(UNSUPPORTED_OPERATION, f"{body['method']} is not offered by this agent")
    method = METHODS.get(body["method"])
    if method is None:
        raise A2AError(METHOD_NOT_FOUND, "Method not found")
    params = body.get("params")
    if not isinstance(params, dict):
        raise A2AError(INVALID_PARAMS, "params must be an object")
    traceparent = request.headers.get("traceparent", "")
    return await method(params, traceparent if TRACEPARENT_PATTERN.fullmatch(traceparent) else None)


async def a2a_endpoint(request: Request) -> JSONResponse:
    body: Any = None
    try:
        try:
            body = json.loads(await request.body())
        except ValueError:
            raise A2AError(PARSE_ERROR, "Body is not valid JSON") from None
        outcome = {"result": await dispatch(request, body)}
    except A2AError as error:
        outcome = {"error": error.to_wire()}
    request_id = body.get("id") if isinstance(body, dict) else None
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, **outcome})


async def agent_card_endpoint(request: Request) -> JSONResponse:
    return JSONResponse(AGENT_CARD)


app = Starlette(
    routes=[
        Route("/.well-known/agent-card.json", agent_card_endpoint, methods=["GET"]),
        Route("/a2a", a2a_endpoint, methods=["POST"]),
    ]
)

if __name__ == "__main__":
    print(f"[a2a] agent listening on http://{HOST}:{PORT}/a2a, MCP server at {MCP_URL}", file=sys.stderr, flush=True)
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
