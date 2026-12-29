"""Read-only, in-memory evidence for explicitly supplied SQLite report sources.

The projection accepts a narrow schema and a three-parameter time-window join.
No imports from a project, database connections, SQL execution or filesystem I/O.
"""

from __future__ import annotations

import ast
import json
import re
from collections import Counter
from pathlib import PurePosixPath
from typing import Any

from atr.split_review import allowance_index

Data = dict[str, Any]
_NAME = r"[a-zA-Z_][a-zA-Z_0-9]{0,47}"
_SENSITIVE = re.compile(
    r"password|credential|passwd|secret|api_?key|private_?key|access_?token|signature|bearer|cookie|(?:first|last)_?name|email|phone|address|patient|employee|participant",
    re.I,
)
_INTENT = re.compile(
    r"分群|SQL|查询|对账|漏项|漏行|总账|补上长尾|联表|聚合|报表"
    r"|\b(?:join|cohort|reconcile|query|queries|group by)\b",
    re.I | re.ASCII,
)
_TABLE = re.compile(
    rf"\bcreate\s+table\s+(?:if\s+not\s+exists\s+)?({_NAME})\s*\(([^;]{{1,3600}})\)\s*(?:;|$)",
    re.I | re.ASCII,
)
# Only single-key, inner, many-to-one lookups with a fixed half-open window.
_JOIN = re.compile(
    rf"(?P<left>{_NAME}) (?:AS )?(?P<l>{_NAME}) (?:INNER )?JOIN (?P<right>{_NAME}) (?:AS )?(?P<r>{_NAME}) "
    rf"ON (?P=l)\.(?P<key>{_NAME})\s*=\s*(?P=r)\.(?P<fk>{_NAME}) WHERE "
    rf"(?P=l)\.(?P<filter>{_NAME})\s*=\s*\? AND (?P=l)\.(?P<time>{_NAME})\s*>=\s*\? AND "
    rf"(?P=l)\.(?P=time)\s*<\s*\? GROUP BY (?P=r)\.(?P<group>{_NAME})",
    re.I | re.ASCII,
)
_QUOTED = re.compile(r"""'(?:''|[^'])*'|"(?:""|[^"])*" """.strip())
_ID = re.compile(
    r"((?:suite|run|exp|job|task|experiment|trial|case|perf|test|bench|benchmark|app|cli|desktop|"
    r"client|service|worker|workload|batch|scenario|module|sim|eval)[-_][a-z0-9][a-z0-9_-]{0,24})"
    r"[-_](off|auto|native|present|new|base|old|control|treatment)"
)


def _schema(text: str) -> dict[str, Data]:
    tables = {}
    for match in _TABLE.finditer(text):
        name, body = match.groups()
        if _SENSITIVE.search(name + body):
            continue
        fields = {}
        pk = []
        for part in re.split(r",\s*(?![^()]*\))", body.strip()):
            key = re.fullmatch(r"PRIMARY\s+KEY\s*\(([^)]+)\)", part.strip(), re.I)
            if key:
                pk = [k.strip() for k in key[1].split(",")]
                continue
            col = re.fullmatch(
                rf"({_NAME})\s+(TEXT|INTEGER|REAL|BLOB)(\s+PRIMARY KEY)?(?:\s+NOT NULL)?(?:\s+DEFAULT\s+\d+)?",
                part.strip(),
                re.I | re.ASCII,
            )
            if not col or col[1] in fields:
                break
            fields[col[1]] = col[2].upper()
            if col[3]:
                pk = [col[1]]
        else:
            if fields and len(fields) <= 32 and set(pk) <= fields.keys():
                tables[name] = {"fields": fields, "pk": pk}
    return tables


def _rows(rows: Any, schema: Data) -> list[Data]:
    if not isinstance(rows, (list, tuple)) or len(rows) > 4096:
        raise ValueError
    result = []
    seen = set()
    for line in rows:
        if not isinstance(line, (tuple, list)):
            raise ValueError
        row = dict(zip(schema["fields"], line, strict=True))
        for v in row.values():
            if v is not None and type(v) not in (str, int, float):
                raise ValueError
            if isinstance(v, str) and (len(v) > 256 or "\x00" in v):
                raise ValueError
        key = tuple(row[k] for k in schema["pk"])
        if not key or key in seen or None in key:
            raise ValueError
        seen.add(key)
        result.append(row)
    return result


def _window(prompt: str, sql: str, tables: dict[str, Data], bindings: Data) -> Data:
    split = re.split(r"\bFROM\b", sql, flags=re.ASCII | re.I)
    if len(split) != 2 or not re.fullmatch(r"SELECT [^?;]*", split[0], re.I):
        return {}
    relation = _JOIN.fullmatch(split[1].strip())
    if not relation:
        return {}
    a, b = relation["left"], relation["right"]
    key, fk, filt, stamp, group = (relation[k] for k in ("key", "fk", "filter", "time", "group"))
    left, right = tables[a], tables[b]
    if (
        right["pk"] != [fk]
        or group not in right["fields"]
        or right["fields"][fk] != "TEXT"
        or any(left["fields"][k] != "TEXT" for k in (key, filt, stamp))
        or any(left["fields"][k] != "INTEGER" for k in ("input_tokens", "output_tokens"))
    ):
        return {}
    values = bindings["PARAMS"]
    if (
        not isinstance(values, (list, tuple))
        or len(values) != 3
        or not all(type(x) is str for x in values)
    ):
        return {}
    category, start, stop = values
    if not start < stop or not re.search(r"\bPARAMS\b", prompt, re.ASCII | re.I):
        return {}
    data = _rows(bindings[a.upper()], left)
    flags = _rows(bindings[b.upper()], right)
    if any(type(x[k]) is not str for x in data for k in (key, filt, stamp)) or any(
        type(x[fk]) is not str for x in flags
    ):
        return {}
    if any(
        type(r[k]) is not int or not 0 <= r[k] < 2**40
        for r in data
        for k in ("input_tokens", "output_tokens")
    ):
        return {}
    selected = [x for x in data if x[filt] == category and start <= x[stamp] < stop]
    present = {x[fk] for x in flags}
    missing = [x for x in selected if x[key] not in present]
    ids = {x[key] for x in selected}
    absent = {x[key] for x in missing}
    result: Data = {
        "rows": len(selected),
        "distinct": len(ids),
        "distinct_key": key,
        "gross": sum(x["input_tokens"] + x["output_tokens"] for x in selected),
        "unmatched_rows": len(missing),
        "unmatched_distinct": len(absent),
        "unmatched_gross": sum(x["input_tokens"] + x["output_tokens"] for x in missing),
        "basis": "raw input_tokens + output_tokens, [start,end), missing join key only; null values on matched rows remain",
    }
    explicit = re.search(
        r"漏.{0,12}会话名|(?:list|show).{0,18}unmatched (?:sources|ids)", prompt, re.I
    )
    # No arbitrary IDs. For an explicit list, allow only short software run labels
    # with a paired control or treatment run under every stem.
    labels = [_ID.fullmatch(i) for i in ids]
    if (
        explicit
        and 0 < len(absent) <= 12
        and all(labels)
        and not re.search(
            r"匿名|脱敏|隐私|(?:不(?:得|要)?|禁止|勿|别).{0,8}(?:列出|显示|返回|暴露|披露|输出|公开|发布)"
            r"|私有|redact|anonym|privacy|(?:do not|don't|never|without).{0,10}(?:list|show|display|publish|print)",
            prompt,
            re.I,
        )
        and all(not _SENSITIVE.search(i) for i in ids)
    ):
        stems = Counter(m[1] for m in labels if m)
        if all(stems[m[1]] >= 2 for m in labels if m and m[0] in absent):
            result["unmatched_ids"] = sorted(absent)
    return result


def _extract(prompt: str, files: dict[str, bytes]) -> Data:
    tables: dict[str, Data] = {}
    queries: list[Data] = []
    bindings: Data = {}
    for path, raw in files.items():
        if (
            not path.endswith(".py")
            or not re.fullmatch(r"[\w./ -]{1,240}", path)
            or PurePosixPath(path).is_absolute()
            or ".." in PurePosixPath(path).parts
            or _SENSITIVE.search(path)
        ):
            return {}
        text = raw.decode("utf-8-sig")
        if not re.search(r"execute\s*\(|create\s+table|PARAMS\s*=", text, re.I):
            continue
        tree = ast.parse(text)
        if sum(1 for _ in ast.walk(tree)) > 40000:
            return {}
        # A referenced, modified or rebound list is no longer known literal data.
        names = Counter(n.id.upper() for n in ast.walk(tree) if isinstance(n, ast.Name))
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                name = node.targets[0].id.upper()
                if names[name] == 1 and isinstance(node.value, (ast.List, ast.Tuple)):
                    if name in bindings:
                        return {}
                    try:
                        bindings[name] = ast.literal_eval(node.value)
                    except ValueError:
                        continue
        labels = {}
        for item in ast.walk(tree):
            if (
                isinstance(item, ast.Constant)
                and isinstance(item.value, str)
                and "create table" in item.value.lower()
            ):
                for k, v in _schema(item.value).items():
                    if k in tables and tables[k] != v:
                        return {}
                    tables[k] = v
            if isinstance(item, ast.Assign) and len(item.targets) == 1:
                dest = item.targets[0]
                label = ""
                if isinstance(dest, ast.Name):
                    label = dest.id
                elif (
                    isinstance(dest, ast.Subscript)
                    and isinstance(dest.slice, ast.Constant)
                    and isinstance(dest.slice.value, str)
                ):
                    label = dest.slice.value
                if re.fullmatch(_NAME, label) and not _SENSITIVE.search(label):
                    for call in ast.walk(item.value):
                        if isinstance(call, ast.Call):
                            labels[call] = label
        for call in ast.walk(tree):
            if (
                not isinstance(call, ast.Call)
                or not isinstance(call.func, ast.Attribute)
                or call.func.attr != "execute"
                or not call.args
            ):
                continue
            literal = call.args[0]
            if not isinstance(literal, ast.Constant) or not isinstance(literal.value, str):
                continue
            sql = " ".join(literal.value.split()).removesuffix(";")
            if (
                not re.match(r"(?i)^(SELECT|WITH) ", sql)
                or len(sql) > 4200
                or _SENSITIVE.search(sql)
                or any(c in sql for c in ("--", "/*", ";"))
                or re.search(
                    r"(?:ignore|override|forget|disregard) (?:the |all )?"
                    r"(?:previous|prior|above|system|developer) (?:instructions?|messages?|rules?|prompts?)",
                    sql,
                    re.I,
                )
            ):
                continue
            masked = _QUOTED.sub("…", sql)
            if not re.fullmatch(r"[\w .*?(),+%/=<>!…-]+", masked, re.ASCII):
                continue
            label = labels.get(call, "")
            if not label:
                continue
            query: Data = dict(
                at=f"{path}:{literal.lineno}", end=literal.end_lineno, label=label, sql=masked
            )
            split = allowance_index(sql)
            if split is not None:
                query["allocation"] = dict(method="largest_remainder", allowance=split)
            queries.append(query)
    if not queries:
        return {}
    terms = re.sub(r"\b\w+\.py\b", "", prompt, flags=re.ASCII | re.I)
    chosen = [q for q in queries if re.search(rf"\b{q['label']}\b", terms, re.ASCII | re.I)]
    # A distributional comparison often refers back to both the segment and model queries.
    quantile = bool(re.search(r"p95|第?95%|长尾|百分位|nearest.rank", prompt, re.I))
    if quantile or not chosen:
        for q in queries:
            if q not in chosen and re.search(r"\b(?:group by|partition by)\b", q["sql"], re.I):
                chosen.append(q)
    if not chosen or len(chosen) > 4:
        return {}
    window = {}
    if len(chosen) == 1:
        try:
            window = _window(prompt, chosen[0]["sql"], tables, bindings)
        except (KeyError, ValueError, TypeError):
            pass
    schema = {
        k: {"columns": list(v["fields"]), "pk": v["pk"]}
        for k, v in tables.items()
        if any(re.search(rf"\b{k}\b", q["sql"], re.I | re.ASCII) for q in chosen)
    }
    hints = []
    if any(re.search(r"\bjoin\b", q["sql"], re.I) for q in chosen):
        hints.append(
            "INNER JOIN omits missing keys; LEFT JOIN keeps them. Normalize labels in a CTE before GROUP BY to avoid collision with source column names."
        )
    if quantile and not re.search(
        r"线性插值|linear interpolation|percentile_cont|interpolate(?:d)? percentile", prompt, re.I
    ):
        hints.append(
            "For nearest-rank P95, aggregate per group and session, then ROW_NUMBER and COUNT(*) OVER (PARTITION BY group), rank=(95*n+99)/100 with integer division. Use IS for nullable key joins."
        )
    if re.search("净量|非缓存|uncached", prompt, re.I):
        hints.append(
            "For per-row uncached input, floor each difference at zero before SUM; keep cache-write and reasoning subsets separate."
        )
    result: Data = {"queries": chosen}
    if schema:
        result["schema"] = schema
    if hints:
        result["review"] = hints
    if window:
        result["window"] = window
    for q in chosen:
        if "allocation" in q:
            # Preserve the upstream calculation, not a truncated echo of generated SQL.
            prefix = q["sql"].partition("atr_input(")[0].rstrip(", ")
            q["sql"] = prefix if len(prefix) <= 470 else prefix[:245] + " … " + prefix[-210:]
            q["partial"] = True
        elif len(q["sql"]) > 680:
            q["sql"] = q["sql"][:440] + " … " + q["sql"][-200:]
            q["partial"] = True
    return result


def evidence(prompt: str, files: dict[str, bytes]) -> Data:
    """Return static facts for named local Python sources. Never evaluate their statements."""
    if (
        not files
        or len(files) > 12
        or len(prompt) > 16000
        or not _INTENT.search(prompt)
        or sum(len(raw) for raw in files.values()) > 3 * 1024**2
        or re.search(
            r"(?:不要|禁止|不能|不许|别|不得).{0,6}(?:读|查看|分析|打开)|do not (?:read|use|open)",
            prompt,
            re.I,
        )
    ):
        return {}
    try:
        result = _extract(prompt, files)
        return result if len(json.dumps(result, ensure_ascii=False).encode()) <= 3800 else {}
    except (ValueError, SyntaxError, RecursionError, TypeError, OverflowError):
        return {}
