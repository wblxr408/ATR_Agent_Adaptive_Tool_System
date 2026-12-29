"""Submit an ordinary prompt through the installed desktop hook."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def submit(workspace: Path, home: Path, prompt: str, session: str = "one") -> str:
    event = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session,
        "cwd": str(workspace),
        "prompt": prompt,
    }
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    for key in ("ATR_NATIVE_MODE", "ATR_NATIVE_MEASURE"):
        env.pop(key, None)
    result = subprocess.run(
        [sys.executable, "-m", "atr.hook", "--client", "codex", "--home", str(home)],
        cwd=workspace,
        env=env,
        input=json.dumps(event).encode(),
        capture_output=True,
        timeout=5,
        check=True,
    )
    return json.loads(result.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")


def test_matched_native_thread_control_is_scoped_and_expires(tmp_path):
    home = tmp_path / "home"
    root = tmp_path / "project"
    folder = root / "outputs" / "case-1234abcd"
    folder.mkdir(parents=True)
    (folder / "price.py").write_text("def net_price(cost, tax):return cost-tax\n")
    request = "请分析 outputs/case-1234abcd/price.py 里函数 net_price 的实现。"
    assert "net_price" in submit(root, home, request)
    trials = home / "desktop-meter"
    trials.mkdir(parents=True)
    config = trials / "case-1234abcd.json"
    opts = dict(mode="off", cwd=str(root), until=int(time.time()) + 900)
    config.write_text(json.dumps(opts))
    assert not submit(root, home, request)
    receipt = json.loads((trials / "case-1234abcd.jsonl").read_text().splitlines()[0])
    assert receipt["mode"] == "off" and receipt["bytes"] == 0 and "price" not in str(receipt)
    for settings in [dict(cwd=str(tmp_path)), dict(until=0)]:
        config.write_text(json.dumps(opts | settings))
        assert "net_price" in submit(root, home, request)
    config.write_text(json.dumps(opts | dict(mode="auto")))
    assert "net_price" in submit(root, home, request)
    lines = (trials / "case-1234abcd.jsonl").read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[-1])["bytes"] > 100
    assert submit(root, home, "普通聊天，帮忙解释一下统计均值") == ""
