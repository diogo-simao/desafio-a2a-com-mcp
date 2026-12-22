"""The bridge: an MCP `input_required` becomes a paused Task, and the answer becomes a retry.

The agent translates protocol. Conflicts, policy and alternatives are up to the MCP server.
"""

import json
import re
import sys
import traceback
from typing import Any

from mcp import MCPError
from mcp.types import CallToolResult, ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult

import mcp_host
from task import CANCELED, COMPLETED, FAILED, INPUT_REQUIRED, WORKING, Pause, Task, new_id

BOOKING_TOOL = "reservar_sala"
DECLINE = "recusar"
ARTIFACT_FIELDS = ("reserva", "sala", "inicio", "fim", "responsavel")
BOOKING_FORMAT = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
BOOKING_PATTERN = re.compile(
    r"reservar sala=(?P<sala>\S+) inicio=(?P<inicio>\S+) fim=(?P<fim>\S+) responsavel=(?P<responsavel>\S.*)"
)
CHOICE_PATTERN = re.compile(r"escolha=(\S+)")


class Bridge:
    def __init__(self, mcp_url: str) -> None:
        self.mcp_url = mcp_url

    async def start(self, task: Task, text: str) -> None:
        """First step of the Task: discover the tools, read the policy and try to book."""
        task.move_to(WORKING)
        booking = BOOKING_PATTERN.fullmatch(text)
        if booking is None:
            task.move_to(FAILED, f"Pedido fora do formato: {BOOKING_FORMAT}")
            return
        await self._call_tool(task, BOOKING_TOOL, booking.groupdict())

    def accept_choice(self, task: Task, text: str) -> ElicitResult | None:
        """Translate `escolha=<value>` into the elicitation answer, or `None` if it is not valid.

        There is no `await` between reading the pause and leaving INPUT_REQUIRED, so two
        simultaneous answers to the same Task cannot produce two retries.
        """
        assert task.pause is not None
        match = CHOICE_PATTERN.fullmatch(text)
        choice = match.group(1) if match else None
        if choice == DECLINE:
            answer = ElicitResult(action="decline")
        elif choice in task.pause.options:
            answer = ElicitResult(action="accept", content={task.pause.field_name: choice})
        else:
            self._pause(task, task.pause)
            return None
        task.move_to(WORKING)
        return answer

    async def resume(self, task: Task, answer: ElicitResult) -> None:
        """Repeat the original `tools/call`, with a new id, echoing `requestState` untouched."""
        pause = task.pause
        assert pause is not None
        await self._call_tool(
            task,
            pause.tool,
            pause.arguments,
            input_responses={pause.key: answer},
            request_state=pause.request_state,
        )

    async def _call_tool(self, task: Task, tool: str, arguments: dict[str, Any], **retry: Any) -> None:
        """Run one `tools/call` and bring its outcome to the Task. No failure leaves it stuck in WORKING."""
        try:
            async with mcp_host.open_session(self.mcp_url, task.traceparent) as session:
                # MCPError is handled in here: leaving the session would wrap it in an ExceptionGroup.
                try:
                    if tool not in await mcp_host.discover_tools(session):
                        task.move_to(FAILED, f"O servidor MCP não oferece a tool {tool}")
                        return
                    if task.policy_version is None:
                        task.policy_version = await mcp_host.read_policy_version(session)
                    result = await session.call_tool(tool, arguments, allow_input_required=True, **retry)
                    self._translate(task, tool, arguments, result)
                except MCPError as error:
                    task.move_to(FAILED, f"O servidor MCP recusou o request ({error.code}): {error}")
        except Exception:
            traceback.print_exc(file=sys.stderr)
            if not task.is_terminal:
                task.move_to(FAILED, "Falha ao falar com o servidor MCP")

    def _translate(
        self, task: Task, tool: str, arguments: dict[str, Any], result: CallToolResult | InputRequiredResult
    ) -> None:
        # THE BRIDGE: an incomplete MCP result becomes an interrupted A2A Task.
        if isinstance(result, InputRequiredResult):
            self._pause(task, _read_question(tool, arguments, result))
            return

        data = result.structured_content or {}
        if result.is_error:
            task.move_to(FAILED, " ".join(block.text for block in result.content if block.type == "text"))
        elif data.get("reservado") is False:
            task.move_to(CANCELED, f"Reserva nao realizada: {data.get('motivo')}")
        else:
            booking = {name: data.get(name) for name in ARTIFACT_FIELDS} | {"politica": task.policy_version}
            task.artifacts.append(
                {
                    "artifactId": new_id("art"),
                    "name": "reserva",
                    "parts": [{"text": json.dumps(booking, ensure_ascii=False)}],
                }
            )
            task.move_to(COMPLETED, f"Reserva {booking['reserva']} confirmada na {booking['sala']}.")

    def _pause(self, task: Task, pause: Pause) -> None:
        task.pause = pause
        task.move_to(INPUT_REQUIRED, f"alternativas: {', '.join(pause.options)}")


def _read_question(tool: str, arguments: dict[str, Any], result: InputRequiredResult) -> Pause:
    """Take the key, the field and the options from the elicitation. `requestState` is not read."""
    [(key, request)] = (result.input_requests or {}).items()
    if not isinstance(request, ElicitRequest) or not isinstance(request.params, ElicitRequestFormParams):
        raise ValueError(f"This agent only answers form elicitation, got {request.method}")
    [(field_name, schema)] = request.params.requested_schema["properties"].items()
    options = schema["enum"] if "enum" in schema else [schema["const"]]
    return Pause(tool, arguments, key, field_name, options, result.request_state)
