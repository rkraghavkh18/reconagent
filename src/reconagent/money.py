"""The money bridge: how much of the difference between two totals each mismatch causes.

For every amount column and currency, target total minus source total equals the sum of the
effects of individual mismatches, exactly. run_diff stores those effects once, in the table
amount_effects, which agent SQL cannot read. Everything shown later is a sum over that table,
joined to the frozen evidence, and is checked against totals taken from the raw rows again.

Amounts are DECIMAL, never DOUBLE. A value that is blank or cannot be read adds 0 to a total,
and is counted and shown, so it is never silently treated as zero.
"""

from __future__ import annotations

from collections.abc import Mapping as Dict
from decimal import Decimal, localcontext

import duckdb

from .models import (
    AmountEffect,
    AmountPair,
    Bridge,
    BridgeLine,
    BridgePart,
    ControlTotal,
    Finding,
    FindingAmounts,
    Mapping,
    UnparsedAmounts,
)
from .sql import clip, one, qi, ql, quoted, reveal

DECIMAL_TYPE = "DECIMAL(38,6)"
# At most 18 digits before the dot, so that summing millions of rows cannot overflow. Longer
# numbers count as unreadable. No '$' anchors: evidence may not contain that character.
_PLAIN = "[0-9]{1,18}([.][0-9]{1,6})?"
MAX_CURRENCIES = 200
MAX_CONTROL_ROWS = 200
MAX_LABEL_CHARS = 200  # currency and group values come from the files, uncapped

# Which class a mismatch counts towards when several findings cover it: the lowest rank wins.
CLASS_RANK = {"real": 1, "cosmetic": 2, "agreed": 3}
UNEXPLAINED_RANK = 9


class BridgeError(ValueError):
    """The parts of the bridge do not add up, so nothing is shown."""


def amount_sql(expr: str) -> str:
    """A text value as DECIMAL, or NULL when it is blank or not a plain number. The minus may
    be in front or, as SAP exports write it, behind."""
    t = f"trim({expr})"
    return (
        f"CASE WHEN regexp_full_match({t}, '-?{_PLAIN}') THEN TRY_CAST({t} AS {DECIMAL_TYPE}) "
        f"WHEN regexp_full_match({t}, '{_PLAIN}-') "
        f"THEN TRY_CAST('-' || rtrim({t}, '-') AS {DECIMAL_TYPE}) END"
    )


def _currency_sql(column: str | None) -> str:
    """NULL when there is no currency column; '' for a blank currency, which is its own group."""
    return "NULL::VARCHAR" if column is None else f"upper(trim(coalesce({qi(column)}, '')))"


def _label(currency: str | None) -> str | None:
    """A currency as it is shown. Totals are always grouped by the full value."""
    return None if currency is None else clip(currency, MAX_LABEL_CHARS)


def currency_label(currency: str | None) -> str:
    if currency is None:
        return "currency not given"
    return reveal(currency) or "(blank currency)"


def tidy(value: Decimal) -> Decimal:
    """Drop trailing zeros but keep at least two decimals. Works on the text, so it is exact
    whatever the size of the number."""
    whole, _, fraction = f"{value:f}".partition(".")
    return Decimal(f"{whole}.{fraction.rstrip('0').ljust(2, '0')}")


def money_text(value: Decimal) -> str:
    return f"{tidy(value):,f}"


def check_amounts(mapping: Mapping) -> None:
    """Amounts, currencies and totals_by only make sense on columns the diff looks at."""
    keys = {(p.source, p.target) for p in mapping.keys}
    compare = {(p.source, p.target) for p in mapping.compare}
    seen: set[str] = set()
    for a in mapping.amounts:
        pair = f"{a.source}={a.target}"
        if (a.source, a.target) not in compare:
            raise ValueError(f"The amount {pair} is not compared. Add {pair} to compare.")
        if (a.source, a.target) in keys:
            raise ValueError(f"{pair} is part of the key, so it cannot be an amount.")
        if a.source in seen:
            raise ValueError(f"The amount column {a.source!r} is listed twice.")
        seen.add(a.source)
        if a.currency is not None:
            c = (a.currency.source, a.currency.target)
            if c == (a.source, a.target):
                raise ValueError(f"{pair} cannot be its own currency column.")
            other = next((t for s, t in keys | compare if s == c[0] and t != c[1]), None)
            if c not in keys | compare and other is not None:
                raise ValueError(
                    f"The currency column {c[0]!r} is already compared with {other!r}. A source "
                    f"column can be compared only once, so {c[0]}={c[1]} cannot be used as well."
                )
            if c not in keys | compare:
                raise ValueError(
                    f"The currency {c[0]}={c[1]} is not compared. Add {c[0]}={c[1]} to compare."
                )
    if mapping.totals_by is not None:
        t = (mapping.totals_by.source, mapping.totals_by.target)
        if t not in keys | compare:
            raise ValueError(
                f"The totals_by columns {t[0]}={t[1]} are not compared. "
                f"Add {t[0]}={t[1]} to compare."
            )


def _effects_sql(number: int, amount: AmountPair) -> str:
    cur = amount.currency
    rows = "SELECT _key, rowid AS rid, {cur} AS cur, coalesce({amt}, 0) AS amt FROM {table}"
    src = rows.format(
        cur=_currency_sql(cur.source if cur else None),
        amt=amount_sql(qi(amount.source)),
        table="src_keyed",
    )
    tgt = rows.format(
        cur=_currency_sql(cur.target if cur else None),
        amt=amount_sql(qi(amount.target)),
        table="tgt_keyed",
    )
    moved = (
        ""
        if cur is None
        else f"""
        UNION ALL SELECT 'value:' || p.k || ':' || {ql(cur.source)}, p.s_cur, -p.s_amt
        FROM pairs p WHERE p.s_cur <> p.t_cur
        UNION ALL SELECT 'value:' || p.k || ':' || {ql(cur.source)}, p.t_cur, p.s_amt
        FROM pairs p WHERE p.s_cur <> p.t_cur"""
    )
    return f"""
        INSERT INTO amount_effects
        WITH s AS ({src}), t AS ({tgt}),
        sk AS (SELECT _key AS k, count(*) AS n FROM s WHERE _key IS NOT NULL GROUP BY 1),
        tk AS (SELECT _key AS k, count(*) AS n FROM t WHERE _key IS NOT NULL GROUP BY 1),
        owner AS (
            SELECT coalesce(sk.k, tk.k) AS k,
                   CASE WHEN tk.n IS NULL THEN 'missing:' || sk.k
                        WHEN sk.n IS NULL THEN 'extra:' || tk.k
                        WHEN tk.n > 1 THEN 'dup_tgt:' || tk.k
                        WHEN sk.n > 1 THEN 'dup_src:' || sk.k END AS mid
            FROM sk FULL JOIN tk ON sk.k = tk.k),
        pairs AS (
            SELECT o.k, s.cur AS s_cur, t.cur AS t_cur, s.amt AS s_amt, t.amt AS t_amt
            FROM owner o JOIN s ON s._key = o.k JOIN t ON t._key = o.k WHERE o.mid IS NULL),
        moves(mid, cur, effect) AS (
            SELECT 'null_src:' || rid, cur, -amt FROM s WHERE _key IS NULL
            UNION ALL SELECT 'null_tgt:' || rid, cur, amt FROM t WHERE _key IS NULL
            UNION ALL SELECT o.mid, s.cur, -s.amt FROM s JOIN owner o ON o.k = s._key
                      WHERE o.mid IS NOT NULL
            UNION ALL SELECT o.mid, t.cur, t.amt FROM t JOIN owner o ON o.k = t._key
                      WHERE o.mid IS NOT NULL
            {moved}
            UNION ALL SELECT 'value:' || p.k || ':' || {ql(amount.source)}, p.t_cur,
                             p.t_amt - p.s_amt
                      FROM pairs p)
        SELECT {number}, cur, mid, sum(effect) FROM moves GROUP BY cur, mid HAVING sum(effect) <> 0
        """


def _totals(
    con: duckdb.DuckDBPyConnection, amount: AmountPair
) -> list[tuple[str | None, Decimal, Decimal, Decimal]]:
    """(currency, source, target, target - source), straight from the raw rows."""
    cur = amount.currency
    rows = con.execute(
        f"""
        SELECT cur, sum(s)::{DECIMAL_TYPE}, sum(t)::{DECIMAL_TYPE}, (sum(t) - sum(s))::{DECIMAL_TYPE}
        FROM (
            SELECT {_currency_sql(cur.source if cur else None)} AS cur,
                   coalesce({amount_sql(qi(amount.source))}, 0) AS s, 0::{DECIMAL_TYPE} AS t FROM src
            UNION ALL
            SELECT {_currency_sql(cur.target if cur else None)}, 0::{DECIMAL_TYPE},
                   coalesce({amount_sql(qi(amount.target))}, 0) FROM tgt)
        GROUP BY cur ORDER BY cur
        """
    ).fetchall()
    return [(None if c is None else str(c), s, t, d) for c, s, t, d in rows]


def build_effects(con: duckdb.DuckDBPyConnection, mapping: Mapping) -> None:
    """Store the effect of every mismatch. Called by run_diff once the mismatches exist."""
    con.execute(
        f"CREATE OR REPLACE TABLE amount_effects (amount_no INTEGER NOT NULL, currency VARCHAR, "
        f"mismatch_id VARCHAR NOT NULL, effect {DECIMAL_TYPE} NOT NULL)"
    )
    for number, amount in enumerate(mapping.amounts):
        groups = len(_totals(con, amount))
        if groups > MAX_CURRENCIES:
            name = amount.currency.source if amount.currency else ""
            raise ValueError(
                f"The currency column {name!r} has {groups:,} different values, so it does not "
                "look like a currency. Choose another column."
            )
        con.execute(_effects_sql(number, amount))
    if mapping.amounts:
        _check_effects(con, mapping)


def _check_effects(con: duckdb.DuckDBPyConnection, mapping: Mapping) -> None:
    """Every effect belongs to a real mismatch, and together they are the whole difference."""
    orphan = con.execute(
        "SELECT mismatch_id FROM amount_effects WHERE mismatch_id NOT IN "
        "(SELECT mismatch_id FROM mismatches) LIMIT 1"
    ).fetchone()
    if orphan:
        raise BridgeError(f"The money bridge found an effect without a mismatch: {orphan[0]!r}.")
    for number, amount in enumerate(mapping.amounts):
        sums = {
            c: v
            for c, v in con.execute(
                "SELECT currency, sum(effect) FROM amount_effects WHERE amount_no = ? GROUP BY 1",
                [number],
            ).fetchall()
        }
        for currency, _, _, difference in _totals(con, amount):
            if sums.pop(currency, Decimal(0)) != difference:
                raise _does_not_add_up(amount, currency)
        if sums:
            raise _does_not_add_up(amount, next(iter(sums)))


def _does_not_add_up(amount: AmountPair, currency: str | None) -> BridgeError:
    return BridgeError(
        f"The money bridge for {amount.source!r} ({currency_label(_label(currency))}) does not add up to "
        "the difference between the files, so no amounts are shown. Run the diff again; if this "
        "stays, it is a bug in ReconAgent."
    )


def finding_class(finding: Finding) -> str:
    if finding.origin == "agreed":
        return "agreed"
    return "real" if finding.real_issue else "cosmetic"


def finding_effects(
    con: duckdb.DuckDBPyConnection, mapping: Mapping | None, finding_ids: list[str]
) -> dict[str, list[AmountEffect]]:
    """Net and gross effect of each finding, from its frozen ids."""
    out: dict[str, list[AmountEffect]] = {i: [] for i in finding_ids}
    if mapping is None or not mapping.amounts or not finding_ids:
        return out
    for fid, number, currency, net, gross in con.execute(
        "SELECT e.finding_id, a.amount_no, a.currency, sum(a.effect), sum(abs(a.effect)) "
        "FROM (SELECT DISTINCT finding_id, mismatch_id FROM evidence) e "
        "JOIN amount_effects a ON a.mismatch_id = e.mismatch_id "
        "WHERE e.finding_id IN (SELECT unnest(?::VARCHAR[])) GROUP BY ALL ORDER BY 1, 2, 3",
        [finding_ids],
    ).fetchall():
        out[str(fid)].append(
            AmountEffect(
                amount_column=mapping.amounts[number].source,
                currency=_label(currency),
                net=tidy(net),
                gross=tidy(gross),
            )
        )
    return out


def ranks_sql(live: list[Finding]) -> str:
    """mismatch_id -> the rank of its highest class, from the frozen evidence."""
    if not live:
        return "SELECT NULL::VARCHAR AS mismatch_id, NULL::INTEGER AS rank WHERE false"
    values = ", ".join(f"({ql(f.finding_id)}, {CLASS_RANK[finding_class(f)]})" for f in live)
    return (
        "SELECT e.mismatch_id, min(r.rank) AS rank FROM evidence e "
        f"JOIN (VALUES {values}) AS r(finding_id, rank) ON r.finding_id = e.finding_id GROUP BY 1"
    )


def _parts(
    con: duckdb.DuckDBPyConnection, live: list[Finding]
) -> dict[tuple[int, str | None], dict[int, BridgePart]]:
    """Net and gross per class, with every mismatch counted once, in its highest class."""
    out: dict[tuple[int, str | None], dict[int, BridgePart]] = {}
    for number, currency, rank, net, gross in con.execute(
        f"SELECT a.amount_no, a.currency, coalesce(c.rank, {UNEXPLAINED_RANK}), sum(a.effect), "
        f"sum(abs(a.effect)) FROM amount_effects a LEFT JOIN ({ranks_sql(live)}) c "
        "ON c.mismatch_id = a.mismatch_id GROUP BY ALL"
    ).fetchall():
        out.setdefault((number, currency), {})[int(rank)] = BridgePart(
            net=tidy(net), gross=tidy(gross)
        )
    return out


def _unparsed(
    con: duckdb.DuckDBPyConnection, amount: AmountPair, floats: tuple[list[str], list[str]]
) -> UnparsedAmounts:
    counts: list[int] = []
    for table, column in (("src", amount.source), ("tgt", amount.target)):
        c = qi(column)
        blank = f"({c} IS NULL OR trim({c}) = '')"
        row = one(
            con,
            f"SELECT count(*) FILTER (WHERE {blank}), "
            f"count(*) FILTER (WHERE NOT {blank} AND ({amount_sql(c)}) IS NULL) FROM {table}",
        )
        counts += [int(row[0]), int(row[1])]
    return UnparsedAmounts(
        amount_column=amount.source,
        currency=amount.currency,
        inexact=[
            side
            for side, column, stored in (
                ("source", amount.source, floats[0]),
                ("target", amount.target, floats[1]),
            )
            if column in stored
        ],
        source_blank=counts[0],
        source_unreadable=counts[1],
        target_blank=counts[2],
        target_unreadable=counts[3],
    )


def _control_totals(
    con: duckdb.DuckDBPyConnection, mapping: Mapping, recode: Dict[str, str]
) -> tuple[list[ControlTotal], int]:
    """Totals per currency and totals_by value. recode maps source values to the codes the
    customer agreed to, so a new code does not look like money moving."""
    by = mapping.totals_by
    if by is None:
        return [], 0
    source_value = qi(by.source)
    if recode:
        cases = " ".join(f"WHEN {ql(a)} THEN {ql(b)}" for a, b in recode.items())
        source_value = f"CASE {source_value} {cases} ELSE {source_value} END"
    out: list[ControlTotal] = []
    left_out = 0
    for amount in mapping.amounts:
        cur = amount.currency
        rows = con.execute(
            f"""
            SELECT cur, grp, sum(s)::{DECIMAL_TYPE}, sum(t)::{DECIMAL_TYPE},
                   (sum(t) - sum(s))::{DECIMAL_TYPE} AS difference
            FROM (
                SELECT {_currency_sql(cur.source if cur else None)} AS cur,
                       trim(coalesce({source_value}, '')) AS grp,
                       coalesce({amount_sql(qi(amount.source))}, 0) AS s,
                       0::{DECIMAL_TYPE} AS t FROM src
                UNION ALL
                SELECT {_currency_sql(cur.target if cur else None)},
                       trim(coalesce({qi(by.target)}, '')), 0::{DECIMAL_TYPE},
                       coalesce({amount_sql(qi(amount.target))}, 0) FROM tgt)
            GROUP BY cur, grp ORDER BY abs(difference) DESC, cur, grp
            """
        ).fetchall()
        left_out += max(0, len(rows) - MAX_CONTROL_ROWS)
        # The largest differences are kept when there are too many groups, then sorted to read.
        kept = sorted(rows[:MAX_CONTROL_ROWS], key=lambda r: (r[0] or "", r[1]))
        out += [
            ControlTotal(
                amount_column=amount.source,
                currency=_label(c),
                group=clip(str(g), MAX_LABEL_CHARS),
                source=tidy(s),
                target=tidy(t),
                difference=tidy(d),
            )
            for c, g, s, t, d in kept
        ]
    return out, left_out


def bridge(
    con: duckdb.DuckDBPyConnection,
    mapping: Mapping | None,
    live: list[Finding],
    recode: Dict[str, str] | None = None,
    recode_note: str = "",
    floats: tuple[list[str], list[str]] = ([], []),
) -> Bridge | None:
    """The whole bridge, or None when the mapping has no amounts. live are the findings that
    count (verify.active). Raises BridgeError when the parts are not the total."""
    if mapping is None or not mapping.amounts:
        return None
    parts = _parts(con, live)
    lines: list[BridgeLine] = []
    zero = BridgePart(net=Decimal("0.00"), gross=Decimal("0.00"))
    for number, amount in enumerate(mapping.amounts):
        for currency, source, target, difference in _totals(con, amount):
            split = parts.pop((number, currency), {})
            with localcontext() as ctx:
                ctx.prec = 100
                if sum((p.net for p in split.values()), Decimal(0)) != difference:
                    raise _does_not_add_up(amount, currency)
            lines.append(
                BridgeLine(
                    amount_column=amount.source,
                    target_column=amount.target,
                    currency=_label(currency),
                    source=tidy(source),
                    target=tidy(target),
                    difference=tidy(difference),
                    real=split.get(CLASS_RANK["real"], zero),
                    cosmetic=split.get(CLASS_RANK["cosmetic"], zero),
                    agreed=split.get(CLASS_RANK["agreed"], zero),
                    unexplained=split.get(UNEXPLAINED_RANK, zero),
                )
            )
    if parts:
        number, currency = next(iter(parts))
        raise _does_not_add_up(mapping.amounts[number], currency)
    effects = finding_effects(con, mapping, [f.finding_id for f in live])
    control, left_out = _control_totals(con, mapping, recode or {})
    return Bridge(
        lines=lines,
        findings=[FindingAmounts(finding_id=i, effects=e) for i, e in effects.items()],
        unparsed=[_unparsed(con, a, floats) for a in mapping.amounts],
        totals_by=mapping.totals_by,
        control_totals=control,
        control_totals_left_out=left_out,
        recode_note=recode_note if mapping.totals_by else "",
    )


def unparsed_text(u: UnparsedAmounts) -> str:
    currency = (
        f"currency from {quoted(u.currency.source)} -> {quoted(u.currency.target)}"
        if u.currency
        else "no currency column named"
    )
    inexact = (
        f". The {' and '.join(u.inexact)} file stores this amount as floating point, so digits "
        "past about the 15th were already lost in the file"
        if u.inexact
        else ""
    )
    return (
        f"{quoted(u.amount_column)}: {currency}; source {u.source_blank:,} blank, {u.source_unreadable:,} unreadable; "
        f"target {u.target_blank:,} blank, {u.target_unreadable:,} unreadable (each counted as 0){inexact}"
    )


def effect_text(e: AmountEffect) -> str:
    return (
        f"{quoted(e.amount_column)} ({currency_label(e.currency)}): net {money_text(e.net)}, "
        f"gross {money_text(e.gross)}"
    )


def part_text(part: BridgePart) -> str:
    """The net, plus the gross where the net alone would hide errors that cancel out."""
    if part.gross == abs(part.net):
        return money_text(part.net)
    return f"{money_text(part.net)} (gross {money_text(part.gross)})"


Table = tuple[list[str], list[list[str]]]


def bridge_table(b: Bridge) -> Table:
    """Header and rows as plain text. The caller escapes them for its format. The agreed
    column only appears when there is something in it."""
    agreed = any(x.agreed.gross for x in b.lines)
    header = [
        "Amount",
        "Currency",
        "Source total",
        "Target total",
        "Difference",
        "Real problems",
        "Cosmetic",
        *([f"Agreed ({b.agreement})" if b.agreement else "Agreed"] if agreed else []),
        "Not explained",
    ]
    rows = [
        [
            f"{reveal(x.amount_column)} -> {reveal(x.target_column)}",
            currency_label(x.currency),
            money_text(x.source),
            money_text(x.target),
            money_text(x.difference),
            part_text(x.real),
            part_text(x.cosmetic),
            *([part_text(x.agreed)] if agreed else []),
            part_text(x.unexplained),
        ]
        for x in b.lines
    ]
    return header, rows


def control_table(b: Bridge) -> Table:
    by = f"{reveal(b.totals_by.source)} -> {reveal(b.totals_by.target)}" if b.totals_by else ""
    header = ["Amount", "Currency", by, "Source total", "Target total", "Difference"]
    rows = [
        [
            reveal(c.amount_column),
            currency_label(c.currency),
            quoted(c.group) if c.group == "(blank)" else reveal(c.group) or "(blank)",
            money_text(c.source),
            money_text(c.target),
            money_text(c.difference),
        ]
        for c in b.control_totals
    ]
    return header, rows


def control_notes(b: Bridge) -> list[str]:
    """What a reader of the control totals has to know. Plain text."""
    out = [b.recode_note] if b.recode_note else []
    if b.control_totals_left_out:
        out.append(
            f"{b.control_totals_left_out:,} more groups with smaller differences are not listed."
        )
    return out
