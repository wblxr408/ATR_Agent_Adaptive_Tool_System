"""Transfer verified transformations between explicitly named tasks, never run user code."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atr import adaptive
from atr.prompt_hook import _EXCLUDE, _named_files, _unsafe
from atr.recipe_store import Evidence, adapter, fingerprint, schema, snapshot

type Row = dict[str, Any]

_SIGNAL = re.compile(r"(?:示例|样例|范例|照着|参照|仿照|复用|沿用|example|reuse|as before)", re.I)
_TASK = re.compile(r"迁移|汇总|migrat(?:e|ion)|summari[sz]e", re.I)
_NO = re.compile(
    r"(?:不|别|勿|禁止|无需|避免|拒绝|跳过|暂缓|先别)[^，。！？;,.\n]{0,14}"
    r"(?:学|推|记|存|沿用|复用|留|迁移|汇总|操作|动|变更|处理|规则|示例|自动)"
    r"|(?:只|仅|先)(?:讨论|评估|咨询|解释|问|给思路)|(?:能否|是否|可以吗|可不可以)"
    r"|\b(?:no|never|don't|do not|avoid|without|discussion only|could we|can we)\b",
    re.I | re.ASCII,
)


def requested(text: str) -> bool:
    return bool(_TASK.search(text) and _SIGNAL.search(text))


def declined(text: str) -> bool:
    if not requested(text):
        return False
    # Authorize a straight replay only. A new objective must be resolved by
    # the host itself, even if an old workflow happens to fit the table.
    from atr.prompt_hook import _OUTPUT, _PATH

    matches = list(_PATH.finditer(text))
    if _NO.search(text) or not matches or any(_OUTPUT.search(text[: m.start()]) for m in matches):
        return True
    words = _PATH.sub(" FILE ", text)
    remaining = re.sub(
        r"跨列复用|跨字段复用|沿用|复用|之前|先前|上次|上轮|已验证|验证过|核准|已确认|"
        r"旧版|原来|既有|示例|样例|范例|规则|方法|流程|参照|根据|参考|按照|照着|仿照|示范|"
        r"应用到|帮我|请|将|把|对|给|和|与|的|做|执行|进行|自动|迁移|汇总|新数据|新文件|文件|"
        r"\b(?:python|csv|api|file|please|use|using|the|and|to|from|example|verified|previous|"
        r"method|workflow|as before|reuse|migrat(?:e|ion)|summari[sz]e)\b|[，,。.:：、\s！!]+",
        "",
        words,
        flags=re.I | re.ASCII,
    )
    return bool(
        remaining.strip()
        or not re.search(
            r"(?:迁移|汇总|migrate|summari[sz]e)\s*(?:新文件|新数据|文件|the)?\s*$",
            text[: matches[-1].start()],
            re.I,
        )
    )


def domain(files: dict[str, bytes], text: str = "") -> str:
    if len(files) not in (1, 3):
        return ""
    for ext, task, kind in (
        (".py", r"迁移|migrat", "python"),
        (".csv", r"汇总|summari", "research"),
    ):
        if all(n.lower().endswith(ext) for n in files) and (
            not text or re.search(task, text, re.I)
        ):
            return kind
    return ""


@dataclass
class Trial:
    kind: str
    program: Row
    result: bytes
    basis: str
    evidence: Evidence

    def report(self, preview: bool) -> Row:
        if not self.result:
            return {}
        info: Row = dict(inferred=True, basis=self.basis, program=self.program, verified=True)
        if len(json.dumps(info)) > 1800:
            del info["program"]
            info["program_omitted"] = True
        if preview:
            if len(self.result) <= 1800:
                info["output"] = self.result.decode("utf-8-sig")
            if "output" not in info or len(json.dumps(info)) > 2600:
                info.pop("output", None)
                info.update(preview_omitted=True, output_bytes=len(self.result))
        return info

    def commit(self, db: sqlite3.Connection, now: float, *, thread: str, turn: str) -> bool:
        return self.evidence.commit(db, now, thread, turn, self.program)


def evaluate(
    home: Path | None, files: dict[str, bytes], *, text: str = "", reuse: bool = False
) -> Trial | None:
    from atr import recipe_transfer

    kind = domain(files, text)
    if not kind or (
        text and len(files) == 1 and not re.search("复用|沿用|reuse|as before", text, re.I)
    ):
        return None
    module = adapter(kind)
    state = snapshot(home, kind, time.time())
    sample = reference = columns = ""
    current = None
    parents: tuple[str, ...] = ()
    if len(files) == 3:
        before, after, raw = files.values()
        program = module.learn(before, after)
        if program:
            if not module.validate(program) or not module.verify(program, before, after):
                return None
            columns = schema(kind, before)
            current = state.candidates.get(adaptive.key(module.family(program), columns))
            basis = "revised" if current and current.program != program else "synthesized"
            sample, reference = fingerprint(kind, before), fingerprint(kind, after)
        elif (
            kind == "research"
            and (reuse or re.search("跨(?:列|字段)复用", text))
            and (selection := recipe_transfer.calibrate(state, before, after))
        ):
            program, parents, basis = selection
        else:
            rejected = recipe_transfer.contradicted(state, before, after)
            if rejected:
                return Trial(kind, {}, b"", "contradiction", Evidence(state, "", rejected=rejected))
            return None
    else:
        raw = next(iter(files.values()))
        selection = recipe_transfer.select(state, raw)
        if not selection:
            return None
        program, parents, basis = selection
    result = module.apply(program, raw)
    if not result or not module.verify(program, raw, result) or _unsafe(result.decode("utf8")):
        if current and current.program != program:
            return Trial(
                kind, {}, b"", "contradiction", Evidence(state, "", rejected=(current.digest,))
            )
        return None
    evidence = Evidence(state, fingerprint(kind, result), sample, reference, parents, columns)
    return Trial(kind, program, result, basis, evidence)


def deliver(args: Any, root: Path, files: dict[str, bytes]) -> Row:
    receipt = getattr(args, "_receipt", None)
    if not receipt and adaptive._home() is not None:
        return {}
    name = args.o
    if name and (
        not re.fullmatch(r"[\w-][\w. -]{0,100}\.(?:py|csv)", name)
        or Path(name).suffix != Path(next(iter(files))).suffix
        or _EXCLUDE.search(name)
        or Path(name).is_reserved()
        or Path(name).stem.lower()
        in {"__init__", "__main__", "sitecustomize", "usercustomize", "conftest", "setup"}
    ):
        return {}
    trial = evaluate(receipt[0] if receipt else None, files, reuse=args.reuse)
    if not trial or _named_files(root, list(files)) != files:
        return {}
    report = trial.report(not name)
    if _unsafe(json.dumps(report, ensure_ascii=False, allow_nan=False)):
        return {}

    def publish() -> Row:
        if not report:
            return {}
        if _named_files(root, list(files)) != files:
            raise ValueError("changed source")
        if name:
            with (root / name).open("x+b") as out:
                out.write(trial.result)
                out.seek(0)
                if out.read(len(trial.result) + 1) != trial.result:
                    raise ValueError("readback mismatch")
                args._output_bytes = trial.result
            report["readback_bytes"] = len(trial.result)
        return report

    if not receipt:
        return publish()
    with adaptive.connect(receipt[0], create=False) as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(
            "SELECT 1 FROM runs WHERE thread=? AND turn=? AND closed=0 AND expected LIKE 'wb3:%'",
            receipt[1:3],
        ).fetchone() or not trial.commit(db, time.time(), thread=receipt[1], turn=receipt[2]):
            return {}
        return publish()
