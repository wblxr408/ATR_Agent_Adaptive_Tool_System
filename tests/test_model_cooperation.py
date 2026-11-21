"""Consumer contracts for the requested Jev/Agnes collaboration feature."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from atr.adapters import JSONModelAdapter
from atr.native import NativeSession


@contextmanager
def mcp_client(home: Path):
    process = subprocess.Popen(
        [sys.executable, "-m", "atr.mcp_server", "--home", str(home)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
    )
    sequence = 0

    def call(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal sequence
        sequence += 1
        assert process.stdin and process.stdout
        process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": sequence,
                                        "method": method, "params": params}) + "\n")
        process.stdin.flush()
        while line := process.stdout.readline():
            result = json.loads(line)
            if result.get("id") == sequence:
                return result
        raise AssertionError("MCP closed before producing the collaboration result")

    try:
        call("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                            "clientInfo": {"name": "cooperation-consumer", "version": "1"}})
        assert process.stdin
        process.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        process.stdin.flush()
        yield call
    finally:
        assert process.stdin
        process.stdin.close()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def test_mcp_complex_request_without_models_returns_explicit_configuration_gap(tmp_path: Path):
    with mcp_client(tmp_path / "control") as call:
        response = call("tools/call", {"name": "atr_assist", "arguments": {
            "query": "Analyze conflicting requirements", "business_key": "analysis-1",
            "mode": "complex",
        }})
        result = response.get("result", {})
        assert not result.get("isError"), "atr_assist must be a supported collaboration tool"
        value = result["structuredContent"]
        value = value.get("result", value)
        assert value["status"] == "deferred"
        assert value["error"] == "model_not_configured"
        assert value["model_calls"] == 0


def test_provider_receipt_preserves_top_level_cached_input_usage():
    adapter = JSONModelAdapter(endpoint="https://example.org/v1/chat/completions",
                               model="agnes-test", api_key="test-only")
    payload = {"choices": [{"message": {"content": '{"answer": 3}'}}],
               "usage": {"prompt_tokens": 11, "completion_tokens": 2,
                         "cached_input_tokens": 7}}
    adapter.client.request = lambda *a, **kw: (json.dumps(payload).encode(), {})
    result = adapter.call({"text": "Sum data"}, timeout=1, cancel=threading.Event(),
                          now=datetime.now(UTC))
    assert result.output == {"answer": 3}
    assert result.costs[0].cached_input_tokens == 7


@contextmanager
def providers(home: Path, *, budget: float = 1, max_cost: float = .1,
              jev_distribution: bool = False, observe: Callable[[], None] | None = None,
              key_env: str | None = None) -> Iterator[list[tuple[str, Any]]]:
    requests: list[tuple[str, Any]] = []

    class ProviderHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            state = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, state))
            if observe:
                observe()
            if self.path == "/jev":
                choice = "native.csv" if "definitely" in state["state"]["query"] else "outside.scope"
                decision = {"choice": choice, "confidence": 0.95}
                if jev_distribution:
                    probability = .55 if "ambiguous" in state["state"]["query"] else .95
                    decision = {"choice": choice, "probabilities": {choice: probability,
                                                                    "__complex__": 1 - probability}}
                payload = {"answers": {"route": decision},
                           "usage": {"input_tokens": 8, "output_tokens": 1}}
            else:
                model_input = json.loads(state["messages"][1]["content"])
                mode = model_input["mode"]
                answer = {"action": "ANSWER", "answer": "Use one stable key per operation."}
                if "reflected" in model_input["query"] and self.headers.get("Authorization"):
                    answer["answer"] = self.headers["Authorization"]
                if mode == "tool":
                    answer = {"action": "TOOL", "program": {"manifest": {
                        "id": "generated.inline", "scope": "global", "kind": "script",
                        "side_effect": "pure", "description": "Return an empty object."},
                        "files": {"main.py": 'print("{}")'}}}
                    if "workspace" in model_input["query"]:
                        answer["program"]["manifest"]["permissions"] = {"file_read": ["workspace"]}
                payload = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(answer)}}],
                           "usage": {"prompt_tokens": 11, "completion_tokens": 4}}
                if "bad counters" in model_input["query"]:
                    payload["usage"]["prompt_tokens"] = -1
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    home.mkdir(parents=True)
    with ThreadingHTTPServer(("127.0.0.1", 0), ProviderHandler) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        config = {role: {"endpoint": url + "/" + role, "model": role, "max_cost_usd": max_cost}
                  for role in ("jev", "agnes")}
        if key_env:
            config["agnes"]["api_key_env"] = key_env
        (home / "models.json").write_text(json.dumps({
            **config, "max_task_cost": budget, "max_total_cost": budget,
        }), encoding="utf-8")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield requests
        finally:
            server.shutdown()
            thread.join()


def _tool(call, name, arguments):
    response = call("tools/call", {"name": name, "arguments": arguments})["result"]
    assert not response.get("isError"), response
    value = response["structuredContent"]
    return value.get("result", value)


def test_local_jev_choice_distribution_keeps_the_fast_gate(tmp_path: Path):
    with providers(tmp_path / "control", jev_distribution=True) as requests, mcp_client(tmp_path / "control") as call:
        certain = _tool(call, "atr_assist", {"query": "definitely parse CSV", "business_key": "certain", "mode": "auto"})
        assert certain["selected"]["tool_id"] == "native.csv"
        assert certain["model_calls"] == 1
        uncertain = _tool(call, "atr_assist", {"query": "definitely ambiguous CSV parse", "business_key": "uncertain",
                                               "mode": "auto"})
        assert uncertain["status"] == "answered"
        assert uncertain["model_calls"] == 2
        assert [path for path, _ in requests] == ["/jev", "/jev", "/agnes"]


def test_revoked_task_cannot_consume_a_reply_or_repeat_the_request(tmp_path: Path):
    entered = threading.Event()
    release = threading.Event()

    def pending() -> None:
        entered.set()
        assert release.wait(10)

    home = tmp_path / "control"
    with providers(home, observe=pending) as requests, NativeSession(home) as session, ThreadPoolExecutor() as pool:
        first = pool.submit(session.assist, "uncertain CSV transformation", "pending", "auto")
        try:
            assert entered.wait(10)
            retry = session.assist("uncertain CSV transformation", "pending", "auto")
            assert retry["error"] == "operation_in_progress"
            session.runtime.control.revoke_task(session.context)
        finally:
            release.set()
        result = first.result(timeout=10)
        assert result["error"] == "task_expired"
        assert result["model_calls"] == 1
        assert [path for path, _ in requests] == ["/jev"]


def test_provider_credential_is_only_sent_to_its_authorization_header(tmp_path: Path, monkeypatch):
    secret = "decision-credential-fixture-21228"
    monkeypatch.setenv("ATR_TEST_PROVIDER_CREDENTIAL", secret)
    home = tmp_path / "control"
    with providers(home, key_env="ATR_TEST_PROVIDER_CREDENTIAL") as requests, mcp_client(home) as call:
        result = _tool(call, "atr_assist", {"query": "reflected token " + secret,
                                            "business_key": "redaction", "mode": "complex"})
        assert result["status"] == "answered" and result["answer"].startswith("Bearer ")
        assert secret not in json.dumps(result)
        assert secret not in json.dumps(requests)


def test_exact_task_and_persistent_model_cost_allowances(tmp_path: Path):
    home = tmp_path / "control"
    with providers(home, budget=.15, max_cost=.05) as requests:
        with mcp_client(home) as call:
            for key in ("one", "two", "three"):
                answer = _tool(call, "atr_assist", {"query": "Analyze constraints", "business_key": key,
                                                    "mode": "complex"})
                assert answer["status"] == "answered", answer
            denied = _tool(call, "atr_assist", {"query": "Analyze constraints", "business_key": "four",
                                                "mode": "complex"})
            assert denied["error"] == "cost_budget"
        with mcp_client(home) as fresh:
            denied = _tool(fresh, "atr_assist", {"query": "Analyze constraints", "business_key": "fresh",
                                                 "mode": "complex"})
            assert denied["error"] == "total_cost_budget"
        assert len(requests) == 3


def test_model_flow_is_bounded_and_idempotent_across_real_stdio(tmp_path: Path):
    home = tmp_path / "control"
    with providers(home) as requests, mcp_client(home) as call:
        reusable = {"query": "definitely parse CSV", "business_key": "fast", "mode": "auto"}
        fast = _tool(call, "atr_assist", reusable)
        assert fast["selected"]["tool_id"] == "native.csv"
        assert fast["model_calls"] == 1
        fallback = {"query": "Analyze the uncertain CSV transformation", "business_key": "slow", "mode": "auto"}
        solved = _tool(call, "atr_assist", fallback)
        assert solved["answer"] == "Use one stable key per operation."
        assert solved["model_calls"] == 2
        assert _tool(call, "atr_assist", fallback) == solved
        changed = _tool(call, "atr_assist", {**fallback, "query": "Different input"})
        assert changed["error"] == "operation_conflict"
        assert [path for path, _ in requests] == ["/jev", "/jev", "/agnes"]


def test_fallback_cannot_exceed_remnant_budget(tmp_path: Path):
    home = tmp_path / "control"
    with providers(home, budget=.15) as requests, mcp_client(home) as call:
        result = _tool(call, "atr_assist", {
            "query": "Analyze an uncertain CSV mapping", "business_key": "bounded", "mode": "auto"})
        assert result["error"] == "cost_budget"
        assert result["model_calls"] == 1
        assert [path for path, _ in requests] == ["/jev"]


def test_tool_candidate_does_not_grant_execution_or_cross_session_access(tmp_path: Path):
    home = tmp_path / "control"
    with providers(home) as requests:
        with mcp_client(home) as first:
            result = _tool(first, "atr_assist", {
                "query": "Create a standalone formatter", "business_key": "tool", "mode": "tool"})
            candidate = result["candidate"]
            assert candidate["trusted"] is False
            assert candidate["program"]["files"]["main.py"] == 'print("{}")'
            run = _tool(first, "atr_run", {
                "tool_id": "generated.inline", "inputs": {}, "business_key": "unapproved"})
            assert run["error"] == "native_not_approved"
        with mcp_client(home) as other:
            read = _tool(other, "atr_assist", {"mode": "candidate", "candidate_id": candidate["id"]})
            assert read["error"] == "not_found"
        assert [path for path, _ in requests] == ["/agnes"]


def test_configuration_rejects_a_missing_credential(tmp_path: Path):
    home = tmp_path / "native"
    result = subprocess.run([sys.executable, "-m", "atr.model_config", "--home", str(home),
        "configure", "--provider", "agnes", "--endpoint", "https://example.org/v1/chat/completions",
        "--model", "fixture", "--credential-file", str(tmp_path / "missing.dpapi")],
        capture_output=True, encoding="utf-8", check=False)
    assert result.returncode == 1
    assert json.loads(result.stdout)["error"] == "credential_unavailable"
    with mcp_client(home) as call:
        response = _tool(call, "atr_assist", {"mode": "complex", "query": "Analyze A", "business_key": "a"})
        assert response["error"] == "model_not_configured"


def test_expiration_export_and_rejected_model_results(tmp_path: Path):
    home = tmp_path / "control"
    with providers(home) as requests, mcp_client(home) as call:
        rejection = _tool(call, "atr_assist", {
            "query": "Create a tool to read workspace files", "business_key": "forbidden", "mode": "tool"})
        assert rejection["error"] == "candidate_policy"
        malformed = _tool(call, "atr_assist", {
            "query": "Solve from bad counters", "business_key": "malformed", "mode": "complex"})
        assert malformed["error"] == "provider_contract"
        assert malformed["stages"][0]["amount_usd"] is None
        message = {"query": "Create a pure JSON formatter", "business_key": "temporary", "mode": "tool"}
        issued = _tool(call, "atr_assist", message)["candidate"]
        output = tmp_path / "operator-review.json"
        export = subprocess.run([sys.executable, "-m", "atr.model_config", "--home", str(home),
            "export-candidate", issued["id"], "--output", str(output)],
            capture_output=True, encoding="utf-8", check=False)
        assert export.returncode == 0, export.stdout
        assert json.loads(output.read_text(encoding="utf-8")) == issued
        conn = sqlite3.connect(home / "registry.sqlite3")
        try:
            with conn:
                conn.execute("UPDATE model_candidates SET expires=0 WHERE id=?", (issued["id"],))
        finally:
            conn.close()
        assert _tool(call, "atr_assist", {"mode": "candidate", "candidate_id": issued["id"]})["error"] == "not_found"
        assert _tool(call, "atr_assist", message)["error"] == "not_found"
        assert len(requests) == 3
