"""Cases the validator does not cover: restart, tampering, expiration, server outage and races.

Starts both processes on their own ports and talks to them over HTTP only.

    python -m unittest tests/test_bridge.py -v
"""

import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mcp.server.mcpserver import AESGCMRequestStateCodec

ROOT = Path(__file__).resolve().parent.parent
MCP_PORT, AGENT_PORT = 22511, 22510
MCP = f"http://127.0.0.1:{MCP_PORT}/mcp"
AGENT_URL = f"http://127.0.0.1:{AGENT_PORT}"
SECRET = secrets.token_hex(32)
VERSION = "2026-07-28"
FORM = {"elicitation": {"form": {}}}
ACCEPT_MIRANTE = {"action": "accept", "content": {"sala": "sala-mirante"}}


def at(h: str, day: str = "2026-11-03") -> str:
    return f"{day}T{h}:00-03:00"


class Process:
    def __init__(self, script: str, port: int, **env_vars: str) -> None:
        self.port = port
        self.log = tempfile.NamedTemporaryFile("w+", suffix=".log")
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / script)], stderr=self.log, env={**os.environ, **env_vars}
        )
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)
            except urllib.error.HTTPError:
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError(f"{script} did not start: {self.stderr()}")

    def stderr(self) -> str:
        return Path(self.log.name).read_text()

    def requests(self) -> list[dict]:
        return [json.loads(line[6:]) for line in self.stderr().splitlines() if line.startswith("[mcp] {")]

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(10)


def start_mcp(secret: str = SECRET) -> Process:
    return Process("servidor-mcp/server.py", MCP_PORT, MCP_PORT=str(MCP_PORT), REQUEST_STATE_SECRET=secret)


def post(url: str, body: dict, headers: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        url, json.dumps(body).encode(), {"Content-Type": "application/json", **headers}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def mcp(method: str, params: dict, capabilities: dict = FORM, without_header: bool = False, **meta: str):
    headers = {"Accept": "application/json, text/event-stream", "Mcp-Method": method}
    if not without_header:
        headers["MCP-Protocol-Version"] = VERSION
    if target := params.get("name") or params.get("uri"):
        headers["Mcp-Name"] = target
    prefix = "io.modelcontextprotocol"
    full_meta = {f"{prefix}/protocolVersion": VERSION, f"{prefix}/clientCapabilities": capabilities, **meta}
    body = {"jsonrpc": "2.0", "id": secrets.token_hex(4), "method": method}
    return post(MCP, {**body, "params": {**params, "_meta": full_meta}}, headers)


def call_tool(tool: str, arguments: dict, **extra):
    capabilities = extra.pop("capabilities", FORM)
    return mcp("tools/call", {"name": tool, "arguments": arguments, **extra}, capabilities)


def booking(sala: str, inicio: str, fim: str, responsavel: str = "Teste") -> dict:
    return {"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}


def a2a(method: str, params: dict, **headers: str) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return post(f"{AGENT_URL}/a2a", body, {k.replace("_", "-"): v for k, v in headers.items()})[1]


def send(text: str, task: str | None = None, configuration: dict | None = None, **headers: str) -> dict:
    message = {"messageId": secrets.token_hex(4), "role": "ROLE_USER", "parts": [{"text": text}]}
    if task:
        message["taskId"] = task
    return a2a("SendMessage", {"message": message, "configuration": configuration or {}}, **headers)


def book(sala: str, inicio: str, fim: str, **extra) -> dict:
    return send(f"reservar sala={sala} inicio={inicio} fim={fim} responsavel=Teste", **extra)["result"]["task"]


def state(task: dict) -> str:
    return task["status"]["state"].removeprefix("TASK_STATE_")


def text(task: dict) -> str:
    return task["status"]["message"]["parts"][0]["text"]


class BaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mcp = start_mcp()
        self.addCleanup(lambda: self.mcp.stop())

    def restart_mcp(self, secret: str = SECRET) -> None:
        self.mcp.stop()
        self.mcp = start_mcp(secret)


class McpServerTest(BaseTest):
    GARAGE = booking("sala-garagem", at("14:00"), at("15:00"), "Marty")

    def create_conflict(self) -> tuple[str, str]:
        _, response = call_tool("reservar_sala", self.GARAGE)
        result = response["result"]
        self.assertEqual(result["resultType"], "input_required")
        return next(iter(result["inputRequests"])), result["requestState"]

    def retry(self, key: str, sealed: str, response: dict = ACCEPT_MIRANTE, arguments: dict | None = None):
        return call_tool(
            "reservar_sala", arguments or self.GARAGE, inputResponses={key: response}, requestState=sealed
        )

    def assert_rejected(self, outcome: tuple[int, dict]) -> None:
        status, response = outcome
        self.assertEqual((status, response.get("error", {}).get("code")), (400, -32602), response)

    def assert_nothing_was_booked(self) -> None:
        for sala in ("sala-fusca", "sala-mirante"):
            _, response = call_tool(
                "consultar_disponibilidade", {"sala": sala, "inicio": at("14:00"), "fim": at("15:00")}
            )
            self.assertTrue(response["result"]["structuredContent"]["livre"], sala)

    def test_state_survives_restart(self) -> None:
        key, sealed = self.create_conflict()
        self.restart_mcp()
        _, response = self.retry(key, sealed)
        self.assertEqual(response["result"]["structuredContent"]["sala"], "sala-mirante")

    def test_choice_is_honored_when_restart_cleared_the_conflict(self) -> None:
        arguments = booking("sala-porao", at("09:00"), at("10:00"))
        call_tool("reservar_sala", arguments)
        _, response = call_tool("reservar_sala", arguments)
        key, sealed = next(iter(response["result"]["inputRequests"])), response["result"]["requestState"]
        self.restart_mcp()
        _, response = self.retry(key, sealed, arguments=arguments)
        self.assertEqual(response["result"]["structuredContent"]["sala"], "sala-mirante")

    def test_changing_any_character_of_the_state_is_rejected(self) -> None:
        key, sealed = self.create_conflict()
        for position in range(len(sealed)):
            tampered = sealed[:position] + ("A" if sealed[position] != "A" else "B") + sealed[position + 1 :]
            self.assert_rejected(self.retry(key, tampered))
        self.assert_nothing_was_booked()

    def test_forged_truncated_or_foreign_key_state_is_rejected(self) -> None:
        key, sealed = self.create_conflict()
        for forged in ("", "lixo", sealed[:-1], sealed + "A", "v1.", "eyJzYWxhIjoic2FsYS1taXJhbnRlIn0"):
            self.assert_rejected(self.retry(key, forged))
        self.restart_mcp(secrets.token_hex(32))
        self.assert_rejected(self.retry(key, sealed))
        self.assert_nothing_was_booked()

    def test_state_expires_in_ten_minutes(self) -> None:
        key, sealed = self.create_conflict()
        codec = AESGCMRequestStateCodec([SECRET])
        content = json.loads(codec.unseal(sealed))
        self.assertEqual(round(content["exp"] - content["iat"]), 600)
        content["iat"] -= 601
        content["exp"] -= 601
        self.assert_rejected(self.retry(key, codec.seal(json.dumps(content).encode())))
        self.assert_nothing_was_booked()

    def test_changed_arguments_on_retry_have_no_effect(self) -> None:
        key, sealed = self.create_conflict()
        changes = {"sala": "sala-aquario", "inicio": at("13:30"), "fim": at("15:30"), "responsavel": "Biff"}
        for name, value in changes.items():
            self.assert_rejected(self.retry(key, sealed, arguments={**self.GARAGE, name: value}))
        self.assert_nothing_was_booked()

    def test_invalid_answer_on_retry_is_rejected(self) -> None:
        key, sealed = self.create_conflict()
        self.assert_rejected(self.retry(key, sealed, {"action": "accept", "content": {"sala": "sala-aquario"}}))
        self.assert_rejected(self.retry(key, sealed, {"action": "accept"}))
        self.assert_rejected(self.retry("outra_chave", sealed))
        self.assert_nothing_was_booked()

    def test_decline_and_cancel_complete_without_booking(self) -> None:
        key, sealed = self.create_conflict()
        for action, reason in (("decline", "recusado"), ("cancel", "cancelado")):
            result = self.retry(key, sealed, {"action": action})[1]["result"]
            self.assertEqual(result["resultType"], "complete")
            self.assertFalse(result.get("isError"))
            self.assertFalse(result["structuredContent"]["reservado"])
            self.assertEqual(result["structuredContent"]["motivo"], reason)
        self.assert_nothing_was_booked()

    def test_replaying_a_retry_does_not_duplicate_the_booking(self) -> None:
        key, sealed = self.create_conflict()
        self.assertEqual(self.retry(key, sealed)[1]["result"]["resultType"], "complete")
        again = self.retry(key, sealed)[1]["result"]
        self.assertEqual(again["resultType"], "input_required")
        schema = again["inputRequests"][key]["params"]["requestedSchema"]
        self.assertEqual(schema["properties"]["sala"]["enum"], ["sala-fusca"])

    def test_capability_is_read_on_every_request(self) -> None:
        self.create_conflict()
        for capabilities in ({}, {"elicitation": {"url": {}}}):
            status, response = call_tool("reservar_sala", self.GARAGE, capabilities=capabilities)
            self.assertEqual((status, response["error"]["code"]), (400, -32021))
            self.assertEqual(response["error"]["data"], {"requiredCapabilities": {"elicitation": {"form": {}}}})

    def test_request_without_meta_is_rejected_even_without_version_header(self) -> None:
        accept = {"Accept": "application/json, text/event-stream"}
        for method in ("tools/list", "initialize"):
            for headers in (accept, {**accept, "MCP-Protocol-Version": "2025-11-25"}):
                body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}
                self.assert_rejected(post(MCP, body, headers))
        status, response = mcp("tools/list", {}, without_header=True)
        self.assertEqual((status, response["error"]["code"]), (400, -32020))

    def test_at_most_three_alternatives_by_capacity_and_id(self) -> None:
        arguments = booking("sala-aquario", at("09:00"), at("10:00"))
        call_tool("reservar_sala", arguments)
        question = next(iter(call_tool("reservar_sala", arguments)[1]["result"]["inputRequests"].values()))
        self.assertEqual(
            question["params"]["requestedSchema"]["properties"]["sala"]["enum"],
            ["sala-porao", "sala-fusca", "sala-garagem"],
        )

    def test_policy_boundaries(self) -> None:
        cases = [
            ("08:00", "10:00", None),
            ("18:00", "20:00", None),
            ("10:00", "10:01", None),
            ("07:59", "09:00", "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"),
            ("19:00", "20:01", "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"),
            ("10:00", "12:01", "Duracao acima do limite: a politica permite no maximo 2 horas"),
            ("11:00", "11:00", "Intervalo invalido: fim deve ser posterior a inicio"),
        ]
        for inicio, fim, expected in cases:
            for tool, extra in (("consultar_disponibilidade", {}), ("reservar_sala", {"responsavel": "Teste"})):
                with self.subTest(inicio=inicio, fim=fim, tool=tool):
                    arguments = {"sala": "sala-mirante", "inicio": at(inicio), "fim": at(fim), **extra}
                    result = call_tool(tool, arguments)[1]["result"]
                    if expected is None:
                        self.assertFalse(result["isError"], result)
                    else:
                        self.assertTrue(result["isError"])
                        self.assertIn(expected, result["content"][0]["text"])

    def test_other_timezone_and_touching_intervals(self) -> None:
        query = {"sala": "sala-garagem", "inicio": "2026-11-03T17:30:00Z", "fim": "2026-11-03T18:00:00Z"}
        content = call_tool("consultar_disponibilidade", query)[1]["result"]["structuredContent"]
        self.assertEqual([c["id"] for c in content["conflitos"]], ["res-0001"])
        query = {"sala": "sala-garagem", "inicio": at("15:00"), "fim": at("16:00")}
        self.assertTrue(call_tool("consultar_disponibilidade", query)[1]["result"]["structuredContent"]["livre"])

    def test_invalid_date_is_a_tool_error(self) -> None:
        for value in ("amanha", "2026-11-03T14:00:00"):
            query = {"sala": "sala-garagem", "inicio": value, "fim": at("15:00")}
            result = call_tool("consultar_disponibilidade", query)[1]["result"]
            self.assertTrue(result["isError"])
            self.assertIn(f"Data invalida: {value}", result["content"][0]["text"])

    def test_log_records_the_request_and_never_the_state(self) -> None:
        key, sealed = self.create_conflict()
        self.retry(key, sealed)
        last = self.mcp.requests()[-1]
        self.assertEqual((last["method"], last["target"], last["retry"]), ("tools/call", "reservar_sala", True))
        self.assertNotIn(sealed[:40], self.mcp.stderr())


class SecretTest(unittest.TestCase):
    def test_does_not_start_without_a_secret_or_with_a_short_one(self) -> None:
        for secret in (None, "", "x" * 31):
            env_vars = {k: v for k, v in os.environ.items() if k != "REQUEST_STATE_SECRET"}
            if secret is not None:
                env_vars["REQUEST_STATE_SECRET"] = secret
            finished = subprocess.run(
                [sys.executable, str(ROOT / "servidor-mcp/server.py")],
                env=env_vars, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(finished.returncode, 0)
            self.assertIn("REQUEST_STATE_SECRET", finished.stderr)


class AgentTest(BaseTest):
    CONFLICT = ("sala-garagem", at("14:00"), at("15:00"))

    def setUp(self) -> None:
        super().setUp()
        self.agent = Process("agente/agent.py", AGENT_PORT, AGENT_PORT=str(AGENT_PORT), MCP_URL=MCP)
        self.addCleanup(self.agent.stop)

    def test_full_bridge_as_seen_in_the_server_log(self) -> None:
        trace = f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01"
        paused = book(*self.CONFLICT, traceparent=trace)
        self.assertEqual((state(paused), text(paused)), ("INPUT_REQUIRED", "alternativas: sala-fusca, sala-mirante"))
        # The continuation carries no traceparent, so the one from the Task applies.
        final = send("escolha=sala-mirante", paused["id"])["result"]["task"]
        self.assertEqual(state(final), "COMPLETED")
        self.assertEqual(a2a("GetTask", {"id": paused["id"]})["result"]["task"], final)
        artifact = json.loads(final["artifacts"][0]["parts"][0]["text"])
        self.assertEqual((artifact["sala"], artifact["politica"]), ("sala-mirante", "2026-11-01"))

        log = self.mcp.requests()
        methods = [r["method"] for r in log]
        self.assertLess(methods.index("tools/list"), methods.index("tools/call"))
        first, retry = [r for r in log if r["method"] == "tools/call"]
        self.assertNotEqual(first["id"], retry["id"])
        self.assertEqual((first["retry"], retry["retry"]), (False, True))
        self.assertEqual({r["traceparent"] for r in log}, {trace})
        self.assertTrue(all(r["capabilities"] == FORM for r in log))
        self.assertEqual(len({r["id"] for r in log}), len(log))

    def test_pause_survives_mcp_server_restart(self) -> None:
        paused = book(*self.CONFLICT)
        self.restart_mcp()
        final = send("escolha=sala-fusca", paused["id"])["result"]["task"]
        self.assertEqual(state(final), "COMPLETED")

    def test_state_rejected_by_the_server_ends_the_task(self) -> None:
        paused = book(*self.CONFLICT)
        self.restart_mcp(secrets.token_hex(32))
        final = send("escolha=sala-fusca", paused["id"])["result"]["task"]
        self.assertEqual(state(final), "FAILED")
        self.assertIn("-32602", text(final))

    def test_server_outage_fails_the_task_and_the_agent_recovers(self) -> None:
        self.mcp.stop()
        self.assertEqual(state(book(*self.CONFLICT)), "FAILED")
        self.mcp = start_mcp()
        self.assertEqual(state(book(*self.CONFLICT)), "INPUT_REQUIRED")

    def test_alternative_taken_during_the_pause_asks_again(self) -> None:
        paused = book(*self.CONFLICT)
        book("sala-fusca", *self.CONFLICT[1:])
        again = send("escolha=sala-fusca", paused["id"])["result"]["task"]
        self.assertEqual((state(again), text(again)), ("INPUT_REQUIRED", "alternativas: sala-mirante"))
        self.assertEqual(state(send("escolha=sala-mirante", paused["id"])["result"]["task"]), "COMPLETED")

    def test_simultaneous_answers_produce_a_single_retry(self) -> None:
        paused = book(*self.CONFLICT)
        with ThreadPoolExecutor(8) as executor:
            responses = list(executor.map(lambda _: send("escolha=sala-fusca", paused["id"]), range(8)))
        self.assertEqual(sum("result" in r for r in responses), 1)
        self.assertEqual({r["error"]["code"] for r in responses if "error" in r}, {-32004})
        self.assertEqual(sum(r["retry"] for r in self.mcp.requests()), 1)

    def test_invalid_choice_keeps_the_pause_without_calling_the_server(self) -> None:
        paused = book(*self.CONFLICT)
        before = len(self.mcp.requests())
        for choice in ("escolha=sala-aquario", "escolha=", "quero a fusca"):
            response = send(choice, paused["id"])["result"]["task"]
            self.assertEqual((state(response), text(response)), ("INPUT_REQUIRED", text(paused)))
        self.assertEqual(len(self.mcp.requests()), before)

    def test_decline_ends_in_canceled_for_good(self) -> None:
        paused = book(*self.CONFLICT)
        final = send("escolha=recusar", paused["id"])["result"]["task"]
        self.assertEqual((state(final), final["artifacts"]), ("CANCELED", []))
        error = send("escolha=sala-fusca", paused["id"])["error"]
        self.assertEqual((error["code"], error["data"][0]["reason"]), (-32004, "UNSUPPORTED_OPERATION"))

    def test_tool_errors_end_in_failed_with_the_message(self) -> None:
        final = book("sala-inexistente", at("14:00"), at("15:00"))
        self.assertEqual(state(final), "FAILED")
        self.assertIn("Sala inexistente: sala-inexistente", final["history"][-1]["parts"][0]["text"])
        self.assertEqual(state(send("me arruma uma sala")["result"]["task"]), "FAILED")

    def test_task_goes_through_submitted_and_working(self) -> None:
        no_wait = {"returnImmediately": True}
        task = book("sala-porao", at("09:00"), at("10:00"), configuration=no_wait)
        self.assertIn(state(task), ("SUBMITTED", "WORKING"))
        for _ in range(50):
            if state(task) == "COMPLETED":
                break
            time.sleep(0.1)
            task = a2a("GetTask", {"id": task["id"]})["result"]["task"]
        self.assertEqual(state(task), "COMPLETED")
        steps = [line.split()[-1] for line in self.agent.stderr().splitlines() if task["id"] in line]
        self.assertEqual(steps, ["TASK_STATE_SUBMITTED", "TASK_STATE_WORKING", "TASK_STATE_COMPLETED"])

    def test_a2a_jsonrpc_errors(self) -> None:
        self.assertEqual(a2a("GetTask", {"id": "task-nao-existe"})["error"]["code"], -32001)
        self.assertEqual(send("escolha=x", "task-nao-existe")["error"]["code"], -32001)
        self.assertEqual(a2a("Inexistente", {})["error"]["code"], -32601)
        self.assertEqual(a2a("SendStreamingMessage", {})["error"]["code"], -32004)
        self.assertEqual(a2a("SendMessage", {})["error"]["code"], -32602)
        self.assertEqual(a2a("GetTask", {"id": "x"}, A2A_Version="0.3")["error"]["code"], -32009)
        self.assertEqual(post(f"{AGENT_URL}/a2a", [], {})[1]["error"]["code"], -32600)


if __name__ == "__main__":
    unittest.main()
