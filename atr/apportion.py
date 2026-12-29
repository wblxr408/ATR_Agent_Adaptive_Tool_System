"""Emit a read-only largest-remainder allocation for SQLite. No file or database I/O."""

from __future__ import annotations

import re


def statement(
    source: str, group: str, part: str, weight: str, index: int | str, output: str
) -> str:
    """One nonnegative integer weight per (group, part), ordered by part on ties.

    Use comma-separated group columns, including nullable keys. The deductible
    is either a positional parameter (1..32) or a nonnegative integer column
    constant within each group. In the latter case a missing, inconsistent or
    invalid value suppresses the whole result to avoid publishing partial bills.

    Both the per-group sum and the deductible must fit a signed 64-bit integer.
    For target b, total n and weight x, keep b*x = n*q + r + f*w.
    Subtract one from odd f, or halve even f and double w modulo n.
    Test carry by subtraction before any addition. This avoids even intermediate
    products outside the integer range. Zero-total groups terminate immediately.
    """
    groups = [s.strip(" ") for s in group.split(",")]
    names = [source, *groups, part, weight, output]
    if isinstance(index, str):
        names.append(index)
    elif type(index) is not int or not 1 <= index <= 32:
        raise ValueError("Use an integer parameter index from 1 to 32 or a credit column")
    if (
        any(
            not isinstance(s, str)
            or not re.fullmatch(r"[a-zA-Z_]\w{0,47}", s, re.ASCII)
            or s.lower().startswith("atr_")
            for s in names
        )
        or len({s.casefold() for s in names[1:]}) != len(names) - 1
    ):
        raise ValueError("Use simple, distinct column names")

    # Keep the original single-key parameterized form for existing report consumers.
    keys = ["g"] + [f"g{i}" for i in range(1, len(groups))]
    g = ",".join(keys)
    columns = ",".join(f'{k} AS "{v}"' for k, v in zip(keys, groups, strict=True))
    order = f"{g},k"
    # An output alias can shadow an unqualified internal key in ORDER BY.
    if set(keys + ["k"]) & {v.casefold() for v in [*groups, part, weight, output]}:
        order = ",".join(str(i) for i in range(1, len(groups) + 2))
    if len(groups) == 1 and isinstance(index, int):
        inputs = f'''atr_input(g,k,x,n) AS (
  SELECT "{groups[0]}","{part}","{weight}",SUM("{weight}") OVER (PARTITION BY "{groups[0]}") FROM "{source}"
), atr_budget(g,k,x,n,b) AS (
  SELECT *,MAX(n-?{index},0) FROM atr_input
)'''
    else:
        # Qualify columns to prevent SQLite's fallback from "missing" to a literal.
        # Keep the full tuple in every window, including NULLs. No lossy packed keys.
        raw = ",".join(f's."{v}"' for v in groups)
        credit = f's."{index}"' if isinstance(index, str) else f"?{index}"
        inputs = f'''atr_input({g},k,x,d,n,lo,hi,c) AS (
  SELECT {raw},s."{part}",s."{weight}",{credit},
         SUM(s."{weight}") OVER grp,MIN({credit}) OVER grp,MAX({credit}) OVER grp,
         COUNT(*) OVER (PARTITION BY {raw},s."{part}")
  FROM "{source}" AS s WINDOW grp AS (PARTITION BY {raw})
), atr_budget({g},k,x,n,b) AS (
  SELECT {g},k,x,n,MAX(n-d,0) FROM atr_input
  WHERE NOT EXISTS (
    SELECT 1 FROM atr_input WHERE c<>1 OR typeof(x)<>'integer' OR x<0
      OR typeof(d)<>'integer' OR d<0 OR lo<>hi
  )
)'''
    return f'''WITH RECURSIVE
{inputs}, atr_parts({g},k,x,n,b,q,r,f,w) AS (
  SELECT *,0,0,b,x FROM atr_budget
  UNION ALL
  SELECT {g},k,x,n,b,q+(r>=n-w),CASE WHEN r>=n-w THEN r-(n-w) ELSE r+w END,f-1,w
  FROM atr_parts WHERE f%2=1
  UNION ALL
  SELECT {g},k,x,n,b,q+(f/2)*(w>=n-w),r,f/2,CASE WHEN w>=n-w THEN w-(n-w) ELSE w+w END
  FROM atr_parts WHERE f>0 AND f%2=0
), atr_order AS (
  SELECT {g},k,x,q,b-SUM(q) OVER (PARTITION BY {g}) AS extra,
         ROW_NUMBER() OVER (PARTITION BY {g} ORDER BY r DESC,k) AS pos
  FROM atr_parts WHERE f=0
)
SELECT {columns},k AS "{part}",x AS "{weight}",q+(pos<=extra) AS "{output}"
FROM atr_order ORDER BY {order}'''
