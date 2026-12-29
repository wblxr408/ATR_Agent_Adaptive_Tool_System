"""Small typed, revocable plans. Never save a prompt, source text, or executable instructions."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from fractions import Fraction
from pathlib import Path
from typing import Any

from atr import prompt_hook as hook

Row = dict[str, Any]

_FOLLOW = re.compile(
    r"沿用(?:刚才|上次|上一轮|之前|前面)的(?:数据|文件|实验|结果)|"
    r"继续(?:分析|检查|核对)(?:刚才|之前|上面)的(?:文件|数据|代码)|"
    r"把刚才的显著性(?:水平|阈值)|现在判断这些改善是否显著|"
    r"using (?:the )?(?:same|previous) (?:files|data)\b",
    re.I,
)
_SCOPE = re.compile(
    r"(?:只|仅)?在(?:项目的|仓库的)?\s*[\x60'\x22]([^\x60'\x22\n]{1,240})[\x60'\x22]\s*(?:目录|文件夹)"
)


def reference(prompt: str) -> str:
    if not isinstance(prompt, str) or len(prompt) > 16000:
        return ""
    match = _FOLLOW.search(prompt)
    return match.group() if match else ""


def versions(files: dict[str, bytes]) -> list[str]:
    return [hashlib.sha256(v).hexdigest() for v in files.values()]


def snapshot(text: str, files: dict[str, bytes], bindings: list[str], response: Row) -> Row:
    if not bindings or len(bindings) != len(files):
        return {}
    msg = response.get("hookSpecificOutput", {}).get("additionalContext", "")
    plan: Row = {
        "names": bindings,
        "versions": versions(files),
        "scope": next(iter(_SCOPE.findall(text)), ""),
    }
    if msg.startswith("ATR/static ") and all(name.endswith((".py", ".pyi")) for name in files):
        plan.update(kind="python")
    elif msg.startswith("ATR/panel ") and len(files) == 1:
        from atr.paired_inference import _table

        result = json.loads(msg.split("\n", 1)[1])
        name, raw = next(iter(files.items()))
        delim = "\t" if name.endswith(".tsv") else ","
        # Only keep normalized arm and metric names. Verify that the typed plan rebinds
        # to every source column, preserving stage aliases, before retaining it.
        import csv

        from atr.paired_inference import _ARM, _BATCH, _REPEAT, _TOKEN, _UNIT

        cols = next(csv.reader([raw.decode("utf-8-sig").splitlines()[0]], delimiter=delim))
        metrics = [c for c in cols if c.casefold() not in _ARM | _BATCH | _REPEAT | _UNIT]
        if re.search(r"非缓存|未缓存|uncached|non[- ]cached", text, re.I) or (
            result.get("reuse") == "validated_design"
            and any(k.endswith("tokens") for k in result["output"])
            and all(any(c.casefold() in group for c in metrics) for group in _TOKEN)
        ):
            metrics = ["tokens"] + [c for c in metrics if c.casefold() not in set.union(*_TOKEN)]
        if "elapsed_ms" in metrics and not any(k.endswith("elapsed_ms") for k in result["output"]):
            metrics[metrics.index("elapsed_ms")] = "ms"
        a, b = result["arms"]
        _, _, pairs, _ = _table("", raw, delim, specification=(a, b, metrics))
        if set(pairs) != set(result["output"]):
            return {}
        plan.update(kind="panel", arms=[a, b], fields=metrics)
        cache_tails(plan, result)
    else:
        return {}
    return plan


def cache_tails(plan: Row, result: Row) -> None:
    if "decision" in result:
        plan["decision"] = result["decision"]
        if all("adjusted_p" in v for v in result["output"].values()):
            plan["tails"] = result["output"]
        else:
            plan.pop("tails", None)


def resume(prompt: str, plan: Row) -> Row:
    """Re-bind the exact files on every use. A change needs a new explicit binding."""
    text = unicodedata.normalize("NFKC", prompt)
    if (
        not reference(text)
        or hook._WAIT.search(text)
        or hook._RESTRICT.search(text)
        or hook._unsafe(text)
    ):
        return {}
    scope = _SCOPE.findall(text)
    if scope and scope != [plan.get("scope")]:
        return {}
    text = _SCOPE.sub("", text)
    if (
        hook._FILE.search(text)
        or "目录" in text
        or "文件夹" in text
        or "://" in text
        or re.search(
            r"禁止|别用|仅用|不用|撤销|取消|不要|别再|新文件|[\\/]|拒绝|停下|未授权|不许|不再|未经|不准|不允|不必|无权|别读|不读",
            text,
            re.I,
        )
    ):
        return {}
    if len(plan.get("names", [])) not in range(1, 13):
        return {}
    if plan["kind"] == "python":
        m = re.fullmatch(
            r"继续(?:分析|检查|核对)(?:刚才|之前|上面)的(?:文件|代码),?\s*(?:改动|修改|查看|分析)?\s*([A-Za-z_]\w{1,78})\s*(?:会影响哪些调用|的调用方|的定义和调用|的影响范围|会影响哪里)[。?]?",
            text.strip(),
            re.ASCII,
        )
        if not m:
            return {}
        files = hook._named_files(Path.cwd(), plan["names"])
        if versions(files) != plan["versions"]:
            return {}
        return hook.compute_bound(
            f"分析 {' 和 '.join(files)} 中函数 {m[1]} 的定义和调用及影响。", files
        )
    if plan.get("kind") != "panel":
        return {}
    from atr.inference_contract import Decision, bind_decision
    from atr.paired_inference import _OMIT, _UNSUPPORTED, _analyze, _table

    text = re.sub(r"(显著性(?:水平|阈值))\s*改(?:成|为|到)", r"\1为", text)
    level, remaining = bind_decision(text)
    only = bool(
        level
        and re.fullmatch(
            r"把刚才的\s*[。.?!]?(?:只(?:返回|给出|输出)(?:原[一二三四五六0-9]+个键到)?(?:显著与否的)?\s*(?:JSON\s*)?布尔值[。.?!]?)?",
            remaining.strip(),
            re.I,
        )
    )
    omit = bool(_OMIT.search(text))
    if not only and (
        _UNSUPPORTED.search(remaining)
        or not (
            (omit and "decision" in plan)
            or (
                re.search(r"双侧|two[- ]sided", text, re.I)
                and re.search(r"符号翻转|同步换号|sign[- ]flip", text, re.I)
                and re.search(r"maxT", text, re.I)
                and re.search("平方和|sum of squares", text, re.I)
            )
        )
    ):
        return {}
    if only and "tails" not in plan:
        return {}
    a, b = plan["arms"]
    if re.search(
        rf"\b{re.escape(b)}\s*(?:合计|总量|总数)?\s*(?:减去?|minus|-)\s*{re.escape(a)}\b",
        text,
        re.ASCII | re.I,
    ):
        return {}
    if re.search(
        r"(?:更改|改用|换成|换为|切换|排除|以外|[只仅](?:看|算|比|验|测|做|对|保留|针对|考虑)|限定|抽取|不考虑|倒过来|反向|反过来|\bonly\b)",
        remaining,
    ):
        return {}
    files = hook._named_files(Path.cwd(), plan["names"])
    if versions(files) != plan["versions"] or len(files) != 1:
        return {}
    saved = plan.get("decision", {})
    decision = level or Decision.parse(saved.get("alpha", "0.05"), saved.get("operator") == "<")
    if only:
        for row in plan["tails"].values():
            row["significant"] = decision.accepts(Fraction(row["adjusted_p"]))
        result = dict(
            output=plan["tails"],
            arms=[a, b],
            decision={**saved, **decision.record()},
            reuse="exact_tails",
            method="paired exact two-sided sign flips, single-step maxT",
        )
    else:
        name, raw = next(iter(files.items()))
        table = _table(
            "", raw, "\t" if name.endswith(".tsv") else ",", specification=(a, b, plan["fields"])
        )
        result = _analyze(*table, True, omit, True, decision)
        if omit and (
            not re.search("任务名为键|keyed by task", text, re.I)
            or re.search("匿名|脱敏|隐去|anonym", text, re.I)
        ):
            for details in result["output"].values():
                details.pop("drops", None)
        result["reuse"] = "bound_design"
        if not omit:
            from atr.panel_review import validate

            checked = validate(
                raw,
                "\t" if name.endswith(".tsv") else ",",
                [a, b],
                plan["fields"],
                "maxT",
                result["output"],
                decision,
            )
            if checked is False:
                return {}
            if checked is None:
                plan.pop("tails", None)
                return hook.present("panel", result)
    cache_tails(plan, result)
    if only and "布尔值" in text:
        result["output"] = {
            name: details["significant"] for name, details in result["output"].items()
        }
        result.pop("method", None)
    return hook.present("panel", result)
