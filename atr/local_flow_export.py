"""Typed exports. Only the host publishes staged output; labels never become SVG markup."""

from __future__ import annotations

import csv
import tempfile
from collections.abc import Callable
from decimal import Decimal
from html import escape
from importlib import import_module
from itertools import islice
from typing import Any, Protocol

from atr.errors import ATRError
from atr.local_data import Table, fields, number, require
from atr.models import Json, canonical


class Writer(Protocol):
    def write(self, text: str, /) -> int: ...


def _chart(source: Table, spec: Json, handle: Writer) -> int:
    x, y = fields([spec["x"], spec["y"]], source.columns)
    title = spec.get("title", y)
    require(isinstance(title, str) and len(title) <= 128)
    rows = list(islice(source.rows(), 101))
    require(0 < len(rows) <= 100, "chart_limit")
    data = [(r[x], r[y], number(r[y])) for r in rows]
    labels = [title, *(r[0] for r in data), *(r[1] for r in data)]
    require(all(len(s) <= 128 and all(c.isprintable() for c in s) for s in labels), "invalid_label")
    low = min([Decimal(0), *(r[2] for r in data)])
    high = max([Decimal(0), *(r[2] for r in data)])
    scale = Decimal(480) / (high - low or 1)
    zero = 285 - low * scale
    height = 94 + 33 * len(data)
    handle.write(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="{height}" '
        f'viewBox="0 0 1000 {height}" role="img">'
        f"<title>{escape(title)}</title>"
        '<rect width="100%" height="100%" fill="white"/>'
        '<g font-family="Segoe UI, sans-serif" font-size="15" fill="#163044">'
        f'<text x="24" y="32" font-size="20" font-weight="600">{escape(title)}</text>'
        f'<line x1="{zero:.2f}" x2="{zero:.2f}" y1="53" y2="{height - 32}" '
        'stroke="#97aeb8"/>'
    )
    for i, (label, value, n) in enumerate(data):
        pos = 72 + 33 * i
        start = min(zero, zero + n * scale)
        color = "#b24631" if n < 0 else "#21786e"
        handle.write(
            f'<text x="24" y="{pos}">{escape(label)}</text>'
            f'<rect x="{start:.2f}" y="{pos - 14}" width="{abs(n) * scale:.2f}" '
            f'height="16" fill="{color}"/>'
            f'<text x="792" y="{pos}">{escape(value)}</text>'
        )
    handle.write("</g></svg>")
    return len(data)


def workbook(source: Table, handle: Any) -> int:
    """Export lossless text cells. Do not interpret formulas, numbers or links from CSV."""
    try:
        lib = import_module("xlsxwriter")
    except ImportError as exc:
        raise ATRError("missing_extra", "install the research extra") from exc
    count = 0
    with tempfile.TemporaryDirectory(dir=source.path.parent) as tmp:
        options = {
            "constant_memory": True,
            "tmpdir": tmp,
            "strings_to_formulas": False,
            "strings_to_urls": False,
            "strings_to_numbers": False,
        }
        try:
            with lib.Workbook(handle, options) as book:
                sheet = book.add_worksheet("Data")
                header = book.add_format(
                    {"bold": True, "bg_color": "#134C5A", "font_color": "#FFFFFF"}
                )
                sheet.freeze_panes(1, 0)
                sheet.set_column(0, len(source.columns) - 1, 22)
                for i, field in enumerate(source.columns):
                    require(sheet.write_string(0, i, field, header) == 0, "xlsx_limit")
                for count, row in enumerate(source.rows(), 1):
                    for i, key in enumerate(source.columns):
                        require(sheet.write_string(count, i, row[key]) == 0, "xlsx_limit")
                if count:
                    sheet.autofilter(0, 0, count, len(source.columns) - 1)
        except lib.exceptions.XlsxWriterException as exc:
            raise ATRError("xlsx_error", "workbook error") from exc
    return count


def render(source: Table, spec: Json, handle: Writer, check_size: Callable[[], None]) -> int:
    kind = spec["format"]
    if kind == "svg":
        count = _chart(source, spec, handle)
        check_size()
        return count
    if kind == "csv":
        writer = csv.writer(handle)
        writer.writerow(source.columns)
    elif kind == "json":
        handle.write("[")
    elif kind == "txt":
        require(len(source.columns) == 1, "invalid_fields")
    else:
        raise ValueError("unknown export format")
    count = 0
    for i, row in enumerate(source.rows()):
        count += 1
        if kind == "csv":
            writer.writerow(row[c] for c in source.columns)
        elif kind == "json":
            handle.write(("," if i else "") + canonical(row))
        else:
            handle.write(row[source.columns[0]] + "\n")
        if i % 256 == 0:
            check_size()
    if kind == "json":
        handle.write("]")
    check_size()
    return count
