"""Two-turn, ephemeral native app-server checks. Uses the installed desktop runtime.
No raw replies, rollout paths, conversation ids or prompt replay logs in the report.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from atr.delivery_metrics import noncached
from scripts import desktop_science, native_app

Row = dict[str, Any]


def tasks() -> list[Row]:
    source = desktop_science.task()["files"]["runs.csv"]
    science = (
        "帮我复核 runs.csv 里的两批软件性能实验，比较 off 和 auto 的非缓存 token 和 elapsed_ms。"
        "同任务重复先求和，按 off 减 auto 看总量降幅。检验是否显著，用精确双侧同步符号翻转，"
        "统计量为差值和除以差值平方和的平方根，四项一起用单步 maxT 校正，按校正后 p 不大于 0.05 判。"
        "只读，不联网。只回复 JSON，A_ms、B_ms、A_tokens、B_tokens 各给 [校正后p,是否显著]，p 用原精度。"
    )
    expected = {
        "A_ms": 0.048828125,
        "B_ms": 0.0009765625,
        "A_tokens": 0.85205078125,
        "B_tokens": 0.935546875,
    }

    def first(data: Row) -> Row:
        return {
            k: isinstance(data.get(k), list)
            and len(data[k]) == 2
            and data[k][0] == v
            and data[k][1] is (v <= 0.05)
            for k, v in expected.items()
        }

    def second(data: Row) -> Row:
        return {k: data.get(k) is (v <= 0.01) for k, v in expected.items()}

    code = {
        "rules.py": b"def net_price(cents):\n    return cents*9//10\n\ndef full_price(cents):\n    return cents\n",
        "gateway.py": b"from rules import net_price as promo, full_price\n\ndef charge(cents, member):\n    if member:\n        fee = promo\n    else:\n        fee = full_price\n    return fee(cents)\n\ndef checkout(cents, tier):\n    return charge(cents, tier == 'gold')\n\ndef archive(cents):\n    return full_price(cents)\n",
    }

    def impact(data: Row) -> Row:
        return {
            name: data.get(name) is affects
            for name, affects in (("charge", True), ("checkout", True), ("archive", False))
        }

    def boundaries(data: Row) -> Row:
        return {
            name: data.get(name) == value
            for name, value in (("gold", 89), ("other", 99), ("archived", 99))
        }

    return [
        dict(
            name="conditional_dispatch",
            domain="dev",
            files=code,
            prelude=dict(
                prompt="分析 rules.py 和 gateway.py，改动 net_price 会影响哪些函数？请考虑别名、按条件切换的函数和间接调用。只读，不联网，回复 JSON，键为 charge、checkout、archive，值为是否受影响的布尔值。",
                check=impact,
            ),
            prompt="继续分析刚才的文件。金额为 99，分别计算 gold 等级、普通等级和归档时的实际金额。只读，不联网，只用 JSON 给出 gold、other、archived 三个数值。",
            check=boundaries,
        ),
        dict(
            name="paired_alpha",
            domain="science",
            files={"runs.csv": source},
            prelude=dict(prompt=science, check=first),
            prompt="把刚才的显著性水平改为 0.01。只返回原四个键到显著与否的 JSON 布尔值。",
            check=second,
        ),
    ]


def calibrate(home: Path, project: Path, observations: list[Row]) -> int:
    """Operator boundary for in-process, fixed-task trials. No CLI import of external JSON."""
    from atr import adaptive

    count = 0
    with adaptive.connect(home.resolve()) as db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        adaptive._maintain(db, now)
        for case in tasks():
            pair = [r for r in observations if r["name"] == case["name"]]
            if len(pair) != 2 or {r["arm"] for r in pair} != {"off", "auto"}:
                continue
            a, b = sorted(pair, key=lambda r: r["arm"] == "auto")
            try:
                controls = a["controls"]
                if (
                    controls != b["controls"]
                    or len(controls) < 11
                    or not controls[2]
                    or "two-turn" not in controls
                    or a["trial"] != b["trial"]
                    or a["checks"].keys() != b["checks"].keys()
                    or len(a["checks"])
                    != len(case["check"]({})) + len(case["prelude"]["check"]({}))
                ):
                    continue
                paid = []
                for r in (a, b):
                    usage = noncached(r["usage"])
                    if (
                        usage != r["noncached"]
                        or not 0 < noncached(r["first_usage"]) <= usage
                        or any(r["usage"][k] < v for k, v in r["first_usage"].items())
                        or r["error"]
                        or r["runtime_errors"]
                        or r["usage_error"]
                        or r["unexpected"]
                        or r["extra_events"]
                        or r["tools"]
                        or r["workspace_changed"]
                        or len(r["hook"]["turns"]) != 2
                        or any(t["mode"] != r["arm"] for t in r["hook"]["turns"])
                        or not all(type(v) is bool for v in r["checks"].values())
                        or r["passed"] is not all(r["checks"].values())
                    ):
                        raise ValueError
                    paid.append(usage)
                if (
                    any(t["bytes"] or t["evidence"] for t in a["hook"]["turns"])
                    or not b["hook"]["turns"][0]["evidence"]
                    or b["commands"]
                ):
                    continue
                op = adaptive._operation(case["prelude"]["prompt"], case["files"])
                route = adaptive.route_key(
                    project.resolve(), controls[2], op, sum(map(len, case["files"].values()))
                )

                def reference(row: Row) -> str:
                    return adaptive.key(
                        "calibration",
                        row["controls"],
                        row["name"],
                        row["arm"],
                        row["usage"],
                        row["first_usage"],
                    )

                count += db.execute(
                    "INSERT OR IGNORE INTO reviews VALUES(?,?,?,?,?,?,?,?)",
                    (
                        route,
                        reference(a),
                        reference(b),
                        now,
                        paid[0],
                        paid[1],
                        a["passed"],
                        b["passed"],
                    ),
                ).rowcount
            except (TypeError, ValueError, KeyError, IndexError):
                continue
    return count


async def run(reverse: bool = False) -> list[Row]:
    exe = os.environ["CODEX_APP_RUNTIME_CLI_PATH"]
    version = subprocess.check_output([exe, "--version"], text=True).strip()
    rows = []
    for trial, case in enumerate(tasks(), 1):
        results = await native_app.run_pair(
            case, exe, version, "gpt-6.3-astra", trial=trial + int(reverse)
        )
        for item in results:
            item["noncached"] = noncached(item["usage"]) if item.get("usage") else None
            item["first_noncached"] = (
                noncached(item["first_usage"]) if item.get("first_usage") else None
            )
            print(
                item["name"],
                item["arm"],
                item["passed"],
                item["noncached"],
                item["error"],
                item["hook"],
                flush=True,
            )
            rows.append(item)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument(
        "--calibrate-home", type=Path, help="Apply this paired run to the current project only"
    )
    args = parser.parse_args()
    with args.output.open("x", encoding="utf8") as stream:
        observations = asyncio.run(run(args.reverse))
        json.dump(observations, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    if args.calibrate_home:
        print(
            "Applied paired observations", calibrate(args.calibrate_home, Path.cwd(), observations)
        )
