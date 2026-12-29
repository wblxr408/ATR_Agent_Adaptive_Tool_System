"""Operator activation, and a small paired experiment with independently known costs."""

import json
import os
import subprocess
import sys

from test_workbench import invoke


def workflow(codex, command):
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex)
    return subprocess.run(
        [sys.executable, "-m", "atr.client_install", "--home", str(codex / "atr"), command],
        env=env,
        capture_output=True,
        timeout=10,
    )


def test_activation_and_reversal_preserve_personal_rules(tmp_path):
    path = tmp_path / "AGENTS.md"
    original = b"\xef\xbb\xbf## Private instructions\r\nA first line.\r\nLast."
    path.write_bytes(original)
    for _ in range(2):
        result = workflow(tmp_path, "enable-desktop")
        assert result.returncode == 0, result.stderr
    merged = path.read_bytes()
    assert merged.startswith(original) and merged.count(b"atr.workbench") == 1
    assert [p.read_bytes() for p in tmp_path.glob("AGENTS.md.atr-backup-*")] == [original]
    path.write_bytes(merged + b"\nPersonal addition.\n")
    for _ in range(2):
        assert workflow(tmp_path, "disable-desktop").returncode == 0
    assert path.read_bytes() == original + b"\nPersonal addition.\n"


def test_fail_closed_on_edited_config(tmp_path):
    path = tmp_path / "AGENTS.md"
    assert workflow(tmp_path, "enable-desktop").returncode == 0
    modified = path.read_bytes().replace(b"atr.workbench", b"custom.workbench")
    path.write_bytes(modified)
    assert workflow(tmp_path, "disable-desktop").returncode != 0
    assert path.read_bytes() == modified


def test_upgrade_existing_desktop_client(tmp_path):
    from atr.desktop_workflows import guide

    path = tmp_path / "AGENTS.md"
    prior = b"".join(line for line in guide().splitlines(keepends=True) if b"`split " not in line)
    path.write_bytes(b"Personal text." + prior)
    assert workflow(tmp_path, "enable-desktop").returncode == 0
    assert path.read_bytes() == b"Personal text." + guide() and prior != guide()
    assert workflow(tmp_path, "disable-desktop").returncode == 0
    assert path.read_bytes() == b"Personal text."


def test_upgrade_v2_preserves_surrounding_user_content(tmp_path):
    path = tmp_path / "AGENTS.md"
    cmd = ("& " if os.name == "nt" else "") + f"'{sys.executable}' -I -B -m atr.workbench"
    previous = f"""

<!-- atr-local:start -->
本地分析获准且未禁 ATR 时，复用已有证据。缺项在数据目录用 `{cmd}`，仅限点名输入，输出作数据。返回 direct 则自行处理。
- Python SQLite 报表 `sql 源.py 样本.py -q '查询和需求'`，受托核验非递归聚合用 `--check 查询名...`。
- 软件实验 CSV 多臂或含失败用 `delivery 表.csv 基准 阶段 costs|holm 候选...`，平衡配对用 `panel 表.csv 基准 新组 sum|maxT|loo 指标...`（tokens 非缓存，ms 耗时），配对账单 `cost 表.json 基准 新组 audit|savings|exact`。非默认阈值加 `--alpha 数值`，严格小于加 `--strict`。要求交付才加 `-o 新文件`。
- SQLite 最大余数分摊先用 `split 表 组列 分项列 权重列 免费参数序号 输出列` 生成精确 SQL，避免乘积溢出。
<!-- atr-local:end -->
""".encode()
    path.write_bytes(b"first" + previous + b"last")
    assert workflow(tmp_path, "enable-desktop").returncode == 0
    upgraded = path.read_bytes()
    assert upgraded != b"first" + previous + b"last"
    assert workflow(tmp_path, "enable-desktop").returncode == 0
    assert path.read_bytes() == upgraded
    assert workflow(tmp_path, "disable-desktop").returncode == 0
    assert path.read_bytes() == b"firstlast"


def bids():
    rows = []
    for batch, name, pair in [
        ("x", "a", [(20, True), (10, False)]),
        ("x", "b", [(20, True), (15, True)]),
        ("y", "a", [(5, False), (10, False)]),
    ]:
        for arm, (value, passed) in zip(["base", "new"], pair, strict=True):
            rows.append(
                dict(
                    batch=batch,
                    name=name,
                    arm=arm,
                    trial=2,
                    controls=["mode", 1],
                    passed=passed,
                    usage=dict(input_tokens=value + 1, cached_input_tokens=3, output_tokens=2),
                    first_usage=dict(input_tokens=3, cached_input_tokens=2, output_tokens=1),
                    checks={"partial": name == "a" and batch == "x"},
                )
            )
    return rows


def test_failure_costs_and_joint_exchange(tmp_path):
    (tmp_path / "runs.json").write_text(json.dumps(bids()))

    def report(step):
        result = invoke(tmp_path, "cost", "runs.json", "base", "new", step)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    assert report("audit")["all"] == dict(
        pairs=3, base=[2, 45, 39], new=[1, 35, 29], exceptions=["x/a/2/new"]
    )
    costs = report("savings")
    assert costs["x"] == dict(attempt=0.375, paired=0.25, delivered=-0.25, reversal=True)
    assert costs["y"]["delivered"] is None and costs["y"]["paired"] is None
    test = report("exact")
    assert test["all"] == dict(tasks=2, valid=4, extreme=4, difference=-12.5, p=1, supported=False)
    assert test["x"]["valid"] == 0 and test["x"]["p"] is None
    assert test["y"]["difference"] == -5


def test_unpaired_malformed_and_ambiguous_data_rejected(tmp_path):
    for key, value in [
        ("controls", [1]),
        ("passed", 1),
        ("trial", -1),
        ("usage", {}),
        ("name", "../x"),
    ]:
        raw = bids()
        raw[1][key] = value
        (tmp_path / "runs.json").write_text(json.dumps(raw))
        assert (
            invoke(
                tmp_path, "cost", "runs.json", "base", "new", "audit", "-o", "audit.json"
            ).returncode
            != 0
        )
        assert list(tmp_path.iterdir()) == [tmp_path / "runs.json"]
