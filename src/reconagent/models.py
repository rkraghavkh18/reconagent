"""Data models shared by the engine, the MCP tools and the report.

Pydantic turns each model into a JSON schema. The MCP server sends those schemas to
Claude, so these classes are also the contract the agent has to follow.
"""

from __future__ import annotations

import unicodedata
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MismatchKind = Literal[
    "missing_in_target",
    "extra_in_target",
    "duplicate_key_source",
    "duplicate_key_target",
    "value_mismatch",
    "null_key_source",
    "null_key_target",
]

Category = Literal[
    "format_difference",
    "rounding",
    "whitespace_or_case",
    "truncation",
    "missing_rows",
    "extra_rows",
    "duplicate_keys",
    "value_change",
    "unit_or_scale",
    "mapping_error",
    "other",
]

# Who agreed to something. Only the server sets these, never the model.
CONFIRMED = "confirmed by you"
RELAYED = "relayed by the assistant"
APPLIED_FROM_CLI = "applied from the command line, not confirmed"

Cell = str | int | float | bool | None


class SideInfo(BaseModel):
    path: str
    rows: int
    columns: list[str]
    float_columns: list[str] = Field(
        default_factory=list,
        description="Columns the file stores as binary floating point (Parquet or JSON "
        "numbers), so digits past about the 15th were lost before ReconAgent read them",
    )


class ColumnPair(BaseModel):
    source: str = Field(description="Column name in the source file")
    target: str = Field(description="Column name in the target file")


class PairSuggestion(ColumnPair):
    confidence: float = Field(ge=0, le=1)
    reason: str


class KeyCandidate(BaseModel):
    columns: list[ColumnPair] = Field(description="One pair, or several for a composite key")
    source_distinct_ratio: float
    target_distinct_ratio: float
    source_nulls: int
    target_nulls: int

    @model_validator(mode="before")
    @classmethod
    def _accept_single_column_form(cls, data: Any) -> Any:
        # Jobs saved before 0.2.0 stored one key column as top-level source/target.
        if isinstance(data, dict) and "columns" not in data and "source" in data:
            data = dict(data)
            data["columns"] = [{"source": data.pop("source"), "target": data.pop("target")}]
        return data


class MappingSuggestion(BaseModel):
    pairs: list[PairSuggestion]
    unmatched_source: list[str]
    unmatched_target: list[str]
    key_candidates: list[KeyCandidate]


class AmountPair(ColumnPair):
    """An amount column on each side, and the columns that hold its currency."""

    currency: ColumnPair | None = Field(
        default=None, description="Currency column on each side. Omit if there is none."
    )


class Mapping(BaseModel):
    keys: list[ColumnPair] = Field(min_length=1)
    compare: list[ColumnPair]
    amounts: list[AmountPair] = Field(default_factory=list)
    totals_by: ColumnPair | None = None


class _FromFile(BaseModel):
    """Part of a profile file: exact types, and nothing we do not know."""

    model_config = ConfigDict(extra="forbid", strict=True)


class ProfilePair(_FromFile):
    source: str = Field(min_length=1, max_length=200)
    target: str = Field(min_length=1, max_length=200)


class ProfileAmount(ProfilePair):
    currency: ProfilePair | None = None


class _Rule(_FromFile):
    # Rule ids appear in titles and warnings, so they are kept to plain characters.
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
    column: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=500)


class SameDateRule(_Rule):
    type: Literal["same_date"]
    source_format: str
    target_format: str


class ValueMapRule(_Rule):
    type: Literal["value_map"]
    map: dict[str, str] = Field(min_length=1)


class NumericToleranceRule(_Rule):
    type: Literal["numeric_tolerance"]
    max_difference: str


class ExcludedRowsRule(_Rule):
    type: Literal["excluded_rows"]
    side: Literal["source", "target"]
    values: list[str] = Field(min_length=1)


class IgnoreOuterSpacesRule(_Rule):
    type: Literal["ignore_outer_spaces"]


class IgnoreCaseRule(_Rule):
    type: Literal["ignore_case"]


AgreedRule = Annotated[
    SameDateRule
    | ValueMapRule
    | NumericToleranceRule
    | ExcludedRowsRule
    | IgnoreOuterSpacesRule
    | IgnoreCaseRule,
    Field(discriminator="type"),
]


class CustomerProfile(_FromFile):
    version: Literal[1]
    name: str = Field(min_length=1, max_length=140)
    keys: list[ProfilePair] = Field(min_length=1)
    compare: list[ProfilePair]
    amounts: list[ProfileAmount] = Field(default_factory=list)
    totals_by: ProfilePair | None = None
    agreed: list[AgreedRule] = Field(default_factory=list)


class AppliedProfile(BaseModel):
    """The profile a job uses, and who agreed to it."""

    profile: CustomerProfile
    sha256: str
    label: str
    rejected_rules: list[str] = Field(
        default_factory=list,
        description="Rules rejected since the profile was applied. They stay out of later diffs.",
    )


class ProfileApplied(BaseModel):
    job_id: str
    label: str
    sha256: str
    text: str = Field(description="What was applied, exactly as the user was shown it")
    next_step: str


class RuleResult(BaseModel):
    """What one agreed rule did in this diff."""

    rule_id: str
    type: str
    matched: int
    finding_id: str | None = Field(description="None when the rule matched nothing")
    not_followed: int = Field(
        default=0, description="Records where the agreed change did not happen"
    )
    rejected: bool = Field(default=False, description="Rejected before, so not applied")
    warning: str = ""


class JobSummary(BaseModel):
    job_id: str
    source: SideInfo
    target: SideInfo
    suggestion: MappingSuggestion
    next_step: str


class ValueCount(BaseModel):
    value: str | None
    count: int


class ColumnProfile(BaseModel):
    side: Literal["source", "target"]
    column: str
    rows: int
    nulls: int
    distinct: int
    min_length: int | None
    max_length: int | None
    numeric_share: float = Field(description="Share of non-null values that parse as numbers")
    date_share: float = Field(description="Share of non-null values that parse as dates")
    top_values: list[ValueCount]


class ExamplePair(BaseModel):
    record_key: str
    source_value: str | None
    target_value: str | None


class ColumnDiff(BaseModel):
    source_column: str
    target_column: str
    mismatches: int
    hints: dict[str, int] = Field(
        description="How many of this column's mismatches each simple rule explains"
    )
    examples: list[ExamplePair]


class GroupHint(BaseModel):
    """A value that most rows in a mismatch group share, such as status = BLOCKED."""

    kind: MismatchKind
    column: str
    value: str | None
    rows_in_group_with_value: int
    rows_in_group: int
    all_rows_with_value: int


class CrossColumnHint(BaseModel):
    """Records where a source column's value shows up in a different target column, such as
    two columns swapped. One cause across two columns, so it belongs in one finding."""

    source_column: str
    found_in_target_column: str
    instead_of_target_column: str
    rows: int


class DiffSummary(BaseModel):
    source_rows: int
    target_rows: int
    source_null_keys: int
    target_null_keys: int
    matched_keys: int
    total_mismatches: int
    by_kind: dict[str, int]
    columns: list[ColumnDiff]
    group_hints: list[GroupHint]
    cross_column_hints: list[CrossColumnHint] = Field(default_factory=list)
    rows_under_duplicate_keys_source: int = Field(
        default=0, description="Source rows whose key is shared, so their values were not compared"
    )
    rows_under_duplicate_keys_target: int = Field(
        default=0, description="Target rows whose key is shared, so their values were not compared"
    )
    key_normalization_matches: int = Field(
        description="Missing keys that match an extra key after trimming, lowercasing "
        "and dropping leading zeros"
    )
    tables: str
    agreed_rules: list[RuleResult] = Field(
        default_factory=list, description="What each rule of the customer profile covered"
    )
    agreement: str = Field(
        default="", description="Who agreed to the customer profile this job uses, if any"
    )


class FindingInput(BaseModel):
    """One explained group of mismatches, as the investigator submits it."""

    title: str = Field(min_length=5, max_length=140, description="One line, no line breaks")
    category: Category
    real_issue: bool = Field(
        description="True when information was lost, added, duplicated or changed. "
        "False when it is the same information in a different form."
    )
    evidence_sql: str = Field(
        min_length=10,
        description="One SELECT that returns a mismatch_id column: exactly the mismatches "
        "this cause explains. The WHERE clause should encode the cause.",
    )
    claimed_count: int = Field(ge=1, description="How many mismatch_ids the evidence returns")
    explanation: str
    business_impact: str
    suggested_fix: str

    @field_validator("title")
    @classmethod
    def _title_is_one_plain_line(cls, value: str) -> str:
        # Control, format (bidi, zero-width) and line or paragraph separator characters could
        # break out of a comment in checks.sql or disguise text, so none are allowed.
        if any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in value):
            raise ValueError("The title must be one line of plain text.")
        return value


class QDResult(BaseModel):
    qd: str = Field(description="Quality dimension id from the review rubric")
    passed: bool
    comment: str


class Review(BaseModel):
    verdict: Literal["accept", "revise", "reject"]
    results: list[QDResult]
    summary: str


class DecisionEvent(BaseModel):
    decision: Literal["accepted", "rejected"]
    source: str
    note: str
    at: str


class Finding(FindingInput):
    finding_id: str
    # Set by the server only. It is not on FindingInput, so the model cannot claim it.
    origin: Literal["investigated", "agreed"] = "investigated"
    agreed_rule: str = Field(default="", description="Id of the profile rule, when agreed")
    verified_count: int
    evidence_fingerprint: str = Field(
        default="", description="count:hash of the verified ids, frozen in the job database"
    )
    kinds: list[str]
    verifier_notes: list[str]
    review: Review | None = None
    decision: Literal["pending", "accepted", "rejected"] = "pending"
    decision_note: str = ""
    decision_source: str = Field(
        default="",
        description="'confirmed by you' when the user answered a prompt from the server, "
        "'relayed by the assistant' when the client could not ask the user directly",
    )
    decision_history: list[DecisionEvent] = Field(default_factory=list)

    def content_hash(self) -> str:
        """Fingerprint of what the user is asked to decide on, so a decision can only be
        saved on exactly the content that was shown."""
        import hashlib

        shown = self.model_dump(
            include={
                "title",
                "category",
                "real_issue",
                "evidence_sql",
                "verified_count",
                "explanation",
                "business_impact",
                "suggested_fix",
                "origin",
            }
        )
        return hashlib.sha256(repr(sorted(shown.items())).encode("utf-8")).hexdigest()


class Coverage(BaseModel):
    total_mismatches: int
    explained: int
    unexplained: int
    real_issue_mismatches: int
    cosmetic_mismatches: int
    agreed_mismatches: int = Field(
        default=0, description="Covered only by rules of the customer profile"
    )
    unexplained_by_kind: dict[str, int]
    unexplained_by_column: dict[str, int]


class AmountEffect(BaseModel):
    """What a set of mismatches does to one amount column in one currency."""

    amount_column: str
    currency: str | None = Field(
        description="None when no currency column was given, '' when the currency is blank"
    )
    net: Decimal = Field(description="Sum of the effects (target minus source)")
    gross: Decimal = Field(description="Sum of the absolute effects; net can hide errors")


class FindingAmounts(BaseModel):
    finding_id: str
    effects: list[AmountEffect]


class BridgePart(BaseModel):
    net: Decimal
    gross: Decimal


class BridgeLine(BaseModel):
    """One amount column in one currency. The nets of the parts add up to the difference."""

    amount_column: str
    target_column: str
    currency: str | None
    source: Decimal
    target: Decimal
    difference: Decimal = Field(description="Target minus source")
    real: BridgePart
    cosmetic: BridgePart
    agreed: BridgePart
    unexplained: BridgePart


class UnparsedAmounts(BaseModel):
    """How one amount was read: its currency columns, and the values that count as 0 in every
    total because they are blank or not plain numbers."""

    amount_column: str
    currency: ColumnPair | None = None
    inexact: list[str] = Field(
        default_factory=list, description="Sides whose file stores this amount as floating point"
    )
    source_blank: int
    source_unreadable: int
    target_blank: int
    target_unreadable: int


class ControlTotal(BaseModel):
    amount_column: str
    currency: str | None
    group: str = Field(description="Value of the totals_by column")
    source: Decimal
    target: Decimal
    difference: Decimal


class Bridge(BaseModel):
    lines: list[BridgeLine]
    findings: list[FindingAmounts]
    unparsed: list[UnparsedAmounts]
    totals_by: ColumnPair | None = None
    control_totals: list[ControlTotal] = Field(
        default_factory=list, description="Totals per group. Not attributed to causes."
    )
    control_totals_left_out: int = 0
    agreement: str = Field(
        default="", description="Who agreed to the profile, unless the user confirmed it"
    )
    recode_note: str = Field(
        default="", description="Source codes an agreed rule translated in the control totals"
    )


class Verification(BaseModel):
    verified: bool
    finding_id: str | None = Field(description="Set when the finding was verified and saved")
    claimed_count: int
    actual_count: int | None
    notes: list[str]
    overlaps: dict[str, int] = Field(description="Shared mismatch_ids with other findings")
    coverage: Coverage
    amounts: list[AmountEffect] = Field(
        default_factory=list, description="Net and gross effect of this finding on each amount"
    )


class FindingsView(BaseModel):
    findings: list[Finding]
    coverage: Coverage
    bridge: Bridge | None = Field(
        default=None, description="Money bridge, when the mapping names amount columns"
    )
    agreement: str = Field(
        default="", description="Who agreed to the customer profile this job uses, if any"
    )
    agreed_rules: list[RuleResult] = Field(default_factory=list)


class QueryResult(BaseModel):
    columns: list[str]
    rows: list[list[Cell]]
    truncated: bool


class QualityDimension(BaseModel):
    id: str
    question: str
    check: str
    fail_if: str


class Rubric(BaseModel):
    name: str
    instructions: str
    dimensions: list[QualityDimension]


class ReportPaths(BaseModel):
    headline: str
    not_compared: list[str] = Field(default_factory=list)
    awaiting_review: int = 0
    html: str
    markdown: str
    checks_sql: str


class JobMeta(BaseModel):
    job_id: str
    name: str
    created_at: str
    source: SideInfo
    target: SideInfo
    suggestion: MappingSuggestion
    mapping: Mapping | None = None
    profile: AppliedProfile | None = None
    diff: DiffSummary | None = None
    findings: list[Finding] = Field(default_factory=list)


LoadStatus = Literal["agreed", "new", "still open", "back", "fixed", "not testable"]


class CauseState(BaseModel):
    """One cause in one load."""

    job_id: str
    state: Literal["open", "clear", "unknown"]
    mismatches: int = 0
    affected: int = Field(default=0, description="Records it affected when it was last open")
    checkable: int = Field(default=0, description="How many of those could be checked here")
    still_different: int = Field(
        default=0, description="How many of those still have the same mismatch, for any reason"
    )
    detail: str = ""


class CauseComparison(BaseModel):
    title: str
    status: LoadStatus = Field(description="Status in the latest load")
    detail: str
    found_as: list[str] = Field(description="Job id and finding id of every finding merged here")
    states: list[CauseState] = Field(description="One per load, oldest first")


class AgreedInLatest(BaseModel):
    rule_id: str
    type: str
    matched: int
    status: Literal["agreed"] = "agreed"
    unconfirmed: str = Field("", description="Who agreed, unless the user confirmed it directly")
    warning: str = ""


class LoadSummary(BaseModel):
    """Counts over the source columns that every load compared."""

    job_id: str
    name: str
    created_at: str
    total: int
    real: int
    cosmetic: int
    agreed: int
    unexplained: int
    agreement: str = ""
    profile_sha256: str = ""
    bridge: Bridge | None = Field(
        default=None, description="Only when every load uses the same amount columns"
    )


class Comparison(BaseModel):
    loads: list[LoadSummary]
    causes: list[CauseComparison]
    agreed: list[AgreedInLatest] = Field(description="Rules agreed in the latest load")
    left_out_columns: list[str]
    warnings: list[str]
    html: str = ""
    markdown: str = ""
