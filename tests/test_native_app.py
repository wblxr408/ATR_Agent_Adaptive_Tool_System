"""Drive the desktop client through a simulated bidirectional app-server session."""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

from scripts import native_app
from scripts.measure_native import summarize
from scripts.native_cases import cases

Row = dict[str, Any]


@pytest.mark.parametrize("name", ["release_study", "failure_map"])
def test_large_desktop_cases_are_submitted_with_independent_comparison(tmp_path, monkeypatch, name):
    import sys

    from scripts.native_validation import validation

    task = next(c for c in validation() if c["name"] == name)
    calls = []

    async def desktop(case, exe, version, model, **options):
        assert case["prompt"] == task["prompt"] and case["files"] == task["files"]
        calls.append(options["trial"])
        return []

    binary = tmp_path / "WindowsApps/OpenAI.Codex_unit/app/resources/codex.exe"
    output = tmp_path / "results.json"
    monkeypatch.setattr(
        sys, "argv", ["native_app", "--name", name, "--codex", str(binary), "--output", str(output)]
    )
    monkeypatch.setattr(native_app.subprocess, "check_output", lambda *a, **kw: "test")
    monkeypatch.setattr(native_app, "run_pair", desktop)
    native_app.main()
    assert calls == [2]


def counts(gross: int, cached: int = 20) -> Row:
    return dict(
        inputTokens=gross,
        cachedInputTokens=cached,
        outputTokens=13,
        reasoningOutputTokens=4,
        totalTokens=gross + 13,
        cacheWriteInputTokens=7,
    )


class Server:
    """Loop back JSON lines and check exactly what the client sends."""

    returncode = 0

    def __init__(self, cwd: Path, env: dict[str, str], case: Row, scenario: str) -> None:
        self.stdin = self
        self.stdout = asyncio.StreamReader()
        self.cwd = cwd
        self.off = env.get("ATR_NATIVE_MODE") == "off"
        self.case = case
        self.scenario = scenario
        self.methods: list[str] = []
        audit = Path(tempfile.gettempdir()) / env["ATR_NATIVE_MEASURE"]
        self.audit = audit
        assert audit != cwd and audit.name.startswith("atr-measure-")
        (audit / "hook.json").write_text(
            json.dumps(
                {
                    "mode": "off" if self.off else "auto",
                    "bytes": 0 if self.off else 10,
                    "evidence": not self.off,
                }
            )
        )

    def emit(self, **event: Any) -> None:
        self.stdout.feed_data(json.dumps(event).encode() + b"\n")

    def notify(self, method: str, **params: Any) -> None:
        self.emit(method=method, params={"threadId": "a", "turnId": "b", **params})

    def write(self, raw: bytes) -> None:
        req = json.loads(raw)
        self.methods.append(req["method"])
        params = req["params"]
        if req["method"] == "initialize":
            self.emit(id=req["id"], result={"userAgent": "desktop"})
        elif req["method"] == "initialized":
            return
        elif req["method"] == "thread/start":
            assert params == dict(model="x", cwd=str(self.cwd), ephemeral=True)
            self.emit(
                id=req["id"],
                result=dict(
                    thread={
                        "id": "a",
                        "ephemeral": self.scenario != "persistent",
                        "turns": [{"id": "old"}] if self.scenario == "resumed" else [],
                        "cliVersion": "0.181"
                        if self.scenario == "updated" and not self.off
                        else "0.180",
                    },
                    cwd=str(self.cwd),
                    model="y" if self.scenario == "reroute" else "x",
                    modelProvider="openai",
                ),
            )
        elif req["method"] == "turn/start":
            next_turn = req["id"] == 4
            step = self.case.get("prelude", self.case) if not next_turn else self.case
            assert params == dict(threadId="a", input=[{"type": "text", "text": step["prompt"]}])
            if next_turn and self.scenario != "no_followup_hook":
                ticket = self.audit / "hook.json"
                assert not ticket.exists()
                ticket.write_text(
                    json.dumps(
                        {
                            "mode": "off" if self.off else "auto",
                            "evidence": not self.off,
                            "bytes": 0 if self.off else 40,
                        }
                    )
                )
            self.notify("item/completed", item={"type": "commandExecution", "id": "command"})
            self.emit(id=req["id"], result={"turn": {"id": "b"}})
            if self.scenario == "approval":
                self.emit(method="item/commandExecution/requestApproval", params={}, id=77)
                return
            if self.scenario == "disconnect":
                self.stdout.feed_eof()
                return
            if self.scenario == "mutate":
                (self.cwd / "timing.csv").write_text("edited")
            if self.scenario.startswith("deliver"):
                target = self.cwd / "output.json"
                target.write_text('{"value": 19}' if self.scenario != "deliver_bad" else "{}")
                self.notify(
                    "item/completed",
                    item={"type": "fileChange", "changes": [{"path": str(target)}]},
                )
                if self.scenario == "deliver_extra":
                    (self.cwd / "other.txt").write_text("unexpected")
            if self.scenario != "missing":
                last = counts(25)
                self.notify("thread/tokenUsage/updated", tokenUsage=dict(total=last, last=last))
                total = counts((100 if self.off else 70) + (50 if next_turn else 0))
                if self.scenario == "invalid":
                    total["cachedInputTokens"] = True
                for _ in range(2):
                    self.notify(
                        "thread/tokenUsage/updated", tokenUsage=dict(total=total, last=last)
                    )
            self.notify(
                "thread/tokenUsage/updated", turnId="other", tokenUsage={"total": counts(999)}
            )
            self.notify(
                "thread/tokenUsage/updated", threadId="other", tokenUsage={"total": counts(888)}
            )
            self.notify("turn/completed", turn={"id": "other", "status": "failed"})
            self.notify("item/completed", item=dict(type="agentMessage", text='{"metric": 7}'))
            self.notify(
                "item/completed", turnId="old", item=dict(type="agentMessage", text="wrong")
            )
            self.notify("turn/completed", turn={"id": "b", "status": "completed"})
        else:
            pytest.fail("Unexpected request or approval response")

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.stdout.feed_eof()


def run(monkeypatch: pytest.MonkeyPatch, scenario: str, compact: bool = False) -> list[Row]:
    case = next(c for c in cases() if c["name"] == "latency")
    case["check"] = lambda answer: {"metric": answer.get("metric") == 7}
    if scenario in ("followup", "no_followup_hook", "bad_prelude"):
        case["prelude"] = dict(
            prompt="Inspect the dataset",
            check=lambda a: {"first": a.get("metric") == 7 and scenario != "bad_prelude"},
        )
    if scenario.startswith("deliver"):
        case["outputs"] = ["output.json"]
        case["verify"] = lambda root: {
            "value": json.loads((root / "output.json").read_text()).get("value") == 19
        }
    servers: list[Server] = []
    monkeypatch.setenv("ATR_NATIVE_MODE", "off")

    async def start(*cmd: str, **kwargs: Any) -> Server:
        cwd, env = Path(kwargs["cwd"]), kwargs["env"]
        assert cwd.is_relative_to(Path(tempfile.gettempdir()).resolve())
        assert {p.name: p.read_bytes() for p in cwd.iterdir()} == case["files"]
        expected = ["desktop.exe", "app-server", "--stdio"]
        if not servers:
            expected += ["-c", "mcp_servers.atr.enabled=false"]
            if compact:
                expected += ["--disable", "compress_skill_paths"]
            assert env["ATR_NATIVE_MODE"] == "off"
        else:
            assert "ATR_NATIVE_MODE" not in env
        assert list(cmd) == expected
        servers.append(Server(cwd, env, case, scenario))
        return servers[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    rows = asyncio.run(
        native_app.run_pair(case, "desktop.exe", "0.180", "x", compact_paths=compact)
    )
    assert len(rows) == len(servers) == 2
    assert servers[0].cwd != servers[1].cwd
    for server in servers:
        methods = ["initialize", "initialized", "thread/start"]
        if scenario not in {"reroute", "resumed", "persistent"}:
            methods.append("turn/start")
        if "prelude" in case:
            methods.append("turn/start")
        assert server.methods == methods
    return rows


def test_continuous_delivery_counts_thread_total_once(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = run(monkeypatch, "followup")
    assert all(r["passed"] and r["checks"]["prior_first"] and r["commands"] == 2 for r in rows)
    assert rows[1]["hook"]["bytes"] == 50
    assert summarize(rows)["auto"]["noncached"] == 113
    assert summarize(run(monkeypatch, "no_followup_hook"))["verdict"] == "incomplete"
    assert not any(r["passed"] for r in run(monkeypatch, "bad_prelude"))


@pytest.mark.parametrize("kind", ["cost_patch", "timing_report"])
def test_scope_covers_both_requests_without_loosening_delivery_grader(tmp_path, kind):
    from scripts.native_cases import holdout
    from scripts.native_delivery import deliveries

    job = next(c for c in deliveries() if c["name"] == kind)
    prior = (
        holdout()[0] if kind == "cost_patch" else next(c for c in cases() if c["name"] == "latency")
    )
    files = prior["files"] | job["files"]
    for n, b in files.items():
        (tmp_path / n).write_bytes(b)
    if kind == "timing_report":
        (tmp_path / "report.json").write_text("{}")
    verifier = native_app._verify_delivery
    case = dict(job, files=files, prelude=prior, delivery_files=job["files"])
    result = verifier(tmp_path, case)
    assert result["scope"] and not all(result.values())
    extra = next(n for n in prior["files"] if n not in job["files"])
    (tmp_path / extra).write_bytes(b"edited")
    assert not all(verifier(tmp_path, case).values()) and not native_app._intact(
        tmp_path, files, set(job["outputs"])
    )


@pytest.mark.parametrize("scenario", ["deliver", "deliver_bad", "deliver_extra"])
def test_app_deliverable_must_be_correct_and_scoped(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    rows = run(monkeypatch, scenario)
    assert [row["passed"] for row in rows] == [scenario == "deliver"] * 2
    assert all(row["workspace_changed"] == (scenario == "deliver_extra") for row in rows)
    if scenario == "deliver_bad":
        assert all(not row["checks"]["value"] for row in rows)


@pytest.mark.parametrize("compact", [True, False])
def test_collects_only_matching_cumulative_totals_and_unmodified_prompt(
    monkeypatch: pytest.MonkeyPatch, compact: bool
) -> None:
    rows = run(monkeypatch, "pass", compact)
    assert all(r["passed"] and r["commands"] == 1 for r in rows)
    assert rows[0]["controls"] == rows[1]["controls"]
    assert ("compact-paths" in rows[0]["controls"]) == compact
    summary = summarize(rows)
    assert not summary["gaps"]
    assert summary["off"]["noncached"] == 93
    assert summary["auto"]["noncached"] == 63
    assert summary["saving"] == pytest.approx(30 / 93)


@pytest.mark.parametrize("scenario", ["missing", "invalid"])
def test_unmeasurable_turn_is_not_a_saving(monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    rows = run(monkeypatch, scenario)
    assert all(r["usage"] is None and r["usage_error"] for r in rows)
    assert summarize(rows)["verdict"] == "incomplete"


def test_different_client_versions_are_not_comparable(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = run(monkeypatch, "updated")
    assert summarize(rows)["verdict"] == "incomplete"


@pytest.mark.parametrize(
    "scenario", ["disconnect", "approval", "reroute", "mutate", "resumed", "persistent"]
)
def test_no_credit_for_interrupted_or_invalid_trial(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    rows = run(monkeypatch, scenario)
    assert all(not r["passed"] for r in rows)
    if scenario == "mutate":
        assert all(r["workspace_changed"] and r["unexpected"] for r in rows)
    else:
        assert all(r["error"] and not r["usage"] for r in rows)
