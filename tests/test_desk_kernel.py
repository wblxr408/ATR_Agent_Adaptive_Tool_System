"""Consumer tests use the same stdio interface as a Codex ATR installation."""

import asyncio
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from atr.native import register
from atr.native_tools import COMPACT_WORKFLOW

ROOT = {"sessionId": "root-thread", "threadId": "root-thread"}
CHILD = {**ROOT, "threadId": "child-thread"}
TEXT = {"operation": "native.text", "inputs": {"operation": "unique_lines", "text": "b\na\nb"}}


@asynccontextmanager
async def connect(home, *extra):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "atr.mcp_server", "--client", "codex", "--home", str(home), "--desk", *extra],
    )
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()

        async def call(tool="atr_execute", *, meta=ROOT, **arguments):
            response = await session.call_tool(tool, arguments, meta=meta)
            assert not response.is_error, response.content
            data = response.structured_content or {}
            return data.get("result", data)

        yield call


def test_discover_and_run_exact_custom_tool_with_reviewed_scope(tmp_path):
    home = tmp_path / "control"
    register(
        home,
        {
            "program": {
                "manifest": {
                    "id": "custom.sum",
                    "scope": "global",
                    "description": "Sum inline numbers",
                },
                "files": {
                    "main.py": "import json,sys\nx=json.load(sys.stdin)\n"
                    "json.dump({'sum':sum(x['numbers'])},sys.stdout)"
                },
            },
            "cases": [
                {"inputs": {"numbers": [4, 6]}, "rule": {"checks": [{"expected": {"sum": 10}}]}}
            ],
            "call_rule": {"checks": [{"expected_path": "sum", "expected": 10}]},
        },
    )

    async def run():
        async with connect(home) as call:
            result = await call("atr_discover", query="custom.sum", schema=True)
            hit = result["tools"][0]
            args = dict(operation=hit["tool_id"], inputs={"numbers": [8, 2]})
            got = await call(**args)
            assert got.get("receipt", {}).get("sum") == 10, got
            assert (await call(**args, version=hit["version"]))["run_id"] == got["run_id"]
            assert (await call(**args, version="v97"))["error"] == "native_version_not_approved"
            bad = await call(operation=hit["tool_id"], inputs={"numbers": [1, 2]})
            assert bad["error"] == "behavior_contract"
            denied = await call(prompt="统计 scores.csv 的行数")
            assert denied["reason"] == "no_host_input"

    asyncio.run(run())


def test_single_budget_charge_across_discovery_and_execution(tmp_path):
    home = tmp_path / "control"

    async def run():
        async with connect(home) as call:
            found = await call("atr_discover", query="native.text")
            assert found["tools"][0]["tool_id"] == "native.text"
            first = await call(**TEXT, business_key="dedup")
            assert first["receipt"]["value"] == ["b", "a"]
            with closing(sqlite3.connect(home / "registry.sqlite3")) as db:
                (calls,) = db.execute(
                    "SELECT calls FROM task_authority WHERE id=(SELECT task FROM runs WHERE id=?)",
                    (first["run_id"],),
                ).fetchone()
                assert calls == 2
                with db:
                    db.execute(
                        "UPDATE task_authority SET max_calls=2 WHERE id="
                        "(SELECT task FROM runs WHERE id=?)",
                        (first["run_id"],),
                    )
            replay = await call(**TEXT, business_key="dedup")
            assert replay.get("run_id") == first["run_id"], replay
            assert (await call(**TEXT, meta=CHILD))["error"] == "task_calls"

        async with connect(home) as call:
            assert (await call(**TEXT, business_key="new"))["error"] == "task_calls"

    asyncio.run(run())


def test_expiry_never_resumes_an_old_turn_even_after_new_root_work(tmp_path):
    home = tmp_path / "control"
    old = {**ROOT, "x-codex-turn-metadata": {"turn_id": "old"}}
    new = {**ROOT, "x-codex-turn-metadata": {"turn_id": "fresh"}}

    async def run():
        async with connect(home) as call:
            first = await call(**TEXT, meta=old)
            with closing(sqlite3.connect(home / "registry.sqlite3")) as db:
                with db:
                    db.execute(
                        "UPDATE task_authority SET expires=0 WHERE id="
                        "(SELECT task FROM runs WHERE id=?)",
                        (first["run_id"],),
                    )
            assert (await call(**TEXT, meta=old))["error"] == "task_expired"
            assert (await call(**TEXT, meta={**new, **CHILD}))["error"] == "task_expired"
            fresh = await call(**TEXT, meta=new)
            assert fresh["receipt"]["value"] == ["b", "a"], fresh
            assert fresh["run_id"] != first["run_id"]
            assert (await call(**TEXT, meta=old))["error"] == "task_expired"

    asyncio.run(run())


def test_interrupt_stops_only_the_correlated_inflight_turn(tmp_path):
    home = tmp_path / "control"
    register(
        home,
        {
            "program": {
                "manifest": {
                    "id": "custom.squares",
                    "scope": "global",
                    "description": "Sum the first n squares",
                },
                "files": {
                    "main.py": "import json,sys\nn=json.load(sys.stdin)['n']\n"
                    "total=sum(x*x for x in range(min(50000000,n)))\n"
                    "json.dump({'total':total,'nonnegative':total >= 0},sys.stdout)"
                },
            },
            "cases": [
                {
                    "inputs": {"n": 5},
                    "rule": {"checks": [{"expected_path": "total", "expected": 30}]},
                }
            ],
            "call_rule": {"checks": [{"expected_path": "nonnegative", "expected": True}]},
        },
    )
    turn = {**ROOT, "x-codex-turn-metadata": {"turn_id": "current"}}

    def cancel(name):
        event = dict(
            hook_event_name="Interrupt",
            cwd=str(Path.cwd()),
            session_id=ROOT["threadId"],
            turn_id=name,
        )
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-m",
                "atr.hook",
                "--home",
                str(home),
                "--client",
                "codex",
            ],
            input=json.dumps(event).encode(),
            capture_output=True,
            timeout=5,
            check=True,
        )

    async def run():
        async with connect(home) as call:
            requested = asyncio.create_task(
                call(operation="custom.squares", inputs={"n": 50000000}, meta=turn)
            )
            deadline = time.monotonic() + 8
            with closing(sqlite3.connect(home / "registry.sqlite3")) as db:
                while time.monotonic() < deadline:
                    row = db.execute(
                        "SELECT id FROM runs WHERE tool_id='custom.squares' "
                        "AND review_run=0 AND finished IS NULL"
                    ).fetchone()
                    if row:
                        break
                    await asyncio.sleep(0.02)
                assert row
                await asyncio.to_thread(cancel, "current")
                stopped = await requested
                assert stopped.get("error") == "cancelled" and "receipt" not in stopped, stopped
                assert (
                    db.execute(
                        "SELECT json_extract(result,'$.status') FROM runs WHERE id=?", row
                    ).fetchone()[0]
                    == "cancelled"
                )
            assert (await call(**TEXT, meta=turn))["error"] == "cancelled"
            sibling = {**turn, **CHILD}
            assert (await call(**TEXT, meta=sibling))["receipt"]["value"] == ["b", "a"]
            later = {**ROOT, "x-codex-turn-metadata": {"turn_id": "later"}}
            await asyncio.to_thread(cancel, "unknown")
            assert (await call(**TEXT, meta=later))["receipt"]["value"] == ["b", "a"]

    asyncio.run(run())


def test_no_metadata_only_reuses_current_process_and_stale_tools_are_rejected(tmp_path):
    home = tmp_path / "control"

    async def run():
        async with connect(home) as call:
            first = await call(**TEXT, meta=None)
            assert (await call(**TEXT, meta=None))["run_id"] == first["run_id"]
        async with connect(home) as call:
            again = await call(**TEXT, meta=None)
            assert again["run_id"] != first["run_id"]
            with closing(sqlite3.connect(home / "registry.sqlite3")) as db:
                with db:
                    db.execute("UPDATE tools SET state='disabled' WHERE id='native.text'")
            blocked = await call(**TEXT, meta=None)
            assert blocked["status"] == "failed"
            assert "receipt" not in blocked

    asyncio.run(run())


def test_inline_pages_retry_and_revocation(tmp_path):
    home = tmp_path / "control"
    lines = [f"{i:04}-entry" for i in range(240)]
    data = {"operation": "unique_lines", "text": "\n".join(lines)}

    async def run():
        async with connect(home) as call:
            result = await call(operation="native.text", inputs=data)
            ref = result["receipt"].get("artifact_ref")
            assert ref, result
            recovered = await call("atr_inspect", ref=ref)
            assert json.loads(recovered["text"])["value"] == lines
            assert (await call("atr_inspect", ref=ref, meta=CHILD))["error"] == "permission_denied"
            with closing(sqlite3.connect(home / "registry.sqlite3")) as db:
                with db:
                    db.execute(
                        "UPDATE operation_authority SET revoked=1 WHERE id="
                        "(SELECT operation FROM runs WHERE id=?)",
                        (result["run_id"],),
                    )
            assert (await call("atr_inspect", ref=ref))["error"] == "permission_denied"
            assert (await call(operation="native.text", inputs=data))["status"] == "failed"

    asyncio.run(run())


def test_projection_never_spends_an_extra_page_on_an_oversized_selection(tmp_path):
    home = tmp_path / "control"
    long_id = "abc" * 900

    async def run():
        async with connect(home) as call:
            result = await call(
                operation=COMPACT_WORKFLOW,
                inputs={"text": f"id\n{long_id}\n", "row": 0, "key": "id"},
            )
            assert result["status"] == "succeeded", result
            with closing(sqlite3.connect(home / "registry.sqlite3")) as db:
                calls, executions = db.execute(
                    "SELECT a.calls,COUNT(*) FROM task_authority a JOIN runs r ON a.id=r.task "
                    "WHERE a.id=(SELECT task FROM runs WHERE id=?) GROUP BY a.id",
                    (result["run_id"],),
                ).fetchone()
                assert calls == executions
            assert result["receipt"]["truncated"]
            ref = result["receipt"]["artifact_ref"]
            first = await call("atr_inspect", ref=ref)
            second = await call("atr_inspect", ref=ref, offset=first["next_offset"])
            assert json.loads(first["text"] + second["text"])["selected"] == long_id

    asyncio.run(run())


def test_thread_scope_survives_restart_and_rejects_stale_authority(tmp_path):
    home = tmp_path / "control"

    async def run():
        async with connect(home) as call:
            first = await call(**TEXT)
            assert first["receipt"]["value"] == ["b", "a"]
            retry = await call(**TEXT)
            assert retry["run_id"] == first["run_id"]
            other = await call(**TEXT, meta=CHILD)
            assert other["run_id"] != first["run_id"]
            fixed = await call(**TEXT, business_key="one")
            same = await call(**TEXT, business_key="one")
            assert same["run_id"] == fixed["run_id"]
            changed = await call(operation="native.text", inputs={}, business_key="one")
            assert changed["error"] == "operation_conflict"
            wrong = await call(**TEXT, meta={"threadId": [], "sessionId": "root-thread"})
            assert wrong["status"] == "failed"

        async with connect(home) as call:
            assert (await call(**TEXT))["run_id"] == first["run_id"]
            assert (await call(**TEXT, business_key="one"))["run_id"] == fixed["run_id"]
        with closing(sqlite3.connect(home / "registry.sqlite3")) as db:
            with db:
                db.execute(
                    "UPDATE task_authority SET revoked=1 WHERE id="
                    "(SELECT task FROM runs WHERE id=?)",
                    (first["run_id"],),
                )
        async with connect(home) as call:
            assert (await call(**TEXT))["error"] == "task_expired"
            assert (await call(**TEXT, meta=CHILD))["error"] == "task_expired"

    asyncio.run(run())


def test_results_cannot_be_read_from_sibling_thread_or_changed_grant(tmp_path):
    home = tmp_path / "control"
    docs = tmp_path / "docs"
    docs.mkdir()
    scores = docs / "scores.csv"
    scores.write_text("team,score\nA,1\nB,2\nA,3\n")
    grant = ["--workspace", str(docs), "--read", scores.name]

    async def run():
        async with connect(home, *grant) as call:
            first = await call(prompt="按 team 分组汇总 score")
            ref = first["result_ref"]
            request = dict(prompt="按 team 分组汇总 score", business_key="report")
            assert (await call(**request))["rows"] == first["rows"]
            conflict = await call(**TEXT, business_key="report")
            assert conflict.get("error") == "operation_conflict", conflict
            assert (await call("atr_inspect", ref=ref))["rows"] == first["rows"]
            assert (await call("atr_inspect", ref=ref, meta=CHILD))["status"] == "failed"
            value = await call(
                operation=COMPACT_WORKFLOW, inputs={"text": "id\n100\n", "key": "id", "row": 0}
            )
            artifact = value["receipt"]["artifact_ref"]
            assert (await call("atr_inspect", ref=artifact))["status"] == "succeeded"
            denied = await call("atr_inspect", ref=artifact, meta=CHILD)
            assert denied["error"] == "permission_denied"
        async with connect(home, *grant) as call:
            resumed = await call(prompt="按 team 分组汇总 score")
            assert resumed["run_id"] == first["run_id"]
            assert (await call("atr_inspect", ref=ref))["rows"] == first["rows"]
        scores.write_text("team,score\nC,100\n")
        async with connect(home, *grant) as call:
            assert (await call("atr_inspect", ref=ref))["status"] == "failed"
            refreshed = await call(prompt="按 team 分组汇总 score")
            assert refreshed["rows"] == [{"sum:score": "100", "team": "C"}]
            assert refreshed["run_id"] != first["run_id"]

    asyncio.run(run())


def test_assessed_noncache_loss_vetoes_only_same_automatic_operation(tmp_path):
    from atr.adaptive import review_study

    home, root = tmp_path / "control", tmp_path / "project"
    root.mkdir()
    (root / "data.csv").write_text("team,score\nA,1\nB,2\nA,3\n")
    grant = ["--workspace", str(root), "--read", "data.csv"]

    def row(cost):
        return dict(
            name="delivery",
            trial=1,
            checks={"correct_rows": True},
            meter=dict(
                complete=True,
                noncached=cost,
                receipts=1,
                last_usage_checks=1,
                atr_mcp=int(cost > 100),
                usage=dict(input_tokens=cost + 90, cached_input_tokens=100, output_tokens=10),
                turns=[dict(model="local", effort="high", first_request_cached=100)],
            ),
        )

    async def run():
        async with connect(home, *grant) as call:
            assert (await call(prompt="统计数据行数"))["value"] == 3
            manifest = [
                dict(name="delivery", trial=1, mode=arm, id=t, dir=str(root))
                for arm, t in (("off", "control-thread"), ("auto", ROOT["threadId"]))
            ]
            rv = review_study(home, root, [row(100)], [row(150)], manifest)
            assert rv["reviewed"] == 1, rv
            on_child = await call(prompt="统计数据行数", meta=CHILD)
            assert on_child.get("status") == "deferred" and on_child["decision"] == "DIRECT"
            assert (await call(prompt="按 team 分组汇总 score"))["rows"][0]["sum:score"] == "4"
            plan = {"input": "source_1", "steps": [{"op": "count"}]}
            assert (await call(operation="workflow", inputs=plan))["value"] == 3

    asyncio.run(run())


def test_enrolled_week_counts_desk_attempts_once_and_preserves_retry_identity(tmp_path):
    from atr.usage_probe import report, start_week

    home, root = tmp_path / "control", tmp_path / "project"
    root.mkdir()
    (root / "data.csv").write_text("id\n3\n4\n5\n")
    start_week(home, roots={"codex": [], "claude": []})

    async def run():
        async with connect(home, "--workspace", str(root), "--read", "data.csv") as call:
            assert (await call("atr_discover", query="native.text"))["tools"]
            assert (await call(**TEXT))["receipt"]["value"] == ["b", "a"]
            for _ in range(2):
                assert (await call(prompt="统计数据行数"))["value"] == 3
            assert (await call(operation="invalid.unapproved"))["status"] == "failed"
            observed = report(home)["atr"]
            assert observed["searches"] == observed["search_hits"] == 1, observed
            assert observed["run_attempts"] == 4 and observed["success_attempts"] == 3, observed
            assert observed["failed_attempts"] == 1 and observed["distinct_runs"] == 2, observed

    asyncio.run(run())


def test_mcp_learns_only_candidates_and_reuses_host_approved_recipe(tmp_path):
    from atr.desk import Desk
    from atr.rsi.recipes import Recipes

    home, root = tmp_path / "control", tmp_path / "project"
    root.mkdir()
    (root / "data.csv").write_text("id\n3\n4\n5\n")
    (root / "fresh.csv").write_text("id\n1\n2\n")
    grant = ["--workspace", str(root), "--read", "data.csv"]

    async def run():
        async with connect(home, *grant) as call:
            store = Recipes(home, root)
            for key in ("first", "second"):
                value = await call(prompt="统计数据行数", business_key=key)
                assert value.get("value") == 3 and "recipe" not in value
            with closing(sqlite3.connect(store.path)) as db:
                candidates = db.execute("SELECT id FROM recipes WHERE state='candidate'").fetchall()
            assert len(candidates) == 1
            cid = candidates[0][0]
            fresh = Desk(home, root, task_id="independent", read_paths=["fresh.csv"])
            review = dict(
                candidate=cid,
                expected={"value": 2},
                baseline={"passed": True, "tokens": 120, "elapsed_ms": 60000},
                setup_tokens=0,
                trial_id="holdout-1",
                approved=True,
            )
            assert store.review(cid, review, fresh)["status"] == "approved"
            recalled = await call(prompt="统计数据行数", business_key="recalled")
            assert recalled["recipe"] == cid and recalled["value"] == 3
            store.revoke(cid)
            assert "recipe" not in await call(prompt="统计数据行数", business_key="revoked")

    asyncio.run(run())
