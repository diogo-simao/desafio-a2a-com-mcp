"""Room rules: what exists, what can be booked and what conflicts.

Rule violations are `ToolError`s, which the SDK returns as `isError: true` carrying the
exact messages of the contract. Bookings live in memory and reset on every restart.
"""

import json
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

DATA_DIR = Path(__file__).resolve().parent.parent / "dados"
SAO_PAULO = timezone(timedelta(hours=-3))
OPENING, CLOSING = time(8), time(20)
MAX_DURATION = timedelta(hours=2)
MAX_ALTERNATIVES = 3

USAGE_POLICY = (DATA_DIR / "politica-de-uso.md").read_text(encoding="utf-8")
POLICY_VERSION = USAGE_POLICY.splitlines()[0].removeprefix("versao:").strip()


@dataclass(frozen=True)
class Booking:
    """Field names follow `dados/reservas.json`."""

    id: str
    sala: str
    inicio: str
    fim: str
    responsavel: str


ROOMS: dict[str, dict] = {r["id"]: r for r in json.loads((DATA_DIR / "salas.json").read_text(encoding="utf-8"))}
_bookings = [Booking(**b) for b in json.loads((DATA_DIR / "reservas.json").read_text(encoding="utf-8"))]


def _parse_instant(value: str) -> datetime:
    try:
        # Python 3.10 does not accept the Z suffix in fromisoformat.
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        instant = None
    if instant is None or instant.tzinfo is None:
        raise ToolError(f"Data invalida: {value} (use ISO 8601 com fuso, como 2026-11-03T14:00:00-03:00)")
    return instant.astimezone(SAO_PAULO)


def validate(room: str, start: str, end: str) -> None:
    """Apply the rules shared by the availability query and the booking."""
    if room not in ROOMS:
        raise ToolError(f"Sala inexistente: {room}")
    starts_at, ends_at = _parse_instant(start), _parse_instant(end)
    if not all(OPENING <= instant.time() <= CLOSING for instant in (starts_at, ends_at)):
        raise ToolError("Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00")
    if ends_at - starts_at > MAX_DURATION:
        raise ToolError("Duracao acima do limite: a politica permite no maximo 2 horas")
    if ends_at <= starts_at:
        raise ToolError("Intervalo invalido: fim deve ser posterior a inicio")


def find_conflicts(room: str, start: str, end: str) -> list[dict]:
    """Bookings of the room that overlap the interval. Touching edges do not conflict."""
    starts_at, ends_at = _parse_instant(start), _parse_instant(end)
    return [
        asdict(b)
        for b in _bookings
        if b.sala == room and _parse_instant(b.inicio) < ends_at and starts_at < _parse_instant(b.fim)
    ]


def find_alternatives(room: str, start: str, end: str) -> list[str]:
    """Free rooms at least as large as the requested one, smallest first, then by id."""
    candidates = [
        r
        for r in ROOMS.values()
        if r["id"] != room
        and r["capacidade"] >= ROOMS[room]["capacidade"]
        and not find_conflicts(r["id"], start, end)
    ]
    candidates.sort(key=lambda r: (r["capacidade"], r["id"]))
    return [r["id"] for r in candidates[:MAX_ALTERNATIVES]]


def create_booking(room: str, start: str, end: str, owner: str) -> Booking:
    booking = Booking(f"res-{len(_bookings) + 1:04d}", room, start, end, owner)
    _bookings.append(booking)
    return booking
