"""Job-level operations. The MCP server and the CLI are thin wrappers around these."""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import sys
from pathlib import Path, PureWindowsPath
from typing import Literal

import duckdb

from . import compare
from .customer_profile import (
    LoadedProfile,
    agreement_text,
    check_profile_columns,
    check_rules,
    count_rule,
    describe,
    export,
    job_bridge,
    parse,
    read_limited,
    rejected_rules,
    rule_finding,
    rule_result,
    summary,
    to_mapping,
)
from .diff import check_columns, run_diff
from .jobs import Job, now_iso
from .loader import load_table
from .mapping import suggest_mapping
from .models import (
    CONFIRMED,
    AmountPair,
    AppliedProfile,
    Bridge,
    ColumnPair,
    ColumnProfile,
    Comparison,
    DiffSummary,
    Finding,
    FindingInput,
    FindingsView,
    JobMeta,
    JobSummary,
    Mapping,
    MismatchKind,
    ProfileApplied,
    QueryResult,
    ReportPaths,
    Review,
    RuleResult,
    Verification,
)
from .money import check_amounts
from .profile import profile_column
from .report import write_report
from .review import record_decision, record_review
from .sql import ql, run_readonly, sandbox
from .verify import active, coverage, verify_and_save

GLOB_CHARS = set("*?[]{}")
DEFAULT_MAX_FILE_MB = 2048


def _project_dir() -> Path:
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path.cwd()).resolve()


def allowed_roots() -> list[Path]:
    """Folders start_recon may read from: the project folder, plus any listed in
    RECONAGENT_DATA_DIRS (separated by os.pathsep). The model can be steered by the data it
    reads, so it must not be able to load arbitrary files, such as SSH keys or .env files."""
    extra = os.environ.get("RECONAGENT_DATA_DIRS", "")
    return [_project_dir(), *(Path(p).resolve() for p in extra.split(os.pathsep) if p.strip())]


def resolve_path(raw: str) -> Path:
    text = raw.strip()
    # UNC and device paths are refused before anything resolves them: resolving \\host\share
    # already makes a network request that can leak the Windows login hash.
    if text.startswith(("\\\\", "//")) or PureWindowsPath(text).drive.startswith("\\\\"):
        raise ValueError("Network and device paths are not allowed. Copy the file locally first.")
    if GLOB_CHARS & set(text):
        raise ValueError(
            f"Paths containing any of {''.join(sorted(GLOB_CHARS))} are not supported, "
            "because DuckDB would treat them as a pattern. Rename the file or folder."
        )
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = _project_dir() / path
    path = path.resolve()
    roots = allowed_roots()
    root = next((r for r in roots if path.is_relative_to(r)), None)
    if root is None:
        raise ValueError(
            f"{path} is outside the project folder. ReconAgent only reads files under "
            f"{', '.join(str(r) for r in roots)}. To allow another folder, add it to the "
            "RECONAGENT_DATA_DIRS environment variable."
        )
    # Dot-files and dot-folders inside the project hold settings and secrets (.env, .claude,
    # .git, .mcp.json). Only the part below the allowed folder is checked, so a project that
    # itself lives under a dot-folder still works.
    if GLOB_CHARS & set(str(path)):
        raise ValueError(
            f"The resolved path {path} contains one of {''.join(sorted(GLOB_CHARS))}, which DuckDB "
            "would treat as a pattern. Move the file to a folder without those characters."
        )
    hidden = [p for p in path.relative_to(root).parts if p.startswith(".")]
    if not hidden and sys.platform == "win32":
        current = root
        for part in path.relative_to(root).parts:
            current = current / part
            try:
                attrs = current.stat().st_file_attributes
            except OSError:
                break
            if attrs & (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM):
                hidden = [part]
                break
    if hidden:
        raise ValueError(
            f"{path.name}: hidden files and files in hidden folders ({hidden[0]}) are not "
            "loaded. Copy the data to a normal folder in the project."
        )
    if path.is_file():
        limit_mb = int(os.environ.get("RECONAGENT_MAX_FILE_MB", DEFAULT_MAX_FILE_MB))
        size_mb = path.stat().st_size / 1_048_576
        if size_mb > limit_mb:
            raise ValueError(
                f"{path.name} is {size_mb:,.0f} MB, above the {limit_mb:,} MB limit. Raise it "
                "with RECONAGENT_MAX_FILE_MB if you have the memory."
            )
    return path


def _write_connection(job: Job) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(job.db_path))
    con.execute("SET memory_limit = '4GB'")
    con.execute("SET threads = 4")
    con.execute("SET autoinstall_known_extensions = false")
    con.execute("SET TimeZone = 'UTC'")  # a loaded time must not depend on this computer
    return con


def start(
    source_path: str, target_path: str, name: str = "recon", root: Path | None = None
) -> JobSummary:
    source_file, target_file = resolve_path(source_path), resolve_path(target_path)
    job = Job.create(name, root)
    try:
        con = _write_connection(job)
        try:
            source = load_table(con, "src", source_file)
            target = load_table(con, "tgt", target_file)
            suggestion = suggest_mapping(con, source.columns, target.columns)
        finally:
            con.close()
    except Exception:
        shutil.rmtree(job.dir, ignore_errors=True)
        raise
    meta = JobMeta(
        job_id=job.job_id,
        name=name,
        created_at=now_iso(),
        source=source,
        target=target,
        suggestion=suggestion,
    )
    job.save(meta)
    return JobSummary(
        job_id=job.job_id,
        source=source,
        target=target,
        suggestion=suggestion,
        next_step=(
            "Show the user the suggested column pairs and key. Pair any unmatched columns that "
            "clearly mean the same thing (profile_column helps). Get the user's confirmation, "
            "then call set_mapping."
        ),
    )


def _at_risk(meta: JobMeta) -> list[Finding]:
    """Findings that would be lost work. An agreed finding the user has not decided on is not:
    the next diff makes it again from the profile."""
    return [f for f in meta.findings if f.origin != "agreed" or f.decision != "pending"]


def findings_at_risk(job_id: str, root: Path | None = None) -> int:
    job = Job(job_id, root)
    with job.lock:
        return len(_at_risk(job.load()))


def rejections_at_risk(job_id: str, root: Path | None = None) -> list[str]:
    """Agreed rules the user rejected in an earlier diff. A new mapping or profile forgets it."""
    job = Job(job_id, root)
    with job.lock:
        return _earlier_rejections(job.load())


def _earlier_rejections(meta: JobMeta) -> list[str]:
    return meta.profile.rejected_rules if meta.profile else []


Snapshot = list[tuple[str, str, str]]


def _snapshot(meta: JobMeta) -> Snapshot:
    return [(f.finding_id, f.decision, f.content_hash()) for f in meta.findings]


def _guard_findings(
    job: Job,
    meta: JobMeta,
    discard_findings: bool,
    action: str,
    forgets: bool = False,
    seen: Snapshot | None = None,
) -> None:
    """forgets: the action also drops the list of rules the user rejected before.
    seen: the findings when the user was asked, or when there was nothing to ask about. It is
    compared here, under the job's lock, so nothing saved since then can be thrown away."""
    at_risk = _at_risk(meta)
    rules = _earlier_rejections(meta) if forgets else []
    if not at_risk and not rules:
        return
    if not discard_findings:
        decided = sum(f.decision != "pending" for f in at_risk)
        lost = [f"discard {len(at_risk)} findings ({decided} with the user's decision)"]
        if not at_risk:
            lost = []
        if rules:
            lost.append(f"forget that the user rejected agreed rules ({', '.join(rules)})")
        raise ValueError(
            f"{action} would {' and '.join(lost)}. Ask the user first, then call again with "
            "discard_findings=true."
        )
    if seen is not None and _snapshot(meta) != seen:
        raise ValueError(
            "The findings changed while this call was waiting. Nothing was discarded. Call it again."
        )
    # Keep a copy, so discarded findings and decisions can always be recovered.
    stamp = now_iso().replace(":", "").replace("-", "")
    backup = job.dir / f"job.discarded-{stamp}-{secrets.token_hex(4)}.json"
    with backup.open("x", encoding="utf-8") as fh:  # never overwrite an earlier backup
        fh.write(meta.model_dump_json(indent=2))


def set_mapping(
    job_id: str,
    keys: list[ColumnPair],
    compare: list[ColumnPair] | None = None,
    discard_findings: bool = False,
    root: Path | None = None,
    amounts: list[AmountPair] | None = None,
    totals_by: ColumnPair | None = None,
    seen: Snapshot | None = None,
) -> Mapping:
    job = Job(job_id, root)
    with job.lock:
        meta = job.load()
        _guard_findings(job, meta, discard_findings, "Changing the mapping", True, seen)
        key_set = {(k.source, k.target) for k in keys}
        if compare is None:
            compare = [
                ColumnPair(source=p.source, target=p.target)
                for p in meta.suggestion.pairs
                if (p.source, p.target) not in key_set
            ]
        mapping = Mapping(keys=keys, compare=compare, amounts=amounts or [], totals_by=totals_by)
        check_columns(mapping, meta.source.columns, meta.target.columns)
        check_amounts(mapping)
        meta.mapping = mapping
        meta.profile = None  # a mapping set by hand is no longer the customer's profile
        meta.diff = None
        meta.findings = []  # findings belong to one mapping; a new mapping starts fresh
        job.save(meta)
        return mapping


def load_profile(path: str) -> LoadedProfile:
    resolved = resolve_path(path)
    if resolved.suffix.lower() not in (".yaml", ".yml"):
        raise ValueError("A customer profile must be a .yaml or .yml file.")
    return parse(read_limited(resolved))


def _profile_mapping(meta: JobMeta, loaded: LoadedProfile) -> Mapping:
    check_profile_columns(loaded.profile, meta.source.columns, meta.target.columns)
    mapping = to_mapping(loaded.profile)
    check_columns(mapping, meta.source.columns, meta.target.columns)
    check_amounts(mapping)
    return mapping


def profile_text(
    job_id: str, loaded: LoadedProfile, discard_findings: bool = False, root: Path | None = None
) -> str:
    """The text to confirm. Fails first if the profile could not be applied anyway."""
    job = Job(job_id, root)
    with job.lock:
        meta = job.load()
        _profile_mapping(meta, loaded)
        if not discard_findings:
            _guard_findings(job, meta, False, "Applying a profile")
        text = describe(loaded, meta.source.columns, meta.target.columns)
        again = sorted(rejected_rules(meta) & {r.id for r in loaded.profile.agreed})
        if again:
            text += f"\nYou rejected these rules before, and this applies them again: {', '.join(again)}."
        return text


def profile_question(
    job_id: str,
    loaded: LoadedProfile,
    path: str,
    discard_findings: bool = False,
    root: Path | None = None,
) -> str:
    """profile_text, after three lines with what matters most, for clients that fold the rest."""
    text = profile_text(job_id, loaded, discard_findings, root)
    job = Job(job_id, root)
    with job.lock:
        meta = job.load()
    columns = (meta.source.columns, meta.target.columns)
    return f"{summary(loaded, *columns, rejected_rules(meta), resolve_path(path))}\n\n{text}"


def apply_profile(
    job_id: str,
    loaded: LoadedProfile,
    label: str,
    discard_findings: bool = False,
    root: Path | None = None,
    seen: Snapshot | None = None,
) -> ProfileApplied:
    """Use exactly this parsed profile: its mapping now, its rules after the next diff."""
    job = Job(job_id, root)
    with job.lock:
        meta = job.load()
        mapping = _profile_mapping(meta, loaded)
        # Only the user's own answer brings back a rule the user rejected.
        _guard_findings(job, meta, discard_findings, "Applying a profile", label != CONFIRMED, seen)
        meta.mapping = mapping
        meta.profile = AppliedProfile(profile=loaded.profile, sha256=loaded.sha256, label=label)
        meta.diff = None
        meta.findings = []
        job.save(meta)
        return ProfileApplied(
            job_id=job_id,
            label=label,
            sha256=loaded.sha256,
            text=describe(loaded, meta.source.columns, meta.target.columns),
            next_step="Call run_diff. The agreed rules are verified and applied there; "
            "investigate only what is left unexplained.",
        )


def agreement(job_id: str, root: Path | None = None) -> str:
    job = Job(job_id, root)
    with job.lock:
        return agreement_text(job.load().profile)


def export_profile(job_id: str, out: Path, root: Path | None = None) -> None:
    job = Job(job_id, root)
    with job.lock:
        text = export(job.load())
    with out.open("x", encoding="utf-8", newline="\n") as fh:  # never overwrite a file
        fh.write(text)


def _apply_rules(job: Job, meta: JobMeta) -> list[RuleResult]:
    """Turn each agreed rule into a finding, through the same verifier as any other."""
    assert meta.profile is not None and meta.mapping is not None
    check_rules(meta.profile.profile)  # job.json is re-checked, not trusted
    results: list[RuleResult] = []
    for rule in meta.profile.profile.agreed:
        if rule.id in meta.profile.rejected_rules:
            with sandbox(job.db_path, deterministic=True) as con:
                results.append(rule_result(con, rule, meta.mapping, None, rejected=True))
            continue
        with sandbox(job.db_path, deterministic=True) as con:
            count = count_rule(con, rule)
        saved = (
            verify_and_save(job, meta, rule_finding(rule, count), agreed_rule=rule.id)
            if count
            else None
        )
        with sandbox(job.db_path, deterministic=True) as con:
            result = rule_result(con, rule, meta.mapping, saved.finding_id if saved else None)
        if saved and not saved.verified:
            result.warning = f"Rule {rule.id} was not applied: {' '.join(saved.notes)}"
        results.append(result)
    return results


def diff(
    job_id: str,
    discard_findings: bool = False,
    root: Path | None = None,
    seen: Snapshot | None = None,
) -> DiffSummary:
    job = Job(job_id, root)
    with job.lock:
        meta = job.load()
        if meta.mapping is None:
            raise ValueError("Set the mapping first with set_mapping.")
        _guard_findings(job, meta, discard_findings, "Running the diff again", seen=seen)
        con = _write_connection(job)
        con.execute("SET enable_external_access = false")  # the diff never reads files
        try:
            summary = run_diff(con, meta.mapping)
        finally:
            con.close()
        meta.diff = summary
        meta.findings = []
        job.save(meta)
        if meta.profile is not None:
            meta.diff.agreed_rules = _apply_rules(job, meta)
            meta.diff.agreement = agreement_text(meta.profile)
            job.save(meta)
        return meta.diff


def findings_snapshot(job_id: str, root: Path | None = None) -> Snapshot:
    """(id, decision, content hash) for every finding, to detect changes during a prompt."""
    job = Job(job_id, root)
    with job.lock:
        return _snapshot(job.load())


def get_finding(job_id: str, finding_id: str, root: Path | None = None) -> Finding:
    """Look a finding up without computing coverage, so a prompt to the user can never be
    blocked by slow evidence."""
    job = Job(job_id, root)
    with job.lock:
        for f in job.load().findings:
            if f.finding_id == finding_id:
                return f
    raise ValueError(f"No finding {finding_id!r}.")


def has_diff(job_id: str, root: Path | None = None) -> bool:
    job = Job(job_id, root)
    with job.lock:
        return job.load().diff is not None


def profile(
    job_id: str, side: Literal["source", "target"], column: str, root: Path | None = None
) -> ColumnProfile:
    job = Job(job_id, root)
    with job.lock:
        meta = job.load()
        columns = meta.source.columns if side == "source" else meta.target.columns
        if column not in columns:
            raise ValueError(f"No column {column!r} in {side}. Columns: {columns}")
        with sandbox(job.db_path) as con:
            return profile_column(con, side, column)


def sample(
    job_id: str,
    kind: MismatchKind | None = None,
    source_column: str | None = None,
    limit: int = 20,
    root: Path | None = None,
) -> QueryResult:
    job = Job(job_id, root)
    with job.lock:
        meta = job.load()
        if meta.diff is None:
            raise ValueError("Run run_diff first.")
        if source_column is not None and source_column not in meta.source.columns:
            raise ValueError(f"No source column {source_column!r}.")
        order = "ORDER BY hash(m.mismatch_id)"
        if kind in ("missing_in_target", "duplicate_key_source"):
            sql = (
                "SELECT m.mismatch_id, s.* EXCLUDE (_key) FROM mismatches m "
                f"JOIN src_keyed s ON s._key = m.record_key WHERE m.kind = {ql(kind)} {order}"
            )
        elif kind in ("extra_in_target", "duplicate_key_target"):
            sql = (
                "SELECT m.mismatch_id, t.* EXCLUDE (_key) FROM mismatches m "
                f"JOIN tgt_keyed t ON t._key = m.record_key WHERE m.kind = {ql(kind)} {order}"
            )
        else:
            filters = []
            if kind:
                filters.append(f"m.kind = {ql(kind)}")
            if source_column:
                filters.append(f"m.source_column = {ql(source_column)}")
            where = f"WHERE {' AND '.join(filters)}" if filters else ""
            sql = (
                "SELECT m.mismatch_id, m.kind, m.record_key, m.source_column, m.source_value, "
                f"m.target_value, m.detail FROM mismatches m {where} {order}"
            )
        return run_readonly(job.db_path, sql, limit)


def sql(job_id: str, query: str, limit: int = 100, root: Path | None = None) -> QueryResult:
    job = Job(job_id, root)
    with job.lock:
        job.load()
        return run_readonly(job.db_path, query, limit)


def submit(
    job_id: str, finding: FindingInput, replace_id: str | None = None, root: Path | None = None
) -> Verification:
    job = Job(job_id, root)
    with job.lock:
        return verify_and_save(job, job.load(), finding, replace_id)


def findings(job_id: str, root: Path | None = None) -> FindingsView:
    job = Job(job_id, root)
    with job.lock:
        meta = job.load()
        if meta.diff is None:
            raise ValueError("Run run_diff first.")
        with sandbox(job.db_path, deterministic=True) as con:
            cov = coverage(con, meta.findings)
            money = job_bridge(con, meta, active(meta.findings))
        return FindingsView(
            findings=meta.findings,
            coverage=cov,
            bridge=money,
            agreement=agreement_text(meta.profile) if meta.profile else "",
            agreed_rules=[
                r.model_copy(update={"rejected": True, "not_followed": 0, "warning": ""})
                if r.rule_id in rejected_rules(meta)
                else r
                for r in meta.diff.agreed_rules
            ],
        )


def money_bridge(job_id: str, root: Path | None = None) -> Bridge | None:
    """The money bridge on its own, or None when the mapping has no amounts."""
    return findings(job_id, root).bridge


def review(job_id: str, finding_id: str, result: Review, root: Path | None = None) -> Finding:
    job = Job(job_id, root)
    with job.lock:
        meta = job.load()
        finding = record_review(meta, finding_id, result)
        job.save(meta)
        return finding


def decide(
    job_id: str,
    finding_id: str,
    decision: Literal["accepted", "rejected"],
    note: str = "",
    source: str = "",
    expected_hash: str | None = None,
    root: Path | None = None,
) -> Finding:
    job = Job(job_id, root)
    with job.lock:
        meta = job.load()
        finding = record_decision(meta, finding_id, decision, note, source, expected_hash)
        job.save(meta)
        return finding


def report(job_id: str, root: Path | None = None) -> ReportPaths:
    job = Job(job_id, root)
    with job.lock:
        return write_report(job, job.load())


def compare_loads(job_ids: list[str], root: Path | None = None) -> Comparison:
    return compare.compare_loads([Job(i, root) for i in job_ids])
