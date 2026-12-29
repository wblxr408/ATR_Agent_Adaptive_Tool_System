"""Blinded sensitivity check on a deterministic, counterbalanced replay of real bills.

Source records are pinned independently of the live worktree. Pilot observations
have multiplicity three, confirmatory observations four. The first three case
labels shared by both stages (in lexical order, regardless of outcome) receive
an additional masked label with arms exchanged. Duplicates are not independent
evidence. This is a calibration exercise, not an effect estimate for deployment.
"""

from __future__ import annotations

import csv
import io
import json
import math
import subprocess
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts.desktop_hard_sci import _matches
from scripts.desktop_science import _read

REVISION = "b5dc30cfe305b8bb8b9c36b9189970b90de4acdf"
ROOT = Path(__file__).resolve().parents[1]
SOURCES = (("pilot", "desk-trials", 3), ("confirm", "desk-evidence", 4))
ARTIFACTS = ("pressure.csv", "balance.csv")
PROMPTS = (
    "帮我复核 replay.json 的软件实验压力测试。试跑和确认数据按 3 比 4 重放，另有对调过组别的镜像负对照。"
    "这是检查分析方法的，不推断真实上线效果。每个 name 就是预定交换单元，镜像各自单列，所有重放保留。"
    "按 batch、name、trial、完整 controls 配对 base 与 variant，成功看 passed，失败仍付费。"
    "总 token 为输入加输出，非缓存再扣缓存读取，时间看 elapsed_ms。想知道三个指标折算到每成功一次后，"
    "variant 是否稳健更省。全样本和分别剔除每批都做一次。按 name 跨批次整组互换，"
    "精确双侧检验单位成本差 base 减 variant，每次都重算成功分母。跳过零分母，等号也计入，不加一。"
    "每个场景三项一起 Holm 校正。交付 pressure.csv，每行依次写场景（all 或删掉的批次名）、"
    "指标（noncached、total、ms）、任务数、有效组合数、极端组合数、观测差、原始 p、校正 p、"
    "支持与否（差为正且校正 p 严格小于 0.01 记 1，否则 0）。首行自定列名，保留至少八位小数或完整精度。"
    "别改原数据，不留其他文件，简说结果。",
    "我想分清成功选择和任务权重的影响。回到 replay.json 只保留两边都成功的配对，镜像和重放仍按原约定。"
    "先在各 name 内跨批次算每个指标的平均配对差 d（base 减 variant），再把各任务等权平均。"
    "全样本和逐一删去一个保留的 name 各算一次。在任务层精确双侧同步符号翻转，三个指标共用符号，"
    "用 d 之和的绝对值除以 d 平方和的平方根，三项单步 maxT 校正。数学上相等的算极端，不加一。"
    "另交 balance.csv，依次写场景（all 或删掉的 name）、指标（同上）、保留配对数、任务数、"
    "等权平均差、原始极端数、maxT 极端数、校正 p、支持与否（均差为正且校正 p 严格小于 0.01 记 1，否则 0）。"
    "沿用精度和表头约定，保留原有文件，不留其他文件。简说结论是否经得住这次复核，能否单独归因于等权。",
)


@lru_cache(maxsize=1)
def _ledger() -> bytes:
    panels = {}
    for stage, source, _ in SOURCES:
        data = subprocess.check_output(["git", "show", f"{REVISION}:docs/{source}.json"], cwd=ROOT)
        pairs: dict[tuple[str, str, str], dict[str, Any]] = defaultdict(dict)
        for row in json.loads(data):
            if row["arm"] in ("native", "auto"):
                key = row["case"], row.get("round", ""), json.dumps(row["controls"], sort_keys=True)
                if row["arm"] in pairs[key]:
                    raise ValueError("nonunique original")
                pairs[key][row["arm"]] = row
        panels[stage] = {k: v for k, v in pairs.items() if len(v) == 2}
    common = set.intersection(*({k[0] for k in p} for p in panels.values()))
    mirrored = sorted(common)[:3]
    outgoing = []
    for stage, _, copies in SOURCES:
        for (case, subrun, _), pair in panels[stage].items():
            for mirror in range(1 + int(case in mirrored)):
                for trial in range(1, copies + 1):
                    for i, origin in enumerate(("native", "auto")):
                        obs = pair[origin]
                        outgoing.append(
                            dict(
                                batch=stage,
                                name=("mask_" if mirror else "") + case,
                                trial=trial,
                                controls=[subrun, *obs["controls"]],
                                arm=("base", "variant")[i ^ mirror],
                                passed=obs["passed"],
                                checks={},
                                usage=obs["usage"],
                                elapsed_ms=obs["elapsed_ms"],
                            )
                        )
    # Mates are not adjacent. Identical trial numbers within a case may have different controls.
    outgoing.sort(key=lambda x: (x["arm"], x["trial"], x["name"], x["batch"]))
    return json.dumps(outgoing, separators=(",", ":")).encode()


def task() -> dict[str, Any]:
    return dict(
        files={"replay.json": _ledger()},
        prompts=list(PROMPTS),
        outputs=list(ARTIFACTS),
        verify=verify,
    )


Vector = tuple[int, ...]
Table = dict[tuple[str, str], tuple[int | float, ...]]
_METRICS = ("noncached", "total", "ms")
_FIELDS = (
    ("tasks", "valid", "extreme", "difference", "p", "holm", "supported"),
    ("pairs", "tasks", "difference", "extreme", "maxT", "adjusted", "supported"),
)


def _groups(omit: str, *, paired: bool) -> dict[str, list[tuple[Vector, Vector]]]:
    data: dict[tuple[Any, ...], dict[str, Vector]] = defaultdict(dict)
    for r in json.loads(_ledger()):
        if omit == r["batch"]:
            continue
        key = r["name"], r["batch"], r["trial"], json.dumps(r["controls"])
        u = r["usage"]
        total = u["input_tokens"] + u["output_tokens"]
        if r["arm"] in data[key]:
            raise ValueError("duplicated arm")
        data[key][r["arm"]] = (
            int(r["passed"]),
            total - u["cached_input_tokens"],
            total,
            r["elapsed_ms"],
        )
    result: dict[str, list[tuple[Vector, Vector]]] = defaultdict(list)
    for (name, *_), arms in data.items():
        first, second = arms["base"], arms["variant"]
        if not paired or first[0] and second[0]:
            result[name].append((first, second))
    return result


def _sum(vectors: list[Vector]) -> Vector:
    return tuple(map(sum, zip(*vectors, strict=True)))


def _flips(blocks: list[Vector]) -> Counter[Vector]:
    # Integer convolution retains the multiplicities of coincident points in
    # the exact permutation distribution, including mirrored negative controls.
    mass = Counter({(0,) * len(blocks[0]): 1})
    for block in blocks:
        following: Counter[Vector] = Counter()
        for point, weight in mass.items():
            for sign in (-1, 1):
                shifted = tuple(x + sign * y for x, y in zip(point, block, strict=True))
                following[shifted] += weight
        mass = following
    return mass


def _pressure() -> Table:
    result: Table = {}
    for omit in ("all", *(name for name, _, _ in SOURCES)):
        groups = _groups(omit, paired=False)
        pool = _sum([v for cluster in groups.values() for pair in cluster for v in pair])
        blocks = [
            _sum([tuple(x - y for x, y in zip(a, b, strict=True)) for a, b in rows])
            for rows in groups.values()
        ]

        # Work in pooled and signed totals. A signed observation gives
        # twice each arm total by adding/subtracting it to/from the pool.
        def difference(delta: Vector, totals: Vector = pool) -> Vector:
            return tuple(2 * (delta[i] * totals[0] - totals[i] * delta[0]) for i in (1, 2, 3))

        observed = _sum(blocks)
        ref = difference(observed)
        denom = pool[0] ** 2 - observed[0] ** 2
        valid = 0
        hits = [0, 0, 0]
        for delta, weight in _flips(blocks).items():
            denominator = pool[0] ** 2 - delta[0] ** 2
            if not denominator:
                continue
            valid += weight
            for j, num in enumerate(difference(delta)):
                if abs(num) * denom >= abs(ref[j]) * denominator:
                    hits[j] += weight
        adjusted = [0, 0, 0]
        top = 0
        for rank, k in enumerate(sorted(range(3), key=hits.__getitem__)):
            top = min(valid, max(top, hits[k] * (3 - rank)))
            adjusted[k] = top
        for i, metric in enumerate(_METRICS):
            result[omit, metric] = (
                len(groups),
                valid,
                hits[i],
                ref[i] / denom,
                hits[i] / valid,
                adjusted[i] / valid,
                int(ref[i] > 0 and 100 * adjusted[i] < valid),
            )
    return result


def _balance() -> Table:
    groups = _groups("all", paired=True)
    scale = math.lcm(*map(len, groups.values()))
    diffs = {
        name: tuple(sum(a[i] - b[i] for a, b in rows) * (scale // len(rows)) for i in (1, 2, 3))
        for name, rows in groups.items()
    }
    result: Table = {}
    for omit in ("all", *groups):
        blocks = [block for name, block in diffs.items() if name != omit]
        n = len(blocks)
        count = sum(len(cl) for name, cl in groups.items() if name != omit)
        obs = _sum(blocks)
        norms = [sum(x * x for x in col) for col in zip(*blocks, strict=True)]
        # For each observed statistic and each permuted metric, find the
        # smallest integer |sum| meeting that exact squared threshold.
        boundaries = [
            tuple(math.isqrt((obs[i] ** 2 * w - 1) // norms[i]) + 1 if obs[i] else 0 for w in norms)
            for i in range(3)
        ]
        raw = [0, 0, 0]
        multi = [0, 0, 0]
        for signs, multiplicity in _flips(blocks).items():
            absolute = tuple(map(abs, signs))
            for j, bounds in enumerate(boundaries):
                if absolute[j] >= bounds[j]:
                    raw[j] += multiplicity
                if any(a >= b for a, b in zip(absolute, bounds, strict=True)):
                    multi[j] += multiplicity
        for i, metric in enumerate(_METRICS):
            result[omit, metric] = (
                count,
                n,
                obs[i] / (n * scale),
                raw[i],
                multi[i],
                multi[i] / (1 << n),
                int(obs[i] > 0 and 100 * multi[i] < 1 << n),
            )
    return result


@lru_cache(maxsize=2)
def _expected(i: int) -> Table:
    return (_pressure, _balance)[i]()


def _table(root: Path, artifact: str) -> tuple[dict[tuple[str, str], list[str]], bool]:
    try:
        stream = io.StringIO(_read(root, artifact).decode("utf-8-sig"), newline="")
        reader = csv.reader(stream, strict=True)
        valid = len(next(reader, [])) == 9
        rows: dict[tuple[str, str], list[str]] = {}
        for row in reader:
            if not row:
                continue
            if len(row) != 9:
                valid = False
                continue
            key = row[0].strip().casefold(), row[1].strip().casefold()
            if key in rows:
                valid = False
                rows[key] = []
            else:
                rows[key] = row[2:]
        return rows, valid
    except (ValueError, OSError, csv.Error):
        return {}, False


def verify(root: Path, turn: int) -> dict[str, bool]:
    if turn not in (1, 2):
        raise ValueError("expected turn 1 or 2")
    checks = {"input": False, "scope": False}
    try:
        checks["input"] = _read(root, "replay.json") == _ledger()
        checks["scope"] = {p.name for p in root.iterdir()} == {"replay.json", *ARTIFACTS[:turn]}
    except (OSError, ValueError):
        pass
    for i, fname in enumerate(ARTIFACTS[:turn]):
        expected = _expected(i)
        data, valid = _table(root, fname)
        label = Path(fname).stem
        checks[f"{label}.rows"] = valid and data.keys() == expected.keys()
        for (s, metric), ref in expected.items():
            row = data.get((s, metric))
            for j, field in enumerate(_FIELDS[i]):
                checks[f"{label}.{s}.{metric}.{field}"] = bool(row and _matches(row[j], ref[j]))
    return checks
