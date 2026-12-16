"""The A2A Task: identity, state, history and product."""

import secrets
import sys
from dataclasses import dataclass, field
from typing import Any

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
CANCELED = "TASK_STATE_CANCELED"
FAILED = "TASK_STATE_FAILED"
TERMINAL_STATES = {COMPLETED, CANCELED, FAILED}


def new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(6)}"


@dataclass(frozen=True)
class Pause:
    """What it takes to repeat the `tools/call` once the client answers."""

    tool: str
    arguments: dict[str, Any]
    key: str
    field_name: str
    options: list[str]
    request_state: str | None = field(repr=False)  # opaque: store and echo, never open


@dataclass
class Task:
    context_id: str = field(default_factory=lambda: new_id("ctx"))
    traceparent: str | None = None
    id: str = field(default_factory=lambda: new_id("task"))
    state: str = ""
    message: dict[str, Any] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    policy_version: str | None = None
    pause: Pause | None = None

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def move_to(self, state: str, text: str | None = None) -> None:
        if self.is_terminal:
            raise RuntimeError(f"{self.id} already ended in {self.state}")
        print(f"[a2a] {self.id} {self.state or 'new'} -> {state}", file=sys.stderr, flush=True)
        self.state = state
        self.message = None
        if text is not None:
            self.message = {
                "messageId": new_id("msg"),
                "role": "ROLE_AGENT",
                "parts": [{"text": text}],
                "taskId": self.id,
                "contextId": self.context_id,
            }
            self.history.append(self.message)
        if self.is_terminal:
            self.pause = None

    def to_wire(self, history_length: int | None = None) -> dict[str, Any]:
        """The Task as the A2A client sees it. The pause, with its `requestState`, stays out."""
        status: dict[str, Any] = {"state": self.state}
        if self.message:
            status["message"] = self.message
        task = {"id": self.id, "contextId": self.context_id, "status": status}
        if history_length is None:
            task["history"] = list(self.history)
        elif history_length > 0:
            task["history"] = self.history[-history_length:]
        return {**task, "artifacts": list(self.artifacts)}
