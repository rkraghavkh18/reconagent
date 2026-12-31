"""Customer profiles: a confirmed setup and the differences the customer agreed to accept.

A profile is a YAML file, and the model could write one that hides real problems. So:
- it can only hold a mapping and six kinds of rule. There is no SQL in it: every rule becomes
  evidence from a fixed template here, and is verified and frozen like any other finding;
- the server writes the text the user confirms, and applies exactly the object that text was
  made from, never the file again;
- everything the file says about itself (name, reasons, values) is quoted as "from the file";
- who agreed is stored with the job and shown wherever agreed differences are counted.

(profile.py is something else: statistics about one column.)
"""

from __future__ import annotations

import hashlib
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import yaml
from pydantic import ValidationError

from .models import (
    APPLIED_FROM_CLI,
    CONFIRMED,
    AgreedRule,
    AmountPair,
    AppliedProfile,
    Bridge,
    ColumnPair,
    CustomerProfile,
    ExcludedRowsRule,
    Finding,
    FindingInput,
    IgnoreCaseRule,
    IgnoreOuterSpacesRule,
    JobMeta,
    Mapping,
    NumericToleranceRule,
    ProfilePair,
    RuleResult,
    SameDateRule,
    ValueMapRule,
)
from .money import amount_sql, bridge
from .sql import (
    DATE_FORMATS,
    execute,
    has_hidden_characters,
    one,
    one_line,
    qi,
    ql,
    quoted,
    reveal,
)

MAX_BYTES = 64 * 1024
MAX_DEPTH = 20
RULE_TIMEOUT = 60
# try_strptime is lenient (it reads 31.12.24 as the year 24), so the rule also checks that the
# text has the shape the user was shown.
_D, _Y = "[0-9]{1,2}", "[0-9]{4}"
DATE_SHAPES = {
    "%Y-%m-%d": f"{_Y}-{_D}-{_D}",
    "%d.%m.%Y": f"{_D}[.]{_D}[.]{_Y}",
    "%d/%m/%Y": f"{_D}/{_D}/{_Y}",
    "%m/%d/%Y": f"{_D}/{_D}/{_Y}",
    "%Y%m%d": "[0-9]{8}",
    "%d-%m-%Y": f"{_D}-{_D}-{_Y}",
    "%Y/%m/%d": f"{_Y}/{_D}/{_D}",
}
assert set(DATE_SHAPES) == set(DATE_FORMATS)
_PLAIN_NUMBER = re.compile(r"[0-9]{1,18}([.][0-9]{1,6})?")


class LoadedProfile:
    """A parsed profile and the hash of the exact bytes it was parsed from."""

    def __init__(self, profile: CustomerProfile, sha256: str) -> None:
        self.profile = profile
        self.sha256 = sha256


# --- loading ---------------------------------------------------------------------------


def _only_strings(value: Any, where: str) -> None:
    """YAML turns an unquoted 0100 into 64 and NO into false. Refuse instead of guessing."""
    if isinstance(value, str):
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(
                    f"{where}: the name {quoted(k)} is not text. Put quotes around it, or YAML "
                    "changes values such as 0100 and NO."
                )
            _only_strings(v, f"{where}.{one_line(k)[:60]}" if where else one_line(k)[:60])
        return
    if isinstance(value, list):
        for i, v in enumerate(value, start=1):
            _only_strings(v, f"{where}[{i}]")
        return
    kind = "empty" if value is None else f"read as {type(value).__name__}"
    raise ValueError(
        f"{where} is {kind}, not text. Put quotes around the value, or YAML changes values such "
        "as 0100 and NO."
    )


def _check_tokens(text: str) -> None:
    """Refuse YAML features a profile never needs, before anything is built from them. Aliases
    can make a tiny file expand without limit, tags call constructors, and deep nesting is slow."""
    depth = 0
    for token in yaml.scan(text):
        if isinstance(token, yaml.AliasToken | yaml.AnchorToken):
            raise ValueError("YAML anchors and aliases (& and *) are not allowed in a profile.")
        if isinstance(token, yaml.TagToken):
            raise ValueError("YAML tags (!) are not allowed in a profile.")
        if isinstance(
            token,
            yaml.FlowMappingStartToken
            | yaml.FlowSequenceStartToken
            | yaml.BlockMappingStartToken
            | yaml.BlockSequenceStartToken,
        ):
            depth += 1
        elif isinstance(
            token, yaml.FlowMappingEndToken | yaml.FlowSequenceEndToken | yaml.BlockEndToken
        ):
            depth -= 1
        if depth > MAX_DEPTH:
            raise ValueError("The profile is nested too deeply.")


def parse(raw: bytes) -> LoadedProfile:
    if len(raw) > MAX_BYTES:
        raise ValueError(f"The profile is larger than {MAX_BYTES // 1024} KB.")
    try:
        text = raw.decode("utf-8-sig")
        _check_tokens(text)
        try:
            data = yaml.safe_load(text)
        except (ValueError, OverflowError) as exc:  # an unquoted 2026-13-45, for example
            raise ValueError(
                "A value looks like a date or number that YAML cannot read. Put quotes around it."
            ) from exc
        if not isinstance(data, dict):
            raise ValueError("The profile must be a YAML mapping with version, name and keys.")
        version = data.get("version")
        if type(version) is not int or version != 1:
            raise ValueError("The profile must start with version: 1 (a number, without quotes).")
        _only_strings({k: v for k, v in data.items() if k != "version"}, "")
        profile = CustomerProfile.model_validate(data)
    except UnicodeDecodeError as exc:
        raise ValueError("The profile is not UTF-8 text.") from exc
    except yaml.YAMLError as exc:
        # Not str(exc): it quotes the line, and the file may be something else, with a password.
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        problem = one_line(getattr(exc, "problem", None) or "unreadable character")[:120]
        raise ValueError(f"The profile is not valid YAML{where}: {problem}.") from exc
    except RecursionError as exc:
        raise ValueError("The profile is nested too deeply.") from exc
    except ValidationError as exc:
        first = exc.errors(include_input=False, include_url=False)[:5]
        problems = "; ".join(
            f"{one_line('.'.join(str(p) for p in e['loc']))[:120]}: {one_line(e['msg'])[:200]}"
            for e in first
        )
        raise ValueError(f"The profile is not valid. {problems}") from exc
    check_rules(profile)
    return LoadedProfile(profile, hashlib.sha256(raw).hexdigest())


def check_rules(p: CustomerProfile) -> None:
    ids = [r.id for r in p.agreed]
    repeated = sorted({i for i in ids if ids.count(i) > 1})
    if repeated:
        raise ValueError(f"Each rule needs its own id. Repeated: {', '.join(repeated)}.")
    key_columns = {k.source for k in p.keys}
    compared = {c.source for c in p.compare}
    for rule in p.agreed:
        where = f"Rule {rule.id}"
        for text in [rule.column, *_rule_values(rule)]:
            if not text:
                raise ValueError(f"{where}: empty values are not allowed.")
            if "$" in text or has_hidden_characters(text):
                raise ValueError(
                    f"{where}: {quoted(text)[:80]} contains '$', a line break or an invisible "
                    "character, which evidence may not contain."
                )
        if not isinstance(rule, ExcludedRowsRule):
            if rule.column in key_columns:
                raise ValueError(
                    f"{where}: {quoted(rule.column)} is a key column, so its values never differ."
                )
            if rule.column not in compared:
                raise ValueError(
                    f"{where}: {quoted(rule.column)} is not a source column in compare. Add it there."
                )
        if isinstance(rule, SameDateRule):
            for fmt in (rule.source_format, rule.target_format):
                if fmt not in DATE_FORMATS:
                    raise ValueError(
                        f"{where}: date format {quoted(fmt)} is not supported. "
                        f"Use one of {', '.join(DATE_FORMATS)}."
                    )
        if isinstance(rule, NumericToleranceRule) and not (
            _PLAIN_NUMBER.fullmatch(rule.max_difference) and Decimal(rule.max_difference) > 0
        ):
            raise ValueError(
                f"{where}: max_difference must be a plain number above zero with at most 6 "
                'decimals, such as "0.01".'
            )
        if isinstance(rule, ValueMapRule):
            same = [k for k, v in rule.map.items() if k == v]
            if same:
                raise ValueError(f"{where}: {quoted(same[0])} is mapped to itself.")


def _rule_values(rule: AgreedRule) -> list[str]:
    if isinstance(rule, ValueMapRule):
        return [*rule.map, *rule.map.values()]
    if isinstance(rule, ExcludedRowsRule):
        return rule.values
    return []


def check_profile_columns(
    p: CustomerProfile, source_columns: list[str], target_columns: list[str]
) -> None:
    pairs: list[ProfilePair] = [*p.keys, *p.compare, *p.amounts]
    pairs += [a.currency for a in p.amounts if a.currency] + ([p.totals_by] if p.totals_by else [])
    source = {x.source for x in pairs}
    target = {x.target for x in pairs}
    for rule in p.agreed:
        on_target = isinstance(rule, ExcludedRowsRule) and rule.side == "target"
        (target if on_target else source).add(rule.column)
    missing = [f"source {quoted(c)}" for c in sorted(source - set(source_columns))]
    missing += [f"target {quoted(c)}" for c in sorted(target - set(target_columns))]
    if missing:
        raise ValueError(f"The files do not have these profile columns: {', '.join(missing)}.")


def to_mapping(p: CustomerProfile) -> Mapping:
    def pair(x: ProfilePair) -> ColumnPair:
        return ColumnPair(source=x.source, target=x.target)

    return Mapping(
        keys=[pair(k) for k in p.keys],
        compare=[pair(c) for c in p.compare],
        amounts=[
            AmountPair(
                source=a.source, target=a.target, currency=pair(a.currency) if a.currency else None
            )
            for a in p.amounts
        ],
        totals_by=pair(p.totals_by) if p.totals_by else None,
    )


# --- what the user is asked to confirm ------------------------------------------------------


def _pair_text(p: ProfilePair) -> str:
    return f"{quoted(p.source)} = {quoted(p.target)}"


def rule_text(rule: AgreedRule) -> str:
    """What a rule accepts, in the server's words. Only quoted parts come from the file."""
    column = quoted(rule.column)
    if isinstance(rule, SameDateRule):
        return (
            f"{column}: accept the same date written as {rule.source_format} in the source and "
            f"{rule.target_format} in the target"
        )
    if isinstance(rule, ValueMapRule):
        pairs = ", ".join(f"{quoted(a)} -> {quoted(b)}" for a, b in rule.map.items())
        return f"{column}: accept these value changes: {pairs}"
    if isinstance(rule, NumericToleranceRule):
        return f"{column}: accept numbers that differ by up to {rule.max_difference}"
    if isinstance(rule, ExcludedRowsRule):
        values = ", ".join(quoted(v) for v in rule.values)
        if rule.side == "source":
            return f"accept source rows that were not loaded when {column} is one of: {values}"
        return f"accept extra target rows when {column} is one of: {values}"
    if isinstance(rule, IgnoreOuterSpacesRule):
        return f"{column}: accept differences in leading and trailing spaces"
    return f"{column}: accept differences in upper and lower case"


def _not_compared(p: CustomerProfile, source: list[str], target: list[str]) -> list[str]:
    used = [*p.keys, *p.compare]
    left = [f"source {quoted(c)}" for c in source if c not in {x.source for x in used}]
    return left + [f"target {quoted(c)}" for c in target if c not in {x.target for x in used}]


def summary(
    loaded: LoadedProfile, source: list[str], target: list[str], rejected: set[str], path: Path
) -> str:
    """Three lines to put first: Claude Code shows no more of a question, and cuts each one at
    the window's edge. The file's name comes before its folder, which can be long."""
    rules = loaded.profile.agreed
    again = sorted(rejected & {r.id for r in rules})
    return (
        f"Customer profile. Rules that accept differences: {len(rules)}. "
        + (f"You rejected before: {', '.join(again)}. " if again else "")
        + f"Columns not compared: {len(_not_compared(loaded.profile, source, target))}.\n"
        f"Rules: {', '.join(f'{r.id} ({r.type})' for r in rules) or 'none'}\n"
        f"If this text is cut off, read {quoted(path.name)} first. Folder: {quoted(path.parent)}"
    )


def describe(loaded: LoadedProfile, source_columns: list[str], target_columns: list[str]) -> str:
    """The text the user confirms. Written by the server from the parsed profile."""
    p = loaded.profile
    left = _not_compared(p, source_columns, target_columns)
    amounts = [
        _pair_text(a) + (f", currency {_pair_text(a.currency)}" if a.currency else ", no currency")
        for a in p.amounts
    ]
    lines = [
        "Customer profile. Text in quotes is from the file and was not checked by ReconAgent.",
        f"Name, from the file: {quoted(p.name)}",
        f"SHA-256 of the file: {loaded.sha256}",
        f"Key: {', '.join(_pair_text(k) for k in p.keys)}",
        f"Compared columns ({len(p.compare)}): {', '.join(_pair_text(c) for c in p.compare)}",
        f"Amounts: {'; '.join(amounts) or 'none'}",
        f"Control totals by: {_pair_text(p.totals_by) if p.totals_by else 'none'}",
        f"NOT compared, so never checked: {', '.join(left) or 'none'}",
        f"Differences to accept without investigation ({len(p.agreed)} rules):",
    ]
    for rule in p.agreed:
        lines.append(
            f"- {rule.id}: {rule_text(rule)}. Reason, from the file: {quoted(rule.reason)}"
        )
    return "\n".join(lines)


# --- rules as evidence --------------------------------------------------------------------


def _value_mismatch(rule: AgreedRule, condition: str) -> str:
    return (
        "SELECT mismatch_id FROM mismatches WHERE kind = 'value_mismatch' "
        f"AND source_column = {ql(rule.column)} AND {condition}"
    )


def rule_sql(rule: AgreedRule) -> str:
    if isinstance(rule, SameDateRule):
        return _value_mismatch(
            rule,
            f"regexp_full_match(source_value, {ql(DATE_SHAPES[rule.source_format])}) "
            f"AND regexp_full_match(target_value, {ql(DATE_SHAPES[rule.target_format])}) "
            f"AND try_strptime(source_value, {ql(rule.source_format)}) = "
            f"try_strptime(target_value, {ql(rule.target_format)})",
        )
    if isinstance(rule, ValueMapRule):
        # CASE and not one OR per pair: planning thousands of ORs takes minutes.
        cases = " ".join(f"WHEN {ql(a)} THEN {ql(b)}" for a, b in rule.map.items())
        return _value_mismatch(rule, f"target_value = CASE source_value {cases} END")
    if isinstance(rule, NumericToleranceRule):
        # NULL for a blank or unreadable value, so those never match.
        difference = f"({amount_sql('source_value')}) - ({amount_sql('target_value')})"
        return _value_mismatch(
            rule, f"abs({difference}) <= CAST({ql(rule.max_difference)} AS DECIMAL(38,6))"
        )
    if isinstance(rule, IgnoreOuterSpacesRule):
        return _value_mismatch(rule, "trim(source_value, ' ') = trim(target_value, ' ')")
    if isinstance(rule, IgnoreCaseRule):
        return _value_mismatch(rule, "lower(source_value) = lower(target_value)")
    kind, table = (
        ("missing_in_target", "src_keyed")
        if rule.side == "source"
        else ("extra_in_target", "tgt_keyed")
    )
    values = ", ".join(ql(v) for v in rule.values)
    column = f"r.{qi(rule.column)}"
    # One row of the key with another value is enough to leave the whole key unexplained.
    return (
        f"SELECT m.mismatch_id FROM mismatches AS m WHERE m.kind = '{kind}' AND NOT EXISTS ("
        f"SELECT 1 FROM {table} AS r WHERE r._key = m.record_key "
        f"AND ({column} IS NULL OR {column} NOT IN ({values})))"
    )


CATEGORIES = {
    "same_date": "format_difference",
    "value_map": "format_difference",
    "numeric_tolerance": "rounding",
    "excluded_rows": "missing_rows",
    "ignore_outer_spaces": "whitespace_or_case",
    "ignore_case": "whitespace_or_case",
}


def rule_finding(rule: AgreedRule, count: int) -> FindingInput:
    category = CATEGORIES[rule.type]
    if isinstance(rule, ExcludedRowsRule) and rule.side == "target":
        category = "extra_rows"
    return FindingInput(
        title=f"Agreed rule {rule.id} ({rule.type})",
        category=category,  # type: ignore[arg-type]
        real_issue=False,
        evidence_sql=rule_sql(rule),
        claimed_count=count,
        explanation=f"The customer profile says: {rule_text(rule)}.",
        business_impact=f"Accepted in the profile. Reason, from the file: {quoted(rule.reason)}",
        suggested_fix="None needed while the agreement stands.",
    )


def count_rule(con: duckdb.DuckDBPyConnection, rule: AgreedRule) -> int:
    return int(execute(con, f"SELECT count(*) FROM ({rule_sql(rule)})", RULE_TIMEOUT)[1][0][0])


def not_followed(
    con: duckdb.DuckDBPyConnection, rule: AgreedRule, mapping: Mapping
) -> tuple[int, str]:
    """Records where the agreed change did not happen. They match, so no mismatch shows them."""
    if isinstance(rule, ValueMapRule):
        pair = next(p for p in mapping.compare if p.source == rule.column)
        s, t = f"s.{qi(pair.source)}", f"t.{qi(pair.target)}"
        old = ", ".join(ql(k) for k in rule.map)
        unique = "SELECT _key FROM {} WHERE _key IS NOT NULL GROUP BY _key HAVING count(*) = 1"
        n = one(
            con,
            f"SELECT count(*) FROM src_keyed s JOIN tgt_keyed t ON t._key = s._key "
            f"WHERE {s} IN ({old}) AND {t} = {s} "
            f"AND s._key IN ({unique.format('src_keyed')}) "
            f"AND s._key IN ({unique.format('tgt_keyed')})",
        )[0]
        return int(n), "matched records still hold the old value"
    if isinstance(rule, ExcludedRowsRule) and rule.side == "source":
        values = ", ".join(ql(v) for v in rule.values)
        n = one(
            con,
            f"SELECT count(*) FROM src_keyed s WHERE s.{qi(rule.column)} IN ({values}) "
            "AND EXISTS (SELECT 1 FROM tgt_keyed t WHERE t._key = s._key)",
        )[0]
        return int(n), "excluded source rows were loaded anyway"
    return 0, ""


def rejected_rules(meta: JobMeta) -> set[str]:
    out = {f.agreed_rule for f in meta.findings if f.decision == "rejected" and f.agreed_rule}
    return out | set(meta.profile.rejected_rules if meta.profile else [])


def rule_result(
    con: duckdb.DuckDBPyConnection,
    rule: AgreedRule,
    mapping: Mapping,
    finding_id: str | None,
    rejected: bool = False,
) -> RuleResult:
    broken, what = (0, "") if rejected else not_followed(con, rule, mapping)
    return RuleResult(
        rule_id=rule.id,
        type=rule.type,
        matched=count_rule(con, rule),
        finding_id=finding_id,
        not_followed=broken,
        rejected=rejected,
        warning=f"Rule {rule.id} was not followed: {broken:,} {what}." if broken else "",
    )


def results_text(results: list[RuleResult]) -> list[str]:
    """One plain line per rule, then the warnings."""
    lines = [
        f"{r.rule_id} ({r.type}): "
        + (
            f"rejected, so not applied (it would cover {r.matched:,} mismatches)"
            if r.rejected
            else f"{r.matched:,} mismatches ({r.finding_id or 'NOT applied'})"
            if r.matched
            else "matched nothing"
        )
        for r in results
    ]
    return lines + [f"WARNING: {r.warning}" for r in results if r.warning]


def recode_for_totals(meta: JobMeta) -> dict[str, str]:
    """Agreed code changes for the totals_by column, unless the user rejected the rule."""
    if meta.profile is None or meta.mapping is None or meta.mapping.totals_by is None:
        return {}
    rejected = rejected_rules(meta)
    out: dict[str, str] = {}
    for rule in meta.profile.profile.agreed:
        if (
            isinstance(rule, ValueMapRule)
            and rule.column == meta.mapping.totals_by.source
            and rule.id not in rejected
        ):
            out = {**rule.map, **out}
    return out


MAX_LISTED = 20


def recode_note(meta: JobMeta) -> str:
    """Said under the control totals, because a recode moves money between groups there."""
    recode = recode_for_totals(meta)
    if not recode or meta.profile is None:
        return ""
    pairs = [f"{quoted(a)} as {quoted(b)}" for a, b in recode.items()]
    more = f" and {len(pairs) - MAX_LISTED:,} more" if len(pairs) > MAX_LISTED else ""
    return (
        f"Source codes are counted under the code the profile maps them to ({agreement_text(meta.profile)}): "
        f"{', '.join(pairs[:MAX_LISTED])}{more}."
    )


def job_bridge(con: duckdb.DuckDBPyConnection, meta: JobMeta, live: list[Finding]) -> Bridge | None:
    """The money bridge of a job, with everything its reader has to be told."""
    money = bridge(
        con,
        meta.mapping,
        live,
        recode_for_totals(meta),
        recode_note(meta),
        (meta.source.float_columns, meta.target.float_columns),
    )
    if money and meta.profile and not is_confirmed(meta.profile):
        money.agreement = agreement_text(meta.profile)
    return money


def is_confirmed(profile: AppliedProfile | None) -> bool:
    return profile is not None and profile.label == CONFIRMED


def agreement_text(profile: AppliedProfile | None) -> str:
    """Who agreed. Anything but a direct answer from the user is said to be unconfirmed."""
    if profile is None:
        return "agreement unknown, not confirmed by you"
    if profile.label in (CONFIRMED, APPLIED_FROM_CLI):
        return profile.label
    return f"{profile.label}, not confirmed by you"


# --- export -------------------------------------------------------------------------------


def export(meta: JobMeta) -> str:
    """The job's mapping, amounts and every applied rule the user did not reject, as YAML."""
    if meta.mapping is None:
        raise ValueError("This job has no mapping yet, so there is nothing to export.")
    rejected = rejected_rules(meta)
    rules = meta.profile.profile.agreed if meta.profile else []

    def pair(p: ColumnPair) -> dict[str, str]:
        return {"source": p.source, "target": p.target}

    data: dict[str, Any] = {
        "version": 1,
        "name": meta.profile.profile.name
        if meta.profile
        else one_line(meta.name)[:140].strip() or "recon",
        "keys": [pair(k) for k in meta.mapping.keys],
        "compare": [pair(c) for c in meta.mapping.compare],
    }
    if meta.mapping.amounts:
        data["amounts"] = [
            {**pair(a), **({"currency": pair(a.currency)} if a.currency else {})}
            for a in meta.mapping.amounts
        ]
    if meta.mapping.totals_by:
        data["totals_by"] = pair(meta.mapping.totals_by)
    data["agreed"] = [r.model_dump() for r in rules if r.id not in rejected]
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)
    readable = not any(reveal(ch) != ch for ch in text if ch not in " \n")
    if not readable:
        # YAML would keep hidden characters as they are, and read U+0085 back as a space.
        text = yaml.safe_dump(data, sort_keys=False, width=100)
    if len(text.encode("utf-8")) > MAX_BYTES:  # a long value map: one line instead of many
        text = yaml.safe_dump(
            data, sort_keys=False, allow_unicode=readable, width=10**9, default_flow_style=True
        )
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError(f"The exported profile would be larger than {MAX_BYTES // 1024} KB.")
    if parse(text.encode("utf-8")).profile != CustomerProfile.model_validate(data):
        raise ValueError("The exported profile would not load back unchanged, so it was not saved.")
    return text


def read_limited(path: Path) -> bytes:
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    with path.open("rb") as fh:
        return fh.read(MAX_BYTES + 1)
