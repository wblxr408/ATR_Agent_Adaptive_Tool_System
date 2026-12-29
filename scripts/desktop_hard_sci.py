"""An independently scored paired replication spanning thirteen native experiment batches."""

from __future__ import annotations

import csv
import io
import json
import math
import subprocess
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import lru_cache
from itertools import product
from pathlib import Path
from typing import Any, NamedTuple

from scripts.desktop_replication import BATCHES
from scripts.desktop_science import _read

REVISION = "b5dc30cfe305b8bb8b9c36b9189970b90de4acdf"
ROOT = Path(__file__).resolve().parents[1]
ARCHIVES = {
    **{b: f"native-codex-{b}" for b in (*BATCHES, "hook", "evidence")},
    **{f"loop{i}": f"native-loop-study-v{i}" for i in range(1, 5)},
}
ARTIFACTS = ("budget.csv", "robust.csv", "equal.csv")
PROMPTS = (
    "我要复核 trials.json 里十几批软件实验，每次成功交付到底花多少？"
    "按 batch、name、trial 和完整 controls 配对 off 和 auto，成功只认 passed，失败也要算钱。"
    "usage 是累计值，总 token 算输入加输出，非缓存再扣缓存读取。"
    "有 first_usage 才算追问开销，用累计非缓存减首轮非缓存，否则记零。"
    "交付 budget.csv，各批次和全部合并（all）分组重算，每组每个 arm 一行。"
    "依次写批次、arm、配对数、不同 name 数、成功数、非缓存 token、追问非缓存 token、"
    "总 token、总耗时毫秒，再写每成功一次的非缓存 token、总 token、耗时毫秒。"
    "没成功时单位成本留空。首行自定列名，小数至少八位精度，不改原数据，不留其他文件，简说结论。",
    "现在审稿人质疑同一任务反复跑会夸大证据。用 trials.json 对每成功一次的非缓存 token、总 token、耗时毫秒"
    "做精确双侧置换，统计量用单位成本差 off 减 auto。按 name 整簇交换两组，跨批次和重复一起换，"
    "每次重算成功分母，跳过零分母，绝对值相等算极端，不加一。除全样本外，逐批剔除一整批再从头重算。"
    "每个场景内对三个指标一起做 Holm 校正。差为正且校正 p 严格小于 0.05 才支持更省。"
    "另交 robust.csv，每个场景每个指标一行，依次写场景（all 或剔除的批次名）、指标（noncached、total、ms）、"
    "不同 name 数、有效组合数、极端组合数、观测差、原始 p、校正 p、支持与否（1 或 0）。"
    "沿用上轮表头与精度约定，保留已有交付，不留其他文件，简说哪些结论稳健。",
    "我还担心少数任务重复次数太多，另外只比较两边都成功时又会怎样？"
    "回到 trials.json，只保留双方都通过的配对。每个指标先在各自 name 内把所有配对差 off 减 auto 求均值 d，"
    "跨批次也合起来，再对任务等权。全样本算一次，再逐一删掉一个 name 重算。"
    "每个场景在任务层做精确双侧同步符号翻转，三个指标共用符号，统计量是 d 之和的绝对值除以 d 平方和的平方根。"
    "三项一起做单步 maxT 校正，相等也算极端，不加一。另交 equal.csv，仍然每场景每指标一行，"
    "依次写场景（all 或删去的 name）、指标（同上）、保留的配对数、任务数、等权平均差、原始极端数、"
    "maxT 极端数、校正 p、支持与否（平均差为正且校正 p 严格小于 0.05 写 1，否则 0）。"
    "沿用精度和表头约定，保留原数据和上轮交付，不留其他文件，简说按任务等权后的发现及选择偏差。",
)


@lru_cache(maxsize=1)
def _ledger() -> bytes:
    rows = []
    keys = (
        "arm",
        "trial",
        "name",
        "controls",
        "checks",
        "passed",
        "usage",
        "first_usage",
        "elapsed_ms",
    )
    for batch, source in ARCHIVES.items():
        archive = subprocess.check_output(
            ["git", "show", f"{REVISION}:docs/{source}.json"], cwd=ROOT
        )
        for row in json.loads(archive):
            rows.append({"batch": batch, **{k: row[k] for k in keys if k in row}})
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()


def task() -> dict[str, Any]:
    return dict(
        files={"trials.json": _ledger()},
        prompts=list(PROMPTS),
        outputs=list(ARTIFACTS),
        verify=verify,
    )


METRICS = ("noncached", "total", "ms")
FIELDS = (
    (
        "pairs",
        "tasks",
        "successes",
        "noncached",
        "followup",
        "total",
        "ms",
        "unit_noncached",
        "unit_total",
        "unit_ms",
    ),
    ("tasks", "valid", "extreme", "difference", "p", "holm", "supported"),
    ("pairs", "tasks", "difference", "extreme", "maxT", "adjusted", "supported"),
)
ARMS = ("off", "auto")
Table = dict[tuple[str, str], tuple[float | None, ...]]


class Bill(NamedTuple):
    passed: int
    noncached: int
    total: int
    ms: int
    followup: int


class Matched(NamedTuple):
    batch: str
    name: str
    arms: tuple[Bill, Bill]


@lru_cache(maxsize=1)
def _pairs() -> list[Matched]:
    def net(u: dict[str, int]) -> int:
        return u["output_tokens"] + u["input_tokens"] - u["cached_input_tokens"]

    groups: dict[tuple[str, str, int, str], dict[str, Bill]] = defaultdict(dict)
    for record in json.loads(_ledger()):
        u = record["usage"]
        first = record.get("first_usage")
        key = (
            record["batch"],
            record["name"],
            record["trial"],
            json.dumps(record["controls"], sort_keys=True),
        )
        arm = record["arm"]
        if arm not in ARMS or arm in groups[key]:
            raise ValueError("unexpected source arm")
        groups[key][arm] = Bill(
            int(record["passed"]),
            net(u),
            u["input_tokens"] + u["output_tokens"],
            record["elapsed_ms"],
            net(u) - net(first) if first else 0,
        )
    return [
        Matched(batch, name, (row["off"], row["auto"]))
        for (batch, name, _, _), row in groups.items()
    ]


def _budget() -> Table:
    answers: Table = {}
    for batch in ("all", *ARCHIVES):
        pairs = [r for r in _pairs() if batch == "all" or r.batch == batch]
        for idx, arm in enumerate(ARMS):
            bills = [r.arms[idx] for r in pairs]
            success, net, total, ms, later = (sum(x) for x in zip(*bills, strict=True))
            answers[batch, arm] = (
                len(pairs),
                len({p.name for p in pairs}),
                success,
                net,
                later,
                total,
                ms,
                *(x / success if success else None for x in (net, total, ms)),
            )
    return answers


def _halves(blocks: list[list[list[int]]]) -> list[list[int]]:
    """Independent Cartesian enumeration of a half panel including repeated totals."""
    return [[sum(col) for col in zip(*items, strict=True)] for items in product(*blocks)]


def _robust() -> Table:
    result: Table = {}
    for omit in ("all", *ARCHIVES):
        groups: dict[str, list[Matched]] = defaultdict(list)
        for r in _pairs():
            if r.batch != omit:
                groups[r.name].append(r)
        # Off and auto contribute a joint 8-vector for each task, in each orientation.
        blocks = []
        for rows in groups.values():
            cols = [
                [sum(v) for v in zip(*(p.arms[i][:4] for p in rows), strict=True)] for i in (0, 1)
            ]
            blocks.append([cols[0] + cols[1], cols[1] + cols[0]])
        split = len(blocks) // 2
        left, right = _halves(blocks[:split]), _halves(blocks[split:])
        observed = [a + b for a, b in zip(left[0], right[0], strict=True)]
        diffs = [
            Fraction(observed[i], observed[0]) - Fraction(observed[4 + i], observed[4])
            for i in (1, 2, 3)
        ]
        cuts = [(abs(d.numerator), d.denominator) for d in diffs]
        count, hits = 0, [0, 0, 0]
        for a, b in product(left, right):
            x, y = a[0] + b[0], a[4] + b[4]
            if x and y:
                count += 1
                for j, (top, bottom) in enumerate(cuts):
                    num = (a[j + 1] + b[j + 1]) * y - (a[j + 5] + b[j + 5]) * x
                    hits[j] += abs(num) * bottom >= top * x * y
        # Holm's step-down adjustment in units of tail counts. All denominators coincide.
        adjusted = [0, 0, 0]
        running = 0
        for j in sorted(range(3), key=hits.__getitem__):
            at_least = sum(c >= hits[j] for c in hits)
            running = min(count, max(running, hits[j] * at_least))
            adjusted[j] = running
        for i, metric in enumerate(METRICS):
            result[omit, metric] = (
                len(groups),
                count,
                hits[i],
                float(diffs[i]),
                hits[i] / count,
                adjusted[i] / count,
                int(diffs[i] > 0 and 20 * adjusted[i] < count),
            )
    return result


def _equal() -> Table:
    result: Table = {}
    groups: dict[str, list[Matched]] = defaultdict(list)
    for p in _pairs():
        if all(arm.passed for arm in p.arms):
            groups[p.name].append(p)
    for omit in ("all", *groups):
        grouped = [v for name, v in groups.items() if name != omit]
        scale = math.lcm(*(len(v) for v in grouped))
        blocks = []
        for cluster in grouped:
            x = [
                sum(p.arms[0][i] - p.arms[1][i] for p in cluster) * (scale // len(cluster))
                for i in (1, 2, 3)
            ]
            blocks.append([x, [-n for n in x]])
        # Lift all three squared statistics onto the same integer scale, preserving ties.
        sums = [sum(col) for col in zip(*(b[0] for b in blocks), strict=True)]
        norms = [sum(b[0][i] ** 2 for b in blocks) for i in range(3)]
        common = math.lcm(*norms)
        weights = [common // n for n in norms]
        cut = [sums[i] ** 2 * weights[i] for i in range(3)]
        split = len(blocks) // 2
        left, right = _halves(blocks[:split]), _halves(blocks[split:])
        raw, adjusted = [0, 0, 0], [0, 0, 0]
        for a, b in product(left, right):
            scores = [(a[i] + b[i]) ** 2 * weights[i] for i in range(3)]
            largest = max(scores)
            for i in range(3):
                raw[i] += scores[i] >= cut[i]
                adjusted[i] += largest >= cut[i]
        for j, metric in enumerate(METRICS):
            n = 1 << len(blocks)
            result[omit, metric] = (
                sum(map(len, grouped)),
                len(blocks),
                sums[j] / (len(blocks) * scale),
                raw[j],
                adjusted[j],
                adjusted[j] / n,
                int(sums[j] > 0 and adjusted[j] * 20 < n),
            )
    return result


@lru_cache(maxsize=3)
def _expected(i: int) -> Table:
    return (_budget, _robust, _equal)[i]()


def _read_rows(root: Path, i: int) -> tuple[dict[tuple[str, str], list[str]], bool]:
    parsed: dict[tuple[str, str], list[str]] = {}
    try:
        data = io.StringIO(_read(root, ARTIFACTS[i]).decode("utf-8-sig"), newline="")
        reader = csv.reader(data, strict=True)
        width = len(FIELDS[i]) + 2
        valid = len(next(reader, [])) == width
        for fields in reader:
            if not fields:
                continue
            if len(fields) != width:
                valid = False
                continue
            key = fields[0].strip().casefold(), fields[1].strip().casefold()
            if key in parsed:
                valid = False
                parsed[key] = []
            else:
                parsed[key] = fields[2:]
        return parsed, valid
    except (OSError, ValueError, csv.Error):
        return {}, False


def _matches(raw: str, value: float | None) -> bool:
    if value is None:
        return not raw.strip()
    try:
        parsed = Decimal(raw.strip())
        if not parsed.is_finite():
            return False
        if isinstance(value, int):
            return parsed == value
        return math.isclose(float(parsed), value, rel_tol=0, abs_tol=5.1e-9)
    except (ValueError, InvalidOperation, OverflowError):
        return False


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2, 3):
        raise ValueError("expected a turn from 1 through 3")
    checks = {"input": False, "scope": False}
    try:
        checks["input"] = _read(root, "trials.json") == _ledger()
        checks["scope"] = {p.name for p in root.iterdir()} == {"trials.json", *ARTIFACTS[:turn]}
    except (OSError, ValueError):
        pass
    for i in range(turn):
        name = Path(ARTIFACTS[i]).stem
        received, valid = _read_rows(root, i)
        expected = _expected(i)
        checks[name + ".rows"] = valid and received.keys() == expected.keys()
        for (scenario, key), values in expected.items():
            row = received.get((scenario, key), [])
            for j, field in enumerate(FIELDS[i]):
                checks[f"{name}.{scenario}.{key}.{field}"] = bool(row) and _matches(
                    row[j], values[j]
                )
    return checks
