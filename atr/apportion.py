"""Emit a read-only largest-remainder allocation for SQLite. No file or database I/O."""

from __future__ import annotations

import re


def _rank(
    prefix: str, g: str, null_order: str, *, carry: bool = False, legacy: bool = False
) -> str:
    """Keep ordinary shares out of the recursive queue. Carry a child rebate if needed."""
    rebate = ",e" if carry else ""
    cols = f"{g},k,x,n,b{rebate}"
    if legacy:
        # The single-key parameterized form has a strict SQL preview allowlist.
        source = ""
        seed = "SELECT *,0,0,b,x FROM atr_budget"
        shares = "atr_parts WHERE f=0"
        advance = f"""SELECT {cols},q+(r>=n-w),CASE WHEN r>=n-w THEN r-(n-w) ELSE r+w END,f-1,w
  FROM {prefix}_parts WHERE f%2=1
  UNION ALL
  SELECT {cols},q+(f/2)*(w>=n-w),r,f/2,CASE WHEN w>=n-w THEN w-(n-w) ELSE w+w END
  FROM {prefix}_parts WHERE f>0 AND f%2=0"""
    else:
        source = f"""{prefix}_safe AS MATERIALIZED (
  SELECT *,CASE WHEN x=0 THEN 0 WHEN b<=9223372036854775807/x THEN b*x END AS p
  FROM {prefix}_budget
), """
        # b*x = n*q + r + f*w. Each step consumes the low bit of f,
        # then doubles w modulo n. Its carry adds floor(f/2) to q. Never
        # form r+w or 2*w on a carry, even when the denominator is 2**63-1.
        seed = f"SELECT {cols},0,0,MIN(x,b),MAX(x,b) FROM {prefix}_safe WHERE p IS NULL"
        advance = f"""SELECT {cols},
         q+CASE WHEN w>=n-w THEN f>>1 ELSE 0 END+CASE WHEN f&1 THEN r>=n-w ELSE 0 END,
         CASE WHEN (f&1)=0 THEN r WHEN r>=n-w THEN r-(n-w) ELSE r+w END,
         f>>1,CASE WHEN w>=n-w THEN w-(n-w) ELSE w+w END
  FROM {prefix}_parts WHERE f>0"""
        # The denominator is no longer consumed by either ranking window.
        ranked = f"{g},k,x,b{rebate}"
        shares = f"""(
    SELECT {ranked},COALESCE(p/n,0) AS q,COALESCE(p%n,0) AS r FROM {prefix}_safe WHERE p IS NOT NULL
    UNION ALL
    SELECT {ranked},q,r FROM {prefix}_parts WHERE f=0
  )"""
    return f"""{source}{prefix}_parts({cols},q,r,f,w) AS (
  {seed}
  UNION ALL
  {advance}
), {prefix}_order AS (
  SELECT {g},k,x{rebate},q,b-SUM(q) OVER (PARTITION BY {g}) AS extra,
         ROW_NUMBER() OVER (PARTITION BY {g} ORDER BY r DESC,k{null_order}) AS pos
  FROM {shares}
)"""


def _sparse(
    source: str,
    groups: list[str],
    part: str,
    weight: str,
    credit: str,
    output: str,
    null_order: str,
    subsplit: tuple[str, str] | None,
    integer_source: bool,
    opening: str,
) -> str:
    # One sort of the detail stream. Preserve both extrema until their own
    # group's scope is known, including conflicting declarations on one item.
    keys = ["g", *(f"g{i}" for i in range(1, len(groups)))]
    g = ",".join(keys)
    dims = [*groups, part]
    if subsplit:
        dims.append(subsplit[0])
    raw = ",".join(f's."{v}"' for v in dims)
    x, d = f's."{weight}"', f's."{credit}"'
    project = f"{raw},{x},{d}"
    invalid = f"typeof({x})<>'integer' OR {x}<0 OR ({d} IS NOT NULL AND typeof({d})<>'integer')"
    detail = ""
    errors = []
    if subsplit:
        e = f's."{subsplit[1]}"'
        project += f",{e}"
        invalid += f" OR ({e} IS NOT NULL AND typeof({e})<>'integer')"
        detail = f",MIN({e}) AS emin,MAX({e}) AS emax"
        errors.extend(["MIN(emin)<0", "MIN(emin)<>MAX(emax)"])
    # An invalid weight or non-integer declaration maps to a negative sentinel.
    # MIN ignores missing declarations, so all-NULL credits remain distinguishable.
    leaf = f"atr_leaf({g},k,j,x,lo,hi,emin,emax)" if subsplit else f"atr_leaf({g},k,x,lo,hi)"
    # A non-flattened projection computes a derived weight once, even though
    # the aggregate and the raw type/range checks both consume it.
    scan = f'(SELECT {project} FROM "{source}" AS s LIMIT -1)'
    minimum = f"CASE WHEN {invalid} THEN -1 ELSE {d} END"
    if integer_source:
        # Only for a caller that already guarantees integer detail columns.
        # Still validate the actual aggregates and both credit extrema. Never
        # replace separate extrema with a credit chosen from one arbitrary row.
        scan = f'"{source}"'
        minimum = d
        weight_error = "typeof(x)<>'integer' OR x<0"
        errors.append(f"MAX({weight_error})" if subsplit else weight_error)
        if subsplit:
            errors.extend(
                [
                    "typeof(COALESCE(MIN(emin),0))<>'integer'",
                    "typeof(COALESCE(MAX(emax),0))<>'integer'",
                ]
            )
    check = " OR ".join(errors) or "0"
    invalid_group = "low<0 OR low<>high"
    if integer_source:
        invalid_group += (
            " OR typeof(COALESCE(low,0))<>'integer' OR typeof(COALESCE(high,0))<>'integer'"
        )
    sql = f"""{opening}
{leaf} AS (
  SELECT {raw},SUM({x}),MIN({minimum}),MAX({d}){detail}
  FROM {scan} AS s GROUP BY {raw}
), """
    if subsplit:
        # Materialize one total per group. A window over parent parts repeats
        # all totals once per part and requires an extra sort of those parts.
        condition = invalid_group.replace("low", "MIN(lo)").replace("high", "MAX(hi)")
        join = " AND ".join(f"l.{k} IS z.{k}" for k in keys)
        selected = ",".join(f"l.{k}" for k in keys)
        sql += f"""atr_parent({g},k,x,lo,hi,e,bad) AS (
  SELECT {g},k,SUM(x),MIN(lo),MAX(hi),COALESCE(MAX(emax),0),{check}
  FROM atr_leaf GROUP BY {g},k
), atr_totals({g},n,d,bad) AS (
  SELECT {g},SUM(x),COALESCE(MAX(hi),0),{condition} OR MAX(bad)
  FROM atr_parent GROUP BY {g}
), atr_budget({g},k,x,n,b,e) AS (
  SELECT {selected},l.k,l.x,z.n,MAX(z.n-z.d,0),l.e
  FROM atr_parent l JOIN atr_totals z ON {join}
  WHERE NOT EXISTS (SELECT 1 FROM atr_totals WHERE bad)
), """
    else:
        sql += f"""atr_input({g},k,x,n,low,high,bad) AS (
  SELECT {g},k,x,SUM(x) OVER grp,MIN(lo) OVER grp,MAX(hi) OVER grp,{check}
  FROM atr_leaf WINDOW grp AS (PARTITION BY {g})
), atr_budget({g},k,x,n,b) AS (
  SELECT {g},k,x,n,MAX(n-COALESCE(high,0),0) FROM atr_input
  WHERE NOT EXISTS (SELECT 1 FROM atr_input WHERE bad OR {invalid_group})
), """
    sql += _rank("atr", g, "" if subsplit else null_order, carry=bool(subsplit))
    prefix = "atr"
    if subsplit:
        prefix = "atr_sub"
        match = " AND ".join(f"l.{k} IS p.{k}" for k in [*keys, "k"])
        selected = ",".join(f"l.{k}" for k in [*keys, "k"])
        keys.append(f"g{len(keys)}")
        g = ",".join(keys)
        sql += f""", atr_sub_budget({g},k,x,n,b) AS (
  SELECT {selected},l.j,l.x,p.x,MAX(p.q+(p.pos<=p.extra)-p.e,0)
  FROM atr_leaf l JOIN atr_order p ON {match}
),
{_rank(prefix, g, null_order)}"""
    columns = ",".join(f'{k} AS "{v}"' for k, v in zip([*keys, "k"], dims, strict=True))
    order = ",".join(str(i + 1) for i in range(len(dims)))
    return (
        sql
        + f'''
SELECT {columns},x AS "{weight}",q+(pos<=extra) AS "{output}"
FROM {prefix}_order ORDER BY {order}{null_order}'''
    )


def statement(
    source: str,
    group: str,
    part: str,
    weight: str,
    index: int | str,
    output: str,
    *,
    nulls_last: bool = False,
    sparse_credit: bool = False,
    subsplit: tuple[str, str] | None = None,
    integer_source: bool = False,
    after_cte: bool = False,
) -> str:
    """Allocate nonnegative integer weights, ordered by part on ties.

    Set after_cte to append this allocation, including a leading comma,
    after a source CTE in the caller's WITH RECURSIVE statement.
    Set nulls_last for a NULL part to sort last in both tie-breaking and output.
    Use comma-separated group columns, including nullable keys. By default
    supply one row per (group, part) and a deductible as a positional parameter
    (1..32) or an integer column constant within each group. In the latter
    case a missing, inconsistent or invalid value suppresses the whole result.

    With sparse_credit, validate the individual rows before summing weights by
    part. A credit column is required. Ignore NULL declarations, default an
    undeclared group to zero and suppress all bills on any conflict.
    For a nested allocation supply (child part, child credit). The parent
    ties are NULL-first, nulls_last controls only the final child order.
    Use integer_source only if the upstream source guarantees nonnegative
    integer weights and nonnegative integer or absent credits. This checks
    aggregates and conflicts, not the types of each individual detail row.

    Both the per-group sum and the deductible must fit a signed 64-bit integer.
    For target b, total n and weight x, divide b*x directly when it fits.
    Otherwise keep b*x = n*q + r + f*w.
    Consume an odd low bit, then halve f and double w modulo n. The
    legacy single-key form keeps the two operations in separate steps.
    Test carry by subtraction before any addition. This avoids even intermediate
    products outside the integer range. Zero-total groups terminate immediately.
    """
    groups = [s.strip(" ") for s in group.split(",")]
    names = [source, *groups, part, weight, output]
    if type(integer_source) is not bool or (integer_source and not sparse_credit):
        raise ValueError("Integer source requires sparse detail rows")
    if subsplit is not None:
        if not sparse_credit or not isinstance(subsplit, tuple) or len(subsplit) != 2:
            raise ValueError("Subsplit requires sparse detail rows and two columns")
        names.extend(subsplit)
    if isinstance(index, str):
        names.append(index)
    elif sparse_credit:
        raise ValueError("Sparse credit requires a credit column")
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
    null_order = " NULLS LAST" if nulls_last else ""
    raw = ",".join(f's."{v}"' for v in groups)
    opening = "," if after_cte else "WITH RECURSIVE"
    if sparse_credit:
        assert isinstance(index, str)
        return _sparse(
            source,
            groups,
            part,
            weight,
            index,
            output,
            null_order,
            subsplit,
            integer_source,
            opening,
        )
    elif len(groups) == 1 and isinstance(index, int):
        # Qualify every source reference in fragments so a missing column
        # cannot be treated as a double-quoted literal by SQLite. Preserve
        # the standalone form recognized by the existing preview allowlist.
        ref, alias = ("s.", " AS s") if after_cte else ("", "")
        inputs = f'''atr_input(g,k,x,n) AS (
  SELECT {ref}"{groups[0]}",{ref}"{part}",{ref}"{weight}",SUM({ref}"{weight}") OVER (PARTITION BY {ref}"{groups[0]}") FROM "{source}"{alias}
), atr_budget(g,k,x,n,b) AS (
  SELECT *,MAX(n-?{index},0) FROM atr_input
)'''
    else:
        # Qualify columns to prevent SQLite's fallback from "missing" to a literal.
        # Keep the full tuple in every window, including NULLs. No lossy packed keys.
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
    rank = _rank("atr", g, null_order, legacy=len(groups) == 1 and isinstance(index, int))
    return f'''{opening}
{inputs}, {rank}
SELECT {columns},k AS "{part}",x AS "{weight}",q+(pos<=extra) AS "{output}"
FROM atr_order ORDER BY {order}{null_order}'''
