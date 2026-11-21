"""Validate the exact runtime wheel before staging a local release."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from atr.errors import ATRError
from atr.models import Json
from atr.storage import digest

VERSION_CASE = """
import json, sys
from pathlib import Path
from atr.native import NativeSession
with NativeSession(Path(sys.argv[1])) as rt:
    data={"operation":"parse","text":'id,note\\n01,"a,b"\\n02,\\n'}
    first=rt.run("native.csv",data,"release-parse")
    repeat=rt.run("native.csv",data,"release-parse")
    change=rt.run("native.csv",{"operation":"parse","text":"id,note\\n03,c\\n"},"release-parse")
    rows=first.get("output",{}).get("value")
    selected=rt.run("native.json",{"operation":"select","value":rows,"path":[1,"note"]},"release-select")
    print(json.dumps({"rows":rows,"selected":selected.get("output",{}).get("value"),
                      "reused":bool(first.get("run_id")) and first.get("run_id")==repeat.get("run_id"),
                      "changed_key":change.get("error")}))
"""

SHADOW_CASE = """
import json, sys
from pathlib import Path
from atr.evolution_followup import release
print(json.dumps(release(Path(sys.argv[1]))))
"""


def _run(command: list[str], directory: Path, *, env: dict[str, str] | None = None) -> str:
    try:
        result = subprocess.run(command, cwd=directory, env=env, text=True, encoding="utf-8",
                                errors="replace", capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ATRError("release_validation_failed", "runtime verification could not complete") from exc
    if result.returncode:
        detail = result.stderr.strip().splitlines()
        raise ATRError("release_validation_failed", detail[-1][:240] if detail else
                       f"verification exited with status {result.returncode}")
    return result.stdout


def _installed_artifact(wheel: Path, directory: Path) -> dict[str, str]:
    directory.mkdir()
    target = directory / "package"
    _run(["uv", "pip", "install", "--no-deps", "--target", str(target), str(wheel)], directory)
    return {**os.environ, "PYTHONPATH": str(target), "PYTHONUTF8": "1"}


def stage_runtime_release(baseline: Path, candidate: Path, destination: Path, reviewer: str) -> Json:
    if not 1 <= len(reviewer.strip()) <= 128:
        raise ATRError("release_review_required", "record the host reviewer before staging")
    baseline, candidate = baseline.resolve(strict=True), candidate.resolve(strict=True)
    if baseline.suffix != ".whl" or candidate.suffix != ".whl":
        raise ATRError("invalid_release_artifact", "runtime releases require wheel artifacts")
    destination = destination.resolve()
    if destination.exists():
        raise ATRError("release_exists", "choose a fresh local release directory")
    with tempfile.TemporaryDirectory(prefix="atr-runtime-release-") as temporary:
        root = Path(temporary)
        # Snapshot exactly the wheels examined. The published copy comes from this snapshot.
        base_file = root / ("baseline" + baseline.suffix)
        base_bundle = base_file.parent / "base-wheel"
        next_bundle = root / "next-wheel"
        base_bundle.mkdir()
        next_bundle.mkdir()
        staged_base = Path(shutil.copyfile(baseline, base_bundle / baseline.name))
        staged_next = Path(shutil.copyfile(candidate, next_bundle / candidate.name))
        base_dir, next_dir = root / "previous", root / "replacement"
        base_env = _installed_artifact(staged_base, base_dir)
        next_env = _installed_artifact(staged_next, next_dir)
        expected = {"rows": [{"id": "01", "note": "a,b"}, {"id": "02", "note": ""}],
                    "selected": "", "reused": True, "changed_key": "operation_conflict"}
        previous = json.loads(_run([sys.executable, "-c", VERSION_CASE, str(base_dir / "control")],
                                   base_dir, env=base_env))
        next_result = json.loads(_run([sys.executable, "-c", VERSION_CASE, str(next_dir / "control")],
                                      next_dir, env=next_env))
        if previous != expected or next_result != expected:
            raise ATRError("release_regression", "baseline and candidate must preserve the versioned contract")
        shadow = json.loads(_run([sys.executable, "-c", SHADOW_CASE, str(next_dir / "shadow")],
                                 next_dir, env=next_env))
        if (shadow.get("uncovered_promotion") != "missing_release_evidence"
                or shadow.get("covered_promotion") != "v2" or not shadow.get("shadows")
                or not all(item.get("passed") and item.get("replacement_run") for item in shadow["shadows"])):
            raise ATRError("release_shadow_failed", "runtime wheel did not pass actual downstream substitution")
        report: Json = {"status": "staged", "reviewer": reviewer.strip(), "wheel": candidate.name,
                        "wheel_identity": digest(staged_next.read_bytes()),
                        "baseline_wheel_identity": digest(staged_base.read_bytes()),
                        "proofs": {"version-regression": next_result,
                                   "downstream-shadow": shadow, "host-review": True}}
        destination.parent.mkdir(parents=True, exist_ok=True)
        # A directory rename publishes the wheel and its receipt together.
        with tempfile.TemporaryDirectory(prefix=".atr-release-", dir=destination.parent) as pending:
            publish = Path(pending) / "ready"
            publish.mkdir()
            shutil.copyfile(staged_next, publish / candidate.name)
            (publish / "release.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                                  encoding="utf-8")
            publish.rename(destination)
    return report
