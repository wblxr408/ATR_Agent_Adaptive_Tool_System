"""Consumer-level regression and stress tests for the ATR hot paths."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from statistics import median

import pytest

from atr import native_tools
from atr.control.lifecycle import Lifecycle
from atr.control.registry import Registry, signature
from atr.errors import ATRError
from atr.models import Limits, Settings, canonical, utcnow
from atr.policy import Policy
from atr.runtime.native import NativeSandbox
from atr.runtime.sandbox import SandboxSpec
from atr.storage import Redactor, Store


@pytest.fixture
def csv():
    return next(p for p, _, _ in native_tools.builtins() if p.manifest.id == "native.csv")


@pytest.fixture
def registry(tmp_path):
    store = Store(tmp_path, Redactor())
    try:
        yield Registry(store, Policy(), Settings(), "p", "env", utcnow)
    finally:
        store.close()


def request(program, path, data, **limits):
    m = program.manifest
    return SandboxSpec(m.entrypoint, canonical(data).encode(), program.sandbox_files(),
                       path, m.permissions, Limits(**limits), Policy(), 65536,
                       NativeSandbox.fingerprint())


def test_v4_migration_rollback_and_dedup(tmp_path, csv, monkeypatch):
    store = Store(tmp_path, Redactor())
    reg = Registry(store, Policy(), Settings(), "p", "env", utcnow)
    reg.create(csv, "task")
    expected = signature(csv)
    with store.transaction() as db:
        db.execute("DROP INDEX IF EXISTS tools_signature_live")
        if "signature" in [r[1] for r in db.execute("PRAGMA table_info(tools)")]:
            db.execute("ALTER TABLE tools DROP COLUMN signature")
        db.execute("DROP TABLE IF EXISTS host_skill_versions")
        db.execute("PRAGMA user_version=4")
        db.execute("UPDATE tools SET program_ref='artifact:sha256/' || ?", ("0" * 64,))
    store.close()
    with pytest.raises(ATRError) as error:
        Store(tmp_path, Redactor())
    assert error.value.code == "missing_artifact"
    with sqlite3.connect(tmp_path / "registry.sqlite3") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert "signature" not in [r[1] for r in db.execute("PRAGMA table_info(tools)")]
        db.execute("UPDATE tools SET program_ref=?", (store.put(canonical(csv).encode()),))
    db.close()
    store = Store(tmp_path, Redactor())
    try:
        assert store.one("PRAGMA user_version")["user_version"] == 5
        assert store.one("SELECT signature FROM tools")["signature"] == expected
        with store.transaction() as db:
            db.execute("INSERT INTO host_skill_versions VALUES ('s','v1','body')")
        plan = store.rows("EXPLAIN QUERY PLAN SELECT * FROM tools WHERE signature=? "
                          "AND state!='deleted'", (expected,))
        assert any("tools_signature_live" in row["detail"] for row in plan)
        reg = Registry(store, Policy(), Settings(), "p", "env", utcnow)
        monkeypatch.setattr(store, "get", lambda ref: pytest.fail("dedup read an object"))
        csv.manifest.id = "alias"
        assert reg.create(csv, "task")["tool_id"] == "native.csv"
        assert reg.capture(csv, "task", "run") is None
        csv.manifest.id = "native.csv"
        csv.manifest.version = "v2"
        assert reg.create(csv, "task", "v1")["created"]
        assert len(store.rows("SELECT id FROM tools WHERE signature=?", (expected,))) == 2
    finally:
        store.close()


def test_read_only_snapshot_and_first_row(registry):
    store = registry.store
    calls = []
    store.db.create_function("mark", 1, lambda n: calls.append(n) or n)
    assert store.one("WITH RECURSIVE nums(n) AS (VALUES(1) UNION ALL SELECT n+1 "
                     "FROM nums WHERE n<100) SELECT mark(n) AS n FROM nums") == {"n": 1}
    assert len(calls) <= 2
    with store.read_transaction() as db:
        assert db.execute("SELECT count(*) FROM switches").fetchone()[0] == 2
        with sqlite3.connect(store.home / "registry.sqlite3", timeout=1) as other:
            other.execute("INSERT INTO switches VALUES ('third',1)")
        other.close()
        assert db.execute("SELECT count(*) FROM switches").fetchone()[0] == 2
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM switches")
    with store.transaction() as db:
        assert db.execute("DELETE FROM switches WHERE name='third'").rowcount == 1


def test_search_eligible_beyond_global_cutoff(registry, csv):
    with registry.store.transaction() as db:
        for i in range(129):
            csv.manifest.id = f"item{i}"
            csv.manifest.aliases = ["punct!"]
            csv.manifest.description = "needle " * (1 if i == 128 else 10)
            registry._insert_version(db, csv, time.time(), {} if i == 128 else None)
            db.execute("INSERT INTO active VALUES (?, 'v1')", (csv.manifest.id,))
    hits = registry.search("needle", tool_versions={"item128": "v1"})
    assert [hit["id"] for hit in hits] == ["item128"]
    assert registry.search("punct!")[0]["exact"]
    assert registry.search("item128", inputs={"operation": "invalid"}) == []
    assert registry.search("item128", limit=1)[0]["exact"]
    registry.store.db.execute("UPDATE tools SET reviewed=0")
    assert not registry.search("item128")


def test_cache_isolation_eviction_and_fresh_authority(registry, csv):
    candidate = registry.capture(csv, "task", "run")
    registry.candidate(candidate)[0].files.clear()
    assert registry.candidate(candidate)[0].files == csv.files
    registry.create(csv, "task")
    with pytest.raises(ATRError):
        registry.candidate(candidate)
    registry.program("native.csv")[0].manifest.input_schema.clear()
    assert registry.program("native.csv")[0].manifest.input_schema == csv.manifest.input_schema
    assert registry.cache.stats()["hits"] >= 2
    registry.store.db.execute("UPDATE tools SET reviewed=1")
    assert registry.program("native.csv")[1]["reviewed"]
    raw = canonical(csv.manifest)
    cache = type(registry.cache)(max_entries=1, max_bytes=50000)
    cache.manifest(raw).aliases.clear()
    assert cache.manifest(raw).aliases == csv.manifest.aliases
    cache.program("ref", canonical(csv).encode())
    assert cache.stats()["evictions"] == 1
    assert cache.stats()["misses"] == 2
    tiny = type(cache)(max_bytes=4)
    for _ in range(2):
        tiny.manifest(raw)
    assert tiny.stats()["misses"] == 2
    ref = registry.program("native.csv")[1]["program_ref"]
    registry.store.object_path(ref).write_bytes(b"corrupt")
    with pytest.raises(ATRError) as error:
        registry.program("native.csv")
    assert error.value.code == "object_corrupt"


def test_targeted_lifecycle(registry, csv, monkeypatch):
    life = Lifecycle(registry)
    registry.settings.promotion_tasks = registry.settings.promotion_uses = 1
    now = utcnow()
    registry.clock = lambda: now
    registry.create(csv, "task")
    with registry.store.transaction() as db:
        db.execute("UPDATE tools SET reviewed=1")
        db.execute("""INSERT INTO runs(id,task,payload,tool_id,version,input_key,cache_hit,
                     started,finished,result,eligible) VALUES
                     ('r','task','{}','native.csv','v1','a',0,0,1,'{"status":"succeeded"}',1)""")
        db.execute("INSERT INTO candidates VALUES ('other','gone','sig','{}',0,1,'t','r','candidate')")
    monkeypatch.setattr(life, "collect_garbage", lambda: pytest.fail("unexpected GC"))
    life.ensure_executable("native.csv", "v1")
    life.record_completion("native.csv", "v1")
    assert registry.program("native.csv")[1]["state"] == "persistent"
    now += timedelta(days=91)
    with pytest.raises(ATRError) as error:
        life.ensure_executable("native.csv", "v1")
    assert error.value.code == "review_required"
    assert registry.program("native.csv")[1]["state"] == "dormant"
    assert registry.store.one("SELECT state FROM candidates")["state"] == "candidate"


@pytest.fixture
def processes(monkeypatch):
    launched = []
    popen = subprocess.Popen

    def track(*args, **kwargs):
        proc = popen(*args, **kwargs)
        launched.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", track)
    return launched


def test_reuse_and_csv_speed(tmp_path, csv, processes):
    spec = request(csv, tmp_path, {"operation": "parse", "text": "id,n\n01,甲\n"})
    sandbox = NativeSandbox()
    sandbox.approve(csv)

    def measure(runner):
        start = time.perf_counter()
        result = runner.run(spec, threading.Event())
        elapsed = time.perf_counter() - start
        assert result.status == "succeeded"
        assert json.loads(result.stdout)["value"] == [{"id": "01", "n": "甲"}]
        return elapsed

    try:
        measure(sandbox)
        warm = median(measure(sandbox) for _ in range(5))
        assert len(processes) == 1
        with NativeSandbox(use_pool=False) as cold:
            cold.approve(csv)
            assert warm * 3 < median(measure(cold) for _ in range(3))
    finally:
        sandbox.close()
    assert all(proc.poll() is not None for proc in processes)
    assert NativeSandbox.fingerprint() == f"native-python:{sys.version}:{sys.executable}:{sys.platform}"


@pytest.fixture
def instrumented(csv, monkeypatch):
    # Substitute the operator catalog, never a production bypass flag. This lets
    # the tests exercise failures that the real CSV code cannot produce.
    csv.files["main.py"] = """import json, sys, time, os
x = json.load(sys.stdin)
if x == 'block':
    time.sleep(60)
if x == 'crash':
    os._exit(7)
if x == 'error':
    raise ValueError('example')
if x == 'overflow':
    sys.stderr.write('a'*100)
    sys.stdout.write('海'*400)
if x == 'bad':
    sys.__stdout__.buffer.write(b'\\\\xff'*4)
    sys.__stdout__.buffer.flush()
    time.sleep(60)
counter = globals().get("counter", 0) + 1
print(json.dumps([x, counter, os.getpid()]))
"""
    monkeypatch.setattr(native_tools, "builtins", lambda: [(csv, [], None)])
    return csv


def test_recycle_isolation_and_idle_shutdown(tmp_path, instrumented, processes):
    from atr.runtime.worker_pool import WarmWorkerPool

    with NativeSandbox(pool=WarmWorkerPool(max_workers=1, max_calls_per_worker=2,
                                           idle_timeout_seconds=0.3)) as runner:
        runner.approve(instrumented)
        for x in ["one", "two", "three"]:
            out = runner.run(request(instrumented, tmp_path, x), threading.Event())
            assert json.loads(out.stdout) == [x, 1, processes[-1].pid]
        assert len(processes) == 2
        assert processes[0].poll() is not None
        processes[1].wait(timeout=4)
    assert all(p.poll() is not None for p in processes)


@pytest.mark.parametrize(("action", "error"), [("block", "timed_out"), ("cancel", "cancelled"),
                         ("overflow", "output_limit"), ("crash", "native_exit"),
                         ("error", "native_exit"), ("bad", "bad_frame")])
def test_fault_kills_and_replaces_worker(tmp_path, instrumented, processes, action, error):
    with NativeSandbox() as runner:
        runner.approve(instrumented)
        good = request(instrumented, tmp_path, "ok")
        assert runner.run(good, threading.Event()).status == "succeeded"
        flag = threading.Event()
        if action == "cancel":
            threading.Timer(0.1, flag.set).start()
        spec = request(instrumented, tmp_path, "block" if action == "cancel" else action,
                       timeout_seconds=0.2 if action == "block" else 3, output_bytes=1024)
        out = runner.run(spec, flag)
        assert out.error_code == error
        if action == "overflow":
            assert out.truncated and len(out.stdout) + len(out.stderr) <= 1024
        if action == "error":
            assert out.exit_code == 1 and b"ValueError" in out.stderr
        assert processes[0].poll() is not None
        assert json.loads(runner.run(good, threading.Event()).stdout) == ["ok", 1, processes[1].pid]
    assert len(processes) == 2 and processes[1].poll() is not None


def test_concurrent_and_close_while_busy(tmp_path, instrumented, processes):
    with NativeSandbox() as runner, ThreadPoolExecutor(max_workers=8) as executor:
        runner.approve(instrumented)

        def call(x):
            return runner.run(request(instrumented, tmp_path, x), threading.Event())

        results = list(executor.map(call, range(96)))
        assert [json.loads(r.stdout)[:2] for r in results] == [[x, 1] for x in range(96)]
        assert 1 <= len(processes) <= 4
        blocked = [executor.submit(call, "block") for _ in range(8)]
        time.sleep(0.1)
        runner.close()
        assert all(f.result(timeout=2).status == "cancelled" for f in blocked)
        assert all(p.poll() is not None for p in processes)


def test_spoofed_builtin_cold_only(tmp_path, csv, processes):
    with NativeSandbox() as runner:
        runner.approve(csv)
        csv.files["main.py"] = "import os; print(os.getpid())"
        spec = request(csv, tmp_path, {})
        with pytest.raises(ATRError):
            runner.run(spec, threading.Event())
        runner.approve(csv)
        for _ in range(2):
            out = runner.run(spec, threading.Event())
            assert int(out.stdout) == processes[-1].pid
            assert processes[-1].poll() == 0
        assert len(processes) == 2


def test_protocol_rejects_bad_frames():
    from atr.runtime.worker_protocol import ProtocolError, read_frame, write_frame

    for bad in [b"\xff" * 4, b"\0\0\0\0", b"\0\0\0\2{", b"\0\0\0\1\xff", b"\0\0\0\2[]"]:
        with pytest.raises(ProtocolError):
            read_frame(io.BytesIO(bad))
    stream = io.BytesIO()
    write_frame(stream, {"id": "old", "v": 1})
    stream.seek(0)
    with pytest.raises(ProtocolError):
        read_frame(stream, expected_id="current")


def test_retention_only_strips_once_and_gc_rechecks(registry, monkeypatch):
    store = registry.store
    life = Lifecycle(registry)
    store.db.execute("""INSERT INTO runs(id,task,payload,input_key,cache_hit,started,finished,result)
                     VALUES ('r','t','{}','a',0,0,1,'{"stdout_excerpt":"secret","artifacts":[1]}')""")
    life._retention()
    result = json.loads(store.one("SELECT result FROM runs")["result"])
    assert result == {"stdout_excerpt": "", "artifacts": []}
    count = store.db.total_changes
    life._retention()
    assert store.db.total_changes == count
    ref = store.put(b"newly linked")
    orphan = store.put(b"orphan")
    for key in [ref, orphan]:
        os.utime(store.object_path(key), (1, 1))
    cls = type(store.objects)
    original = cls.iterdir

    def enumerate_and_link(path):
        assert not store.db.in_transaction
        yield from original(path)
        if path == store.objects:
            with store.transaction() as db:
                db.execute("INSERT INTO artifacts VALUES (?, 'r','name','text/plain',12,1)", (ref,))

    monkeypatch.setattr(cls, "iterdir", enumerate_and_link)
    assert life.collect_garbage() == 1
    assert store.get(ref) == b"newly linked"


def test_approved_operator_examples_reuse(tmp_path, processes):
    operators = pytest.importorskip("atr.native_operators")
    with NativeSandbox() as runner:
        for program, cases, _ in operators.high_roi_builtins():
            runner.approve(program)
            for case in cases:
                spec = request(program, tmp_path, case.inputs)
                out = runner.run(spec, threading.Event())
                assert json.loads(out.stdout) == case.rule.checks[0].expected
        assert len(processes) == 3


def test_revalidation_and_pinned_workflow_with_host_authority(tmp_path):
    from atr.control.authority import ResourceScope
    from atr.native import NativeSession

    with NativeSession(tmp_path / "control") as session:
        rt = session.runtime
        reg = rt.registry
        grant = rt.control.issue_task(scope=ResourceScope(
            tool_actions={"native.csv": ["restore", "purge"]}))
        inputs = {"operation": "parse", "text": "n\n1\n"}
        assert session.run("native.csv", inputs, "before")["status"] == "succeeded"
        assert reg.stats("native.csv", "v1")["eligible_uses"] == 1
        rt.store.db.execute("UPDATE tools SET window_start=? WHERE id='native.csv'",
                            ((utcnow() - timedelta(days=15)).timestamp(),))
        rt.lifecycle.tick()
        assert reg.program("native.csv")[1]["state"] == "archived"
        assert not reg.search("native.csv", tool_versions={"native.csv": "v1"})
        result = session.run("native.csv-json", {"text": "n\n2\n", "row": 0, "key": "n"}, "pinned")
        assert result["status"] == "succeeded"
        assert json.loads(result["receipt"]["payload"]["summary"])["selected"] == "2"
        with pytest.raises(ATRError) as failure:
            rt.tool_delete("native.csv", purge=True, context=grant)
        assert failure.value.code == "dependency_protected"
        assert rt.tool_review("native.csv", action="restore", context=grant).passed
        assert reg.stats("native.csv", "v1")["eligible_uses"] == 0
        reg.settings.promotion_uses = reg.settings.promotion_tasks = 1
        assert session.run("native.csv", inputs, "after")["status"] == "succeeded"
        assert reg.program("native.csv")[1]["state"] == "persistent"
        rt.store.db.execute("UPDATE tools SET last_used=? WHERE id='native.csv'",
                            ((utcnow() - timedelta(days=91)).timestamp(),))
        rt.lifecycle.tick()
        assert reg.program("native.csv")[1]["state"] == "dormant"
        assert session.run("native.csv", inputs, "stale")["error"] == "review_required"
        assert rt.tool_review("native.csv", action="restore", context=grant).passed
        assert reg.program("native.csv")[1]["state"] == "persistent"


def test_promotion_counts_distinct_inputs_within_one_task(registry, csv):
    registry.settings.promotion_tasks = registry.settings.promotion_uses = 100
    registry.settings.same_task_uses = 3
    registry.create(csv, "task")
    registry.store.db.execute("UPDATE tools SET reviewed=1")
    life = Lifecycle(registry)
    for i, (task, value) in enumerate([("a", 1), ("a", 2), ("b", 3), ("b", 4), ("a", 2), ("a", 5)]):
        registry.store.db.execute("""INSERT INTO runs(id,task,payload,tool_id,version,input_key,
                cache_hit,started,finished,result,eligible) VALUES
                (?,?,'{}','native.csv','v1',?,0,0,1,'{"status":"succeeded"}',1)""",
                (str(i), task, value))
        life.record_completion("native.csv", "v1")
        assert registry.program("native.csv")[1]["state"] == ("persistent" if i == 5 else "temporary")


def test_threaded_cache_and_schema_mutation(registry, csv):
    cache = registry.cache
    serialized = canonical(csv.manifest)

    def validate(i):
        m = cache.manifest(serialized)
        if i % 2:
            m.input_schema["properties"]["operation"]["enum"] = ["other"]
        return registry.compatible(m, {"operation": "parse"})

    with ThreadPoolExecutor(max_workers=8) as executor:
        assert list(executor.map(validate, range(64))) == [True, False] * 32
    assert cache.stats()["misses"] == 3


def test_timeout_in_queue_keeps_busy_worker(tmp_path, instrumented, processes):
    from atr.runtime.worker_pool import WarmWorkerPool

    with NativeSandbox(pool=WarmWorkerPool(max_workers=1)) as runner, ThreadPoolExecutor(1) as executor:
        runner.approve(instrumented)
        cancel = threading.Event()
        started = threading.Event()

        def occupy():
            started.set()
            return runner.run(request(instrumented, tmp_path, "block", timeout_seconds=5), cancel)

        future = executor.submit(occupy)
        try:
            assert started.wait(2)
            deadline = time.monotonic() + 2
            while not processes and time.monotonic() < deadline:
                time.sleep(0.005)
            result = runner.run(request(instrumented, tmp_path, "busy", timeout_seconds=0.1),
                                threading.Event())
            assert result.status == "timed_out"
            assert len(processes) == 1 and processes[0].poll() is None
        finally:
            cancel.set()
        assert future.result(timeout=2).status == "cancelled"


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object integration")
def test_windows_job_matches_actual_script_process(tmp_path, instrumented, monkeypatch):
    from atr.runtime import native, worker_pool

    windows_job = pytest.importorskip("atr.runtime.windows_job")
    observed = []

    def attach(process, limits):
        job = windows_job.attach_windows_job(process, limits)
        observed.append((job, job.effective_limits()))
        return job

    for module in (native, worker_pool):
        monkeypatch.setattr(module, "attach_windows_job", attach)
    for pooled in (False, True):
        with NativeSandbox(use_pool=pooled) as runner:
            runner.approve(instrumented)
            spec = request(instrumented, tmp_path, "identity", memory_mb=128)
            result = runner.run(spec, threading.Event())
            actual_pid = json.loads(result.stdout)[2]
            job, limits = observed[-1]
            assert limits["os_verified"] and limits["kill_on_job_close"]
            assert limits["assigned_pids"] == [actual_pid]
            assert limits["active_process_limit"] == 1
            assert limits["memory_bytes"] == limits["job_memory_bytes"] == 128 << 20
            if pooled:
                assert limits["cpu_time_seconds"] is None
            else:
                assert limits["cpu_time_seconds"] == pytest.approx(max(float(spec.limits.timeout_seconds), 1.0))
        assert job.effective_limits()["closed"]
    assert len(observed) == 2


def test_lru_byte_pressure_keeps_hot_entry(csv):
    from atr.control.cache import ValidatedCache

    manifests = []
    for i in range(3):
        csv.manifest.id = f"item{i}"
        manifests.append(canonical(csv.manifest))
    cache = ValidatedCache(max_entries=10, max_bytes=len(manifests[0].encode()) * 2)
    for idx in [0, 1, 0, 2, 0]:
        assert cache.manifest(manifests[idx]).id == f"item{idx}"
    assert cache.stats()["hits"] == 2
    assert cache.stats()["evictions"] == 1
    assert cache.stats()["bytes"] == cache.max_bytes


def test_idempotent_replay_succeeds_after_tool_expiry(tmp_path):
    from atr.native import NativeSession

    with NativeSession(tmp_path / "replay") as session:
        rt = session.runtime
        inputs = {"operation": "parse", "text": "k\n1\n"}
        first = session.run("native.csv", inputs, "idem-after-expiry")
        assert first["status"] == "succeeded"
        # Expire the tool past temporary_days so ensure_executable archives it on new runs.
        rt.store.db.execute(
            "UPDATE tools SET window_start=? WHERE id='native.csv'",
            ((utcnow() - timedelta(days=15)).timestamp(),),
        )
        replay = session.run("native.csv", inputs, "idem-after-expiry")
        assert replay["status"] == "succeeded"
        assert replay["run_id"] == first["run_id"]
        # A brand-new operation_id still fails with review_required and archives the tool.
        fresh = session.run("native.csv", inputs, "brand-new-after-expiry")
        assert fresh["status"] == "failed"
        assert fresh["error"] == "review_required"
        assert rt.registry.program("native.csv")[1]["state"] == "archived"


def test_worker_pool_close_waits_for_inflight_spawn(tmp_path, csv, monkeypatch):
    from atr.runtime import worker_pool

    spawn_entered = threading.Event()
    release_spawn = threading.Event()
    created_workers: list[worker_pool._Worker] = []
    real_worker = worker_pool._Worker

    def slow_worker(*args, **kwargs):
        spawn_entered.set()
        assert release_spawn.wait(5)
        w = real_worker(*args, **kwargs)
        created_workers.append(w)
        return w

    monkeypatch.setattr(worker_pool, "_Worker", slow_worker)
    pool = worker_pool.WarmWorkerPool(max_workers=1)
    runner = NativeSandbox(pool=pool)
    runner.approve(csv)
    spec = request(csv, tmp_path, {"operation": "parse", "text": "a\n1\n"})
    run_done = threading.Event()
    close_done = threading.Event()

    def do_run():
        runner.run(spec, threading.Event())
        run_done.set()

    def do_close():
        pool.close()
        close_done.set()

    t_run = threading.Thread(target=do_run)
    t_run.start()
    assert spawn_entered.wait(5)
    t_close = threading.Thread(target=do_close)
    t_close.start()
    # close() MUST wait while _spawning > 0 instead of returning early.
    assert not close_done.wait(0.15)
    release_spawn.set()
    assert close_done.wait(5)
    assert run_done.wait(5)
    t_run.join(timeout=2)
    t_close.join(timeout=2)
    assert len(created_workers) == 1
    assert created_workers[0].process.poll() is not None
