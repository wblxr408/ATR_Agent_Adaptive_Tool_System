"""Emit a read-only largest-remainder allocation for SQLite. No file or database I/O."""

from __future__ import annotations

import re


def statement(source: str, group: str, part: str, weight: str, index: int, output: str) -> str:
    """One nonnegative integer weight per (group, part), ordered by part on ties.

    Both the per-group sum and the deductible must fit a signed 64-bit integer.
    For target b, total n and weight x, keep b*x = n*q + r + f*w.
    Subtract one from odd f, or halve even f and double w modulo n.
    Test carry by subtraction before any addition. This avoids even intermediate
    products outside the integer range. Zero-total groups terminate immediately.
    """
    names = [source, group, part, weight, output]
    if (
        not 1 <= index <= 32
        or len({s.casefold() for s in names[1:]}) != 4
        or any(
            not re.fullmatch(r"[a-zA-Z_]\w{0,47}", s, re.ASCII) or s.lower().startswith("atr_")
            for s in names
        )
    ):
        raise ValueError("Use simple, distinct column names and an integer parameter index")
    # The internal aliases are positional. Underlying names never become expressions.
    return f'''WITH RECURSIVE
atr_input(g,k,x,n) AS (
  SELECT "{group}","{part}","{weight}",SUM("{weight}") OVER (PARTITION BY "{group}") FROM "{source}"
), atr_budget(g,k,x,n,b) AS (
  SELECT *,MAX(n-?{index},0) FROM atr_input
), atr_parts(g,k,x,n,b,q,r,f,w) AS (
  SELECT *,0,0,b,x FROM atr_budget
  UNION ALL
  SELECT g,k,x,n,b,q+(r>=n-w),CASE WHEN r>=n-w THEN r-(n-w) ELSE r+w END,f-1,w
  FROM atr_parts WHERE f%2=1
  UNION ALL
  SELECT g,k,x,n,b,q+(f/2)*(w>=n-w),r,f/2,CASE WHEN w>=n-w THEN w-(n-w) ELSE w+w END
  FROM atr_parts WHERE f>0 AND f%2=0
), atr_order AS (
  SELECT g,k,x,q,b-SUM(q) OVER (PARTITION BY g) AS extra,
         ROW_NUMBER() OVER (PARTITION BY g ORDER BY r DESC,k) AS pos
  FROM atr_parts WHERE f=0
)
SELECT g AS "{group}",k AS "{part}",x AS "{weight}",q+(pos<=extra) AS "{output}"
FROM atr_order ORDER BY g,k'''
