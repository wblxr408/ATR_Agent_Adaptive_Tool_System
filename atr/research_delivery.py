"""Generate coupled local manuscript and presentation artifacts for an approved table."""

from __future__ import annotations

import hashlib
import html
import os
import re
import sqlite3
import stat
import tempfile
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from atr.errors import ATRError
from atr.local_workflows import LocalWorkflows
from atr.models import Json, canonical
from atr.policy import is_link
from atr.security.projection import EnhancedRedactor

_COLORS = {"blue": "175BA5", "green": "076454", "purple": "6841A6"}
_MAX_ROWS = 200
_PAGE = 8
_VERSION = "research-v2"
_INVALID = re.compile(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069\ufffe\uffff]")


def _check(condition: object, code: str) -> None:
    if not condition:
        raise ATRError(code, "Research delivery unavailable")


def _success(result: Json) -> Json:
    _check(result["status"] == "succeeded", result.get("error", "permission_denied"))
    return result


def _width(value: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in {"W", "F"} else 1 for c in value)


def _escape(value: str) -> str:
    return re.sub(r"([\\|*_\[\]~\x60])", r"\\\1", html.escape(value, quote=False))


@dataclass(frozen=True)
class _Report:
    title: str
    columns: list[str]
    rows: list[list[str]]
    metrics: list[str]
    excluded_rows: int

    @property
    def slides(self) -> int:
        return (len(self.rows) + _PAGE - 1) // _PAGE

    def observation(self) -> str:
        """Quote extrema exactly, with no rounding or inference about significance."""
        sentence = f"结果表包含 {len(self.rows)} 条记录，共 {len(self.columns)} 列。"
        if self.excluded_rows:
            sentence += f"清洗排除 {self.excluded_rows} 行。"
        for field in self.metrics or self.columns:
            if not self.metrics and field.casefold() in {
                "id",
                "index",
                "编号",
                "year",
                "年份",
                "序号",
            }:
                continue
            i = self.columns.index(field)
            cells = [row[i] for row in self.rows]
            if not all(
                re.fullmatch(r"[-+]?(?:0|[1-9]\d*)(?:\.\d+)?(?:[Ee][+-]?\d+)?", s) for s in cells
            ):
                continue
            try:
                low, high = min(cells, key=Decimal), max(cells, key=Decimal)
            except InvalidOperation:
                continue
            phrase = (
                f"{field} 为 {low}。"
                if len(cells) == 1
                else f"{field} 的最小值为 {low}，最大值为 {high}。"
            )
            if _width(sentence + phrase) <= 116:
                return sentence + phrase
        return sentence

    def markdown(self) -> bytes:
        lines = [
            "# " + _escape(self.title),
            "",
            _escape(self.observation()),
            "",
            "| " + " | ".join(map(_escape, self.columns)) + " |",
            "| " + " | ".join(["---"] * len(self.columns)) + " |",
        ]
        lines.extend("| " + " | ".join(map(_escape, row)) + " |" for row in self.rows)
        return ("\n".join(lines) + "\n").encode()


def _load(flow: LocalWorkflows, ref: str, title: str) -> _Report:
    columns: list[str] = _success(flow.validate(ref))["columns"]
    _check(1 <= len(columns) <= 6, "table_too_wide")
    redactor = EnhancedRedactor()
    _check(redactor.text(title) == title, "sensitive_data")
    fields = dict.fromkeys(columns, "field")
    _check(redactor.data(fields) == fields, "sensitive_data")
    rows: list[list[str]] = []
    while True:
        page = _success(flow.inspect(ref, offset=len(rows), limit=_MAX_ROWS))
        _check(columns == page["summary"]["columns"], "input_changed")
        _check((page["total_rows"] or 0) <= _MAX_ROWS, "table_too_large")
        rows.extend([row[name] for name in columns] for row in page["rows"])
        _check(len(rows) <= _MAX_ROWS, "table_too_large")
        if not page["truncated"]:
            break
        _check(page["rows"] and len(rows) < _MAX_ROWS, "table_too_large")
    _check(rows, "empty_table")
    _check(page["total_rows"] in (None, len(rows)), "input_changed")
    # Keep the handoff legible. Large raw datasets must first be projected/aggregated.
    for row in [columns, *rows]:
        for cell in row:
            _check(not _INVALID.search(cell), "invalid_cell")
            _check(_width(cell) <= 80 // len(columns), "cell_too_large")
            _check(redactor.text(cell) == cell, "sensitive_data")
    metadata = page["summary"]
    metrics = metadata.get("metrics", [])
    _check(set(metrics).issubset(columns), "result_mismatch")
    return _Report(title, columns, rows, metrics, metadata.get("excluded_rows", 0))


def _slides(report: _Report, theme: str) -> bytes:
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.slide import Slide
    from pptx.util import Inches, Pt

    deck = Presentation()
    deck.slide_width = Inches(13.333)
    deck.slide_height = Inches(7.5)
    deck.core_properties.title = report.title
    accent = RGBColor.from_string(_COLORS[theme])
    ink = RGBColor.from_string("1D3447")

    def label(slide: Slide, text: str, top: float, size: int, *, bold: bool = False) -> None:
        shape = slide.shapes.add_textbox(Inches(0.68), Inches(top), Inches(11.96), Inches(0.65))
        frame = shape.text_frame
        frame.margin_left = frame.margin_top = 0
        p = frame.paragraphs[0]
        p.text = text
        p.font.name = "Microsoft YaHei"
        p.font.size = Pt(size)
        p.font.bold = bold
        p.font.color.rgb = ink if bold else accent

    for i in range(report.slides):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        label(slide, report.title, 0.34, 26, bold=True)
        label(slide, report.observation(), 1.04, 13)
        start = i * _PAGE
        page = [report.columns, *report.rows[start : start + _PAGE]]
        table = slide.shapes.add_table(
            len(page),
            len(report.columns),
            Inches(0.68),
            Inches(1.72),
            Inches(11.96),
            Inches(len(page) * 0.54),
        ).table
        for r, row in enumerate(page):
            for c, value in enumerate(row):
                cell = table.cell(r, c)
                cell.fill.solid()
                cell.fill.fore_color.rgb = (
                    accent if r == 0 else RGBColor.from_string("F0F4F8" if r % 2 else "FFFFFF")
                )
                cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                cell.text = value
                p = cell.text_frame.paragraphs[0]
                p.alignment = PP_ALIGN.LEFT if c == 0 else PP_ALIGN.RIGHT
                p.font.name = "Microsoft YaHei"
                p.font.size = Pt(15 if len(report.columns) <= 4 else 13)
                p.font.bold = r == 0
                p.font.color.rgb = RGBColor.from_string("FFFFFF") if r == 0 else ink
        label(
            slide,
            f"第 {start + 1}–{start + len(page) - 1} 条记录    /    {i + 1} · {report.slides}",
            6.92,
            11,
        )
    data = BytesIO()
    deck.save(data)
    # Reopen the actual OOXML tables to ensure all displayed cells survived serialization.
    check = Presentation(BytesIO(data.getvalue()))
    visible: list[list[str]] = []
    for sheet in check.slides:
        tables = [s.table for s in sheet.shapes if s.has_table]
        _check(len(tables) == 1, "result_mismatch")
        values = [[cell.text for cell in row.cells] for row in tables[0].rows]
        _check(values[0] == report.columns, "result_mismatch")
        visible.extend(values[1:])
    _check(visible == report.rows, "result_mismatch")
    return data.getvalue()


def _state(path: Path) -> str:
    info = path.lstat()
    _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "output_changed")
    _check(info.st_size <= 8 * 1024 * 1024, "output_changed")
    # Bind the trusted release record to the exact document, including styling.
    # File timestamps alone cannot detect in-place edits on restored backups.
    with path.open("rb") as f:
        _check(os.path.samestat(info, os.fstat(f.fileno())), "output_changed")
        identity = hashlib.file_digest(f, "sha256").hexdigest()
    return canonical([info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, identity])


def _publish(path: Path, data: bytes) -> str:
    # A same-volume link publishes the complete file only if nobody owns the target.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        temp.write_bytes(data)
        os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return _state(path)


def _write(flow: LocalWorkflows, ref: str, report: _Report, theme: str) -> Json:
    key = uuid5(NAMESPACE_URL, canonical([_VERSION, ref, report.title])).hex
    stem = f"{_VERSION}-{key}"
    paths = {
        "markdown": flow.root / f"{stem}.md",
        "pptx": flow.root / f"{stem}-{theme}.pptx",
    }
    reused = []
    created: dict[Path, str] = {}
    ledger = flow.root / f"{_VERSION}.sqlite3"
    _check(not is_link(ledger), "output_changed")
    try:
        with closing(sqlite3.connect(ledger, timeout=25)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS files(name TEXT PRIMARY KEY,state TEXT)")
            for kind, path in paths.items():
                previous = db.execute(
                    "SELECT state FROM files WHERE name=?", (path.name,)
                ).fetchone()
                if previous:
                    _check(path.is_file() and _state(path) == previous[0], "output_changed")
                    reused.append(kind)
                    continue
                _check(not path.exists() and not is_link(path), "output_changed")
                payload = report.markdown() if kind == "markdown" else _slides(report, theme)
                _success(flow.validate(ref))
                _check(len(payload) <= flow._budget(), "storage_limit")
                created[path] = _publish(path, payload)
                db.execute("INSERT INTO files VALUES (?,?)", (path.name, created[path]))
            _success(flow.validate(ref))
            _check(paths["markdown"].read_bytes() == report.markdown(), "result_mismatch")
    except BaseException:
        for path, state in created.items():
            if path.is_file() and _state(path) == state:
                path.unlink()
        raise
    return {
        "status": "succeeded",
        "markdown_path": str(paths["markdown"]),
        "pptx_path": str(paths["pptx"]),
        "row_count": len(report.rows),
        "slide_count": report.slides,
        "reused": reused,
    }


def deliver(flow: LocalWorkflows, result_ref: str, *, title: str, theme: str = "blue") -> Json:
    """Local host API. Filesystem paths must not cross the model boundary."""
    try:
        _check(
            isinstance(title, str)
            and title.strip()
            and not _INVALID.search(title)
            and _width(title) <= 46,
            "invalid_title",
        )
        _check(isinstance(theme, str) and theme in _COLORS, "invalid_theme")
        report = _load(flow, result_ref, title)
        return _write(flow, result_ref, report, theme)
    except ATRError as e:
        return {"status": "failed", "error": e.code}
    except ImportError:
        return {"status": "failed", "error": "research_extra_required"}
    except (OSError, sqlite3.Error, ValueError):
        return {"status": "failed", "error": "delivery_unavailable"}
