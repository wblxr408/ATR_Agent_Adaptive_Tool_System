"""Read-only planner for host-bound inputs. Never reads files or grants permissions."""

from __future__ import annotations

import math
import re
import unicodedata
from pathlib import PureWindowsPath
from typing import Any

from atr.roi_gate import analyze_prompt_intent

Plan = dict[str, Any]


_ORDINAL = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
_NUMERAL = "零一二三四五六七八九"
_ROW = re.compile(
    r"(?:第\s*(\d{1,12}|[一二两三四五六七八九十]{1,3})\s*(?:个?数据)?行"
    r"|\b(?:data\s+)?row\s*#?\s*(\d{1,12})\b"
    r"|\b(first|second|third|fourth|fifth|\d{1,12}(?:st|nd|rd|th))\s+(?:data\s+)?row\b)",
    re.ASCII | re.IGNORECASE,
)
_ROW_ORIGIN = re.compile(
    r"(?:首|第\s*[一1])\s*(?:条|个|行)\s*(?:数据|记录)(?:行)?\s*"
    r"(?:记为|算作?|为|是|作为)\s*第\s*[一1]\s*行"
)
_METRICS = {
    "avg": r"平均|均值|\b(?:average|avg|mean)\b",
    "max": r"最大|最高(?!的?前)|\b(?:max|maximum)\b",
    "min": r"最小|最低|\b(?:min|minimum)\b",
    "sum": r"求和|总计|合计|总额|统计总|总金额|总销售额|\b(?:sum|total)\b",
    "count": r"数量|计数|订单数|条数|记录数|行数|笔数|人数|\bcount\b",
}
_FILTER = re.compile(r"筛选|过滤|\b(?:filter|where)\b", re.ASCII)
_COMPARISONS = {
    "gt": ("大于", "超过", "高于", ">", "greater than"),
    "gte": ("大于等于", "不少于", "不低于", "至少", ">=", "≥", "at least"),
    "lt": ("小于", "低于", "<", "less than"),
    "lte": ("小于等于", "不高于", "不超过", "<=", "≤", "at most"),
}
_OPERATORS = {symbol: op for op, symbols in _COMPARISONS.items() for symbol in symbols}
# A # represents exactly one header resolved against the selected file.
# Require the entire request to fit this grammar so that no extra condition,
# ordering, unit, or transformation can accidentally be ignored.
_FILTERED_REPORT = re.compile(
    r"(?:请\s*)?(?:先\s*)?(?:(?:从|在|对)\s*(?:中\s*)?)?"
    r"(?:筛选出?|过滤|filter(?:\s+rows)?(?:\s+where)?|where)\s*#\s*"
    rf"(?P<cmp>{'|'.join(map(re.escape, _OPERATORS))})\s*"
    r"(?P<value>[+-]?[0-9]{1,30}(?:\.[0-9]{1,18})?)\s*(?:的?\s*(?:记录|数据行|行|数据))?"
    r"\s*[,;。\n]\s*(?:然后|再|then\s+)?(?:按(?:照)?|根据|group\s+by)\s*#"
    r"\s*(?:分组)?\s*,?\s*(?:统计|计算|and\s+)?\s*"
    r"(?:(?P<prefix>\w+)\s*#|#\s*的?\s*(?P<suffix>\w+)|(?P<count>行数|记录数|条数|count(?:\s+rows)?))"
    r"(?:\s*,?\s*(?:取?前|top)\s*(?P<k>[0-9]{1,5})\s*名?)?"
)
_REFUSE = re.compile(
    r"删除|清空|发送|上传|写入|覆盖|移动|重命名|修复|重启|安装|发布|部署|提交|执行命令|执行脚本|翻译|英文版|中文版"
    r"|外发|改写|邮件"
    r"|\b(?:delete|send|email|upload|overwrite|replace|install|publish|modify|restart|deploy|write|commit)\b",
    re.ASCII | re.IGNORECASE,
)
_GROUP = re.compile(r"按(?:照)?|根据|每(?:个|一|种|项)?|\b(?:by|per)\b", re.ASCII | re.IGNORECASE)
_EXPORT = re.compile(
    r"导出|保存为|转(?:为|成|换为|换成)?\s*(?:csv|json|txt|xlsx|excel)|\b(?:export|convert)\b",
    re.ASCII | re.IGNORECASE,
)
_PATCH_TOTALS = re.compile(
    r"(?:新增|添加)(?:的?行数)?\s*(?:和|与|及|、|,)\s*删除的?行数(?=$|[\s,。;!?、])"
    r"|\b(?:lines added and (?:removed|deleted)|added and (?:removed|deleted) lines"
    r"|additions and deletions)\b",
    re.ASCII | re.IGNORECASE,
)
_FILE_SUFFIX = re.compile(
    r"\.(?:csv|tsv|txt|jsonl?|svg|xlsx|pyi?|log|patch|diff)\b",
    re.ASCII | re.IGNORECASE,
)
_READ_ONLY = (
    r"(?:联网|访问(?:外网|网络|互联网)|(?:写入?|改动|修改|更改)(?:任何|本地|任何本地)?文件)"
)
_READ_ONLY_EN = (
    r"(?:(?:write|modify|change|edit)(?: any)? files?|(?:access|use) (?:the )?"
    r"(?:network|internet)|network(?: access)?|file writes?)"
)
_CONSTRAINT = re.compile(
    rf"(?:请)?(?:禁止|不要|无需|不用|不能|不得)\s*{_READ_ONLY}"
    rf"(?:\s*(?:和|或|与|及|、)\s*{_READ_ONLY})*"
    rf"|(?:do not|don['’]t|no|without|never)\s+{_READ_ONLY_EN}"
    rf"(?:\s+(?:or|and)\s+{_READ_ONLY_EN})*",
    re.ASCII | re.IGNORECASE,
)
_JSON_REPLY = re.compile(
    r"(?:(?:结果)?(?:只|仅)?(?:输出|返回|回复)\s*(?:一个)?\s*json\s*(?:对象|格式)?"
    r"|(?:结果)?(?:只|仅)?(?:用|以)\s*json\s*(?:格式)?(?:输出|返回|回复)"
    r"|(?:return|output|respond with)\s+(?:only\s+)?json(?:\s+only)?)"
    r"(?:\s*:?\s*\{\s*(?:\"[\w-]+\"\s*:\s*(?:整数|数字|字符串|int|number|string|null|0)\s*,?\s*)+\})?",
    re.IGNORECASE,
)


def _read_only_request(text: str) -> str:
    """Ignore only complete, compatible constraints on a read-only local query."""
    if _EXPORT.search(text):
        return text
    # Leave delimiters in place. In particular, a negated compound containing
    # another action cannot lose its negation by partial prefix matching.
    chunks = re.split(r"([,。;!?\n]|(?<!\d)\.(?=\s|$))", text)
    for i in range(0, len(chunks), 2):
        clause = chunks[i].strip()
        if _CONSTRAINT.fullmatch(clause) or _JSON_REPLY.fullmatch(clause):
            chunks[i] = ""
    return "".join(chunks)


def _has_inline_data(text: str) -> bool:
    """Do not silently replace pasted rows or snippets with granted files."""
    if "```" in text or re.search(r":[^\n,、]+[,、][^\n,、]+[,、]", text):
        return True
    lines = [s for line in text.splitlines() if (s := line.strip(" \t,。;!?.:"))]
    if len(lines) < 2:
        return False
    if any("\t" in line for line in lines):
        return True
    if re.search(r"去重|重复行|\b(?:dedup(?:licate)?|unique|duplicates?)\b", lines[0], re.I):
        return True
    return any(a.count(",") == b.count(",") > 0 for a, b in zip(lines, lines[1:], strict=False))


def _select_files(
    text: str,
    filenames: list[str],
    output: str | None,
) -> tuple[str, list[int]] | None:
    """Bind complete, unambiguous file mentions in request order, not grant order."""
    lookup: dict[str, set[int]] = {}
    for i, name in enumerate(filenames):
        path = PureWindowsPath(name)
        for alias in {path.as_posix(), str(path), path.name}:
            lookup.setdefault(alias.casefold(), set()).add(i)
    if output:
        for alias in {output, PureWindowsPath(output).as_posix()}:
            lookup.setdefault(alias.casefold(), set()).add(-1)
    chosen: list[int] = []
    if lookup:
        aliases = "|".join(re.escape(a) for a in sorted(lookup, key=len, reverse=True))
        pattern = re.compile(
            r"(?<![\w./\\-])(?:" + aliases + r")(?![\w/\\-])", re.ASCII | re.IGNORECASE
        )
        for match in pattern.finditer(text):
            indices = lookup[match[0].casefold()]
            if len(indices) != 1:
                return None
            index = next(iter(indices))
            if index != -1 and index not in chosen:
                chosen.append(index)
        text = pattern.sub(" ", text)
    if _FILE_SUFFIX.search(text):
        return None
    return text, chosen


def _ordinal(value: str) -> int:
    value = value.casefold().replace("两", "二")
    if value in _ORDINAL:
        return _ORDINAL[value]
    if value[0].isdigit():
        return int(value.rstrip("stndrh"))
    if len(value) == 1 and value in _NUMERAL:
        return _NUMERAL.index(value)
    if re.fullmatch("[一二三四五六七八九]?十[一二三四五六七八九]?", value):
        hi, lo = value.split("十")
        return _NUMERAL.index(hi or "一") * 10 + _NUMERAL.index(lo or "零")
    return 0


def _columns_in_text(text: str, columns: list[str]) -> list[tuple[int, str]]:
    """Prefer the longest matching header. Never fabricate an input column."""
    headers: dict[str, str] = {}
    for col in columns:
        norm = unicodedata.normalize("NFKC", col).casefold()
        if not norm or norm in headers:
            return []
        if norm in text:
            headers[norm] = col
    # Match on the case-folded key, execute with the original header.
    if not headers:
        return []
    parts = []
    for word in sorted(headers, key=len, reverse=True):
        left = r"(?<!\w)" if re.match(r"\w", word[0], re.ASCII) else ""
        right = r"(?!\w)" if re.match(r"\w", word[-1], re.ASCII) else ""
        parts.append(left + re.escape(word) + right)
    hits = list(re.finditer("|".join(parts), text, re.ASCII))
    return [
        (m.start(), headers[m[0]])
        for i, m in enumerate(hits)
        if not (
            m[0] in _METRICS and i + 1 < len(hits) and text[m.end() : hits[i + 1].start()].isspace()
        )
    ]


def _bound_field(text: str, mentions: list[tuple[int, str]]) -> str | None:
    marker = _GROUP.search(text)
    if marker:
        for pos, field in mentions:
            if pos >= marker.end() and not text[marker.end() : pos].strip(" \x60'\"「」“”"):
                return field
    return None


def _masked_headers(text: str, mentions: list[tuple[int, str]], placeholder: str) -> str:
    for pos, col in reversed(mentions):
        end = pos + len(unicodedata.normalize("NFKC", col).casefold())
        text = text[:pos] + placeholder + text[end:]
    return text


def _filtered_report(text: str, columns: list[str]) -> list[Plan]:
    if "#" in text:
        return []
    mentions = _columns_in_text(text, columns)
    masked = _masked_headers(text, mentions, "#").strip(" \t\r\n,;。.!?")
    compact = re.sub(r"\s+", lambda m: "\n" if "\n" in m[0] else " ", masked)
    match = _FILTERED_REPORT.fullmatch(compact)
    if not match:
        return []
    field, group, *measures = (col for _, col in mentions)
    if match["count"]:
        metric = "count"
    else:
        name = match["prefix"] or match["suffix"]
        if name in {"最大值", "最小值", "平均值"}:
            name = name[:-1]
        op = next((op for op, pat in _METRICS.items() if re.fullmatch(pat, name, re.ASCII)), None)
        if name in {"汇总", "累计"}:
            op = "sum"
        if not op or op == "count":
            return []
        metric = f"{op}:{measures[0]}"
    value = match["value"]
    # Fractional thresholds travel as exact decimal strings, as accepted
    # by the workflow's numeric ordering operators.
    predicate = {
        "op": "filter",
        "field": field,
        "cmp": _OPERATORS[match["cmp"]],
        "value": value if "." in value else int(value),
    }
    steps: list[Plan] = [
        predicate,
        {"op": "aggregate", "group_by": [group], "metrics": [metric]},
    ]
    if match["k"]:
        k = int(match["k"])
        if not 1 <= k <= 10000:
            return []
        steps.append({"op": "top_k", "field": metric, "k": k})
    return steps


def _table_steps(text: str, refs: list[str], columns: list[str], output: str | None) -> list[Plan]:
    """Compile a supported operation or decline the entire request."""
    if _FILTER.search(text):
        return _filtered_report(text, columns) if len(refs) == 1 and not output else []
    # Only remove the supported one-based convention. A second requested
    # record or conflicting origin remains ambiguous and must not be dropped.
    text = _ROW_ORIGIN.sub(" ", text)
    if re.search(
        r"原因|建议|预测|倒数|排序|去掉|排除|去年|上月|同比|环比|占比|中位|方差|标准差"
        r"|(?<!转)换成|换算|[<>≤≥]|大于|小于|高于|低于|超过|只要|小数|舍入|取整|前\s*[一二两三四五六七八九十]"
        r"|主题|样式|标题|配色|字号|字体|版式|散点图|折线图|季度"
        r"|\b(?:why|excluding|exclude|bottom|sort|median|variance|percentage|theme|title|style)\b",
        text,
        re.ASCII,
    ):
        return []
    mentions = _columns_in_text(text, columns)
    fields = list(dict.fromkeys(col for _, col in mentions))
    key = _bound_field(text, mentions)
    steps: list[Plan] = []
    matches = list(_ROW.finditer(text))
    if len(refs) == 2:
        if matches or re.search(
            r"汇总|去重|求和|分组|聚合|计数|\b(?:sum|group|count|dedup)\b", text, re.ASCII
        ):
            return []
        if re.search(
            r"对比|差异|比较|不一致|对账|\b(?:compare|diff|differences?)\b", text, re.ASCII
        ):
            if not key:
                return []
            steps.append({"op": "diff", "right": refs[1], "key": key})
        elif re.search(r"追加|纵向合并|\b(?:union|append|concatenate)\b", text, re.ASCII):
            steps.append({"op": "union", "right": refs[1]})
        elif key and re.search(r"关联|左连接|内连接|\bjoin\b", text, re.ASCII):
            how = "left" if re.search(r"左|left", text) else "inner"
            steps.append({"op": "join", "right": refs[1], "key": key, "how": how})
        else:
            return []
    elif len(refs) != 1:
        return []
    elif matches:
        if len(matches) != 1 or len(fields) != 1:
            return []
        number = _ordinal(next(n for n in matches[0].groups() if n))
        if not number or output or _EXPORT.search(text):
            return []
        steps.append({"op": "cell", "row": number - 1, "column": fields[0]})
    elif re.search(
        r"去重|删除重复行|\b(?:dedup(?:licate)?|unique|remove duplicate)\b", text, re.ASCII
    ):
        if _GROUP.search(text) and not key:
            return []
        steps.append({"op": "unique", **({"fields": [key]} if key else {})})
    else:
        if _GROUP.search(text) and not key:
            return []
        measures = [col for col in fields if col != key]
        # A header can itself be an operator ("数量", "total", "count").
        # Mask matched columns before identifying requested calculations.
        command = _masked_headers(text, mentions, " ")
        metrics = [op for op, pat in _METRICS.items() if re.search(pat, command, re.ASCII)]
        if not metrics and re.search(r"汇总|累计|\baggregate\b", text, re.ASCII):
            metrics = ["sum"]
        if not key and metrics == ["count"] and not measures:
            steps.append({"op": "count"})
        elif metrics:
            if any(m != "count" for m in metrics) and len(measures) != 1:
                return []
            if measures and metrics == ["count"]:
                return []
            values = [m if m == "count" else f"{m}:{measures[0]}" for m in metrics]
            steps.append({"op": "aggregate", "group_by": [key] if key else [], "metrics": values})
            top = re.search(r"(?:前|\btop)\s*(\d{1,7})\b", text, re.ASCII)
            if top:
                if not key or len(values) != 1 or int(top[1]) <= 0:
                    return []
                steps.append({"op": "top_k", "field": values[0], "k": int(top[1])})
    exporting = _EXPORT.search(text)
    if exporting:
        if not output:
            return []
        fmt = PureWindowsPath(output).suffix[1:].lower()
        if fmt not in {"csv", "json", "txt", "svg", "xlsx"}:
            return []
        requested = re.findall(
            r"\b(csv|json|txt|xlsx|excel|pdf|svg)\b", text[exporting.start() :], re.ASCII
        )
        if requested and ("xlsx" if requested[-1] == "excel" else requested[-1]) != fmt:
            return []
        export: Plan = {"op": "export", "path": output, "format": fmt}
        if fmt == "svg":
            aggregate = next((s for s in steps if s["op"] == "aggregate"), None)
            if not key or not aggregate or len(aggregate["metrics"]) != 1:
                return []
            export.update(x=key, y=aggregate["metrics"][0])
        steps.append(export)
    return steps


def _development(text: str, refs: list[str], names: list[str]) -> Plan | None:
    span = re.search(
        r"(?:第\s*|lines?\s+)(\d{1,12})\s*(?:行\s*)?(?:至|到|[-–~]|through|to)\s*第?\s*(\d{1,12})",
        text,
        re.ASCII | re.IGNORECASE,
    )
    if span:
        if len(refs) != 1 or not 1 <= int(span[1]) <= int(span[2]):
            return _decline("need one source and a valid line range", defer=True)
        return _call(
            "context.retrieve",
            {"paths": refs, "start_line": int(span[1]), "end_line": int(span[2])},
        )
    if re.search(r"对比|差异|比较|\b(?:compare|diff)\b", text, re.ASCII | re.IGNORECASE):
        if names and all(
            x.endswith((".py", ".js", ".ts", ".rs", ".go", ".java", ".diff", ".patch"))
            for x in names
        ):
            return _call("repo.diff", {"paths": refs})
    if re.search(
        r"失败|错误|异常|报错|日志|诊断|\b(?:fail(?:ed|ures?)?|errors?|exceptions?|logs?|diagnose)\b",
        text,
        re.ASCII | re.IGNORECASE,
    ):
        for operation, pattern in (
            ("test.diagnose", r"测试|用例|\b(?:pytest|tests?|unittest|jest)\b"),
            ("build.diagnose", r"构建|编译|打包|\b(?:build|compil\w+|linker)\b"),
            ("log.analyze", r"日志|\blogs?\b"),
        ):
            if re.search(pattern, text, re.ASCII | re.IGNORECASE):
                paths = _matching_sources(refs, names, (".log", ".out", ".err", ".jsonl", ".txt"))
                if not paths:
                    return _decline("no granted logs", defer=True)
                return _call(operation, {"paths": paths})
    # Names stay case-sensitive. A dotted identifier cannot be a file path or expression.
    symbol = re.search(
        r"(?:函数|方法|类名|定义|(?a:\b(?:symbol|method|function|class|definition of|references to)\b))"
        r"\s*:?\s*[\x60'\"]?([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)",
        text,
        re.ASCII | re.IGNORECASE,
    )
    if not symbol:
        symbol = re.search(
            r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*[\x60'\"]?\s*的?(?:定义|引用|调用方|影响范围)",
            text,
            re.ASCII,
        )
    if symbol:
        impact = re.search(r"引用|影响|调用|references|impact|callers", text, re.IGNORECASE)
        paths = _matching_sources(refs, names, (".py", ".pyi"))
        if not paths:
            return _decline("need a Python source", defer=True)
        return _call(
            "repo.impact" if impact else "repo.symbol", {"symbol": symbol[1], "paths": paths}
        )
    return None


def _matching_sources(refs: list[str], names: list[str], suffixes: tuple[str, ...]) -> list[str]:
    if not names:
        return refs
    return [ref for ref, name in zip(refs, names, strict=True) if name.endswith(suffixes)]


def _decline(reason: str, *, defer: bool = False) -> Plan:
    return {
        "decision": "DEFER" if defer else "DIRECT",
        "operation": "",
        "inputs": {},
        "reason": reason,
    }


def _call(operation: str, inputs: Plan) -> Plan:
    return {
        "decision": "COMPOSE" if len(inputs.get("steps", [])) > 1 else "LOCAL",
        "operation": operation,
        "inputs": inputs,
        "reason": "bound deterministic operation",
    }


def _has_benefit(history: dict[str, float]) -> bool:
    """Only host-supplied, matched per-success usage and success rates are comparable."""
    keys = ("direct_tokens", "atr_tokens", "direct_success", "atr_success")
    if not all(type(history.get(k)) in (float, int) and math.isfinite(history[k]) for k in keys):
        return False
    return (
        0 <= history["atr_tokens"] < history["direct_tokens"]
        and 0 <= history["direct_success"] <= history["atr_success"] <= 1
        and history["atr_success"] > 0
    )


def route_local(
    prompt: str,
    *,
    refs: list[str] | None = None,
    columns: list[str] | None = None,
    columns_by_ref: dict[str, list[str]] | None = None,
    filenames: list[str] | None = None,
    history: dict[str, float] | None = None,
    output: str | None = None,
) -> Plan:
    """Return a candidate only. The host must revalidate every reference before use."""
    if not refs or not prompt.strip() or len(prompt) > 4096:
        return _decline("no bounded local task")
    if len(set(refs)) != len(refs) or not all(refs) or (filenames and len(filenames) != len(refs)):
        return _decline("invalid input bindings", defer=True)
    if history is not None and not _has_benefit(history):
        return _decline("no measured advantage at equal quality")
    text = _read_only_request(unicodedata.normalize("NFKC", prompt).strip())
    if _has_inline_data(text):
        return _decline("inline input is separate from granted files")
    intent = analyze_prompt_intent(text)
    # Within a paired diff metric only, 删除行数 is a quantity. No bare deletion
    # instruction is ever stripped. The only allowed consumer is repo.diff.
    counts = _PATCH_TOTALS.search(text)
    command = _PATCH_TOTALS.sub(" ", text) if counts else text
    if intent.conceptual or intent.negated or _REFUSE.search(command):
        return _decline("no requested execution")
    names = [PureWindowsPath(n).name.casefold() for n in (filenames or [])]
    bound = _select_files(text, filenames or [], output)
    if bound is None:
        return _decline("file is missing or ambiguous in this scope", defer=True)
    text, chosen = bound
    if not _EXPORT.search(text):
        output = None
    if chosen:
        refs = [refs[i] for i in chosen]
        names = [names[i] for i in chosen]
    if counts:
        patches = _matching_sources(refs, names, (".diff", ".patch"))
        if output or not names or len(patches) != 1 or (chosen and len(chosen) != 1):
            return _decline("need one bound patch", defer=True)
        return _call("repo.diff", {"paths": patches})
    # A symbol called "filter" is a legitimate lookup. A numeric query
    # combined with a lookup must not silently execute just the lookup.
    normalized = text.casefold()
    filtering = _FILTER.search(normalized) and any(op in normalized for op in _OPERATORS)
    dev = None if filtering else _development(text, refs, names)
    if dev:
        return dev if output is None else _decline("cannot export this operation", defer=True)
    if re.search(r"为何|为什么|为啥|why\b", text, re.ASCII | re.IGNORECASE):
        return _decline("explanation requested")
    if (
        not chosen
        and names
        and len(refs) > 1
        and re.search(r"\bcsv\b", text, re.ASCII | re.IGNORECASE)
    ):
        refs = _matching_sources(refs, names, (".csv",))
        if not refs:
            return _decline("no granted CSV", defer=True)
    if columns_by_ref is not None:
        columns = columns_by_ref.get(refs[0], [])
    steps = _table_steps(normalized, refs, columns or [], output)
    if steps:
        return _call("workflow", {"input": refs[0], "steps": steps})
    return _decline("cannot resolve a complete local operation", defer=True)
