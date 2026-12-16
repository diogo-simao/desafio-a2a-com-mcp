"""MCP server for the meeting rooms: three tools, one resource and the booking MRTR cycle.

    REQUEST_STATE_SECRET=... python servidor-mcp/server.py
"""

import os
import sys

import uvicorn
from mcp import MCPError
from mcp.server.mcpserver import Context, MCPServer, RequestStateSecurity
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import (
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    InputRequiredResult,
)
from pydantic import BaseModel

import domain
from http_edge import HttpEdge

HOST = "127.0.0.1"
PORT = int(os.environ.get("MCP_PORT", "7301"))
STATE_TTL_SECONDS = 10 * 60
QUESTION_KEY = "escolha_de_sala"


def read_secret() -> str:
    secret = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(secret.encode()) < 32:
        sys.exit(
            "REQUEST_STATE_SECRET must be set and have at least 32 bytes. Generate one with:\n"
            '  python3 -c "import secrets; print(secrets.token_hex(32))"'
        )
    return secret


# The SDK seals `requestState` on the way out and verifies it on the way in (AES-256-GCM).
# The key comes from the environment, not from the process, so the state outlives a restart.
mcp = MCPServer(
    "central-de-salas",
    version="1.0.0",
    log_level="WARNING",
    request_state_security=RequestStateSecurity(keys=[read_secret()], ttl=STATE_TTL_SECONDS),
)


# These models are the wire contract: their names and fields show up in `tools/list` and in
# `structuredContent`, so they stay in Portuguese, as in exemplos/wire.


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


class BookingRequest(BaseModel):
    room: str
    start: str
    end: str
    owner: str


class QuestionState(BaseModel):
    """Everything needed to finish the booking later. This is what travels in `requestState`."""

    request: BookingRequest
    alternatives: list[str]


@mcp.resource("politica://uso", name="politica-de-uso", mime_type="text/markdown")
def usage_policy() -> str:
    """Politica de uso das salas."""
    return domain.USAGE_POLICY


@mcp.tool(description="Lista todas as salas com capacidade e recursos.")
async def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**room) for room in domain.ROOMS.values()])


@mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
async def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    domain.validate(sala, inicio, fim)
    conflicts = [ConflitoOut(**c) for c in domain.find_conflicts(sala, inicio, fim)]
    return Disponibilidade(sala=sala, livre=not conflicts, conflitos=conflicts)


@mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
async def reservar_sala(
    sala: str, inicio: str, fim: str, responsavel: str, ctx: Context
) -> ReservaOut | InputRequiredResult:
    if ctx.request_state is not None:
        return _resume(ctx)
    domain.validate(sala, inicio, fim)
    request = BookingRequest(room=sala, start=inicio, end=fim, owner=responsavel)
    return _book_or_ask(request, sala, ctx)


def _resume(ctx: Context) -> ReservaOut | InputRequiredResult:
    """Finish a paused booking using only what came sealed in `requestState`.

    By now the SDK has already checked integrity, expiration and that this is the same call
    that minted the state. The arguments sent again by the client are not used.
    """
    state = QuestionState.model_validate_json(ctx.request_state)
    answer = (ctx.input_responses or {}).get(QUESTION_KEY)
    if not isinstance(answer, ElicitResult):
        raise MCPError(INVALID_PARAMS, f"inputResponses has no answer for {QUESTION_KEY!r}")
    if answer.action != "accept":
        return ReservaOut(reservado=False, motivo="recusado" if answer.action == "decline" else "cancelado")
    choice = (answer.content or {}).get("sala")
    if choice not in state.alternatives:
        raise MCPError(INVALID_PARAMS, "The chosen room is not one of the offered alternatives")
    return _book_or_ask(state.request, choice, ctx)


def _book_or_ask(request: BookingRequest, room: str, ctx: Context) -> ReservaOut | InputRequiredResult:
    """Book `room` if it is free. Otherwise end the response asking for another choice."""
    if not domain.find_conflicts(room, request.start, request.end):
        booking = domain.create_booking(room, request.start, request.end, request.owner)
        return ReservaOut(
            reserva=booking.id,
            sala=booking.sala,
            inicio=booking.inicio,
            fim=booking.fim,
            responsavel=booking.responsavel,
            politica=domain.POLICY_VERSION,
        )

    alternatives = domain.find_alternatives(request.room, request.start, request.end)
    if not alternatives:
        raise ToolError("Sem alternativas disponiveis no intervalo")
    _require_form_elicitation(ctx)
    question = ElicitRequestFormParams(
        message="A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
        requested_schema={
            "type": "object",
            "properties": {
                "sala": {
                    "type": "string",
                    "title": "Sala",
                    "description": "Sala alternativa escolhida",
                    "enum": alternatives,
                }
            },
            "required": ["sala"],
        },
    )
    return InputRequiredResult(
        input_requests={QUESTION_KEY: ElicitRequest(params=question)},
        request_state=QuestionState(request=request, alternatives=alternatives).model_dump_json(),
    )


def _require_form_elicitation(ctx: Context) -> None:
    """Reject with -32021 a client that did not declare form mode in this very request.

    A bare `elicitation: {}` counts as form mode, the only shape before modes existed.
    """
    elicitation = ctx.client_capabilities.elicitation if ctx.client_capabilities else None
    if elicitation is None or (elicitation.form is None and elicitation.url is not None):
        raise MCPError(
            MISSING_REQUIRED_CLIENT_CAPABILITY,
            "Client did not declare the form elicitation capability",
            {"requiredCapabilities": {"elicitation": {"form": {}}}},
        )


if __name__ == "__main__":
    app = HttpEdge(mcp.streamable_http_app(json_response=True, stateless_http=True, host=HOST))
    print(f"[mcp] server listening on http://{HOST}:{PORT}/mcp", file=sys.stderr, flush=True)
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
