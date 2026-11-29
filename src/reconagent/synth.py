"""Generate a source and a target customer file with known, planted problems.

The planted problems are the ground truth for tests and evals. Because we know exactly
which mismatches each problem causes, an agent's findings can be scored with plain set
arithmetic. No AI judge is needed for the core metrics.

The source uses SAP customer master field names (KUNNR, NAME1, ...), the target uses plain
English names, like a typical migration. All data is made up.
"""

from __future__ import annotations

import csv
import random
import re
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from pydantic import BaseModel

from .models import Category, ColumnPair, Mapping, MismatchKind

COLUMN_MAP = {
    "KUNNR": "customer_id",
    "NAME1": "customer_name",
    "LAND1": "country_code",
    "ORT01": "city",
    "PSTLZ": "postal_code",
    "STATUS": "status",
    "CREDIT_LIMIT": "credit_limit",
    "ERDAT": "created_on",
    "SMTP_ADDR": "email",
}
TARGET_ORDER = [
    "customer_id",
    "customer_name",
    "email",
    "status",
    "country_code",
    "city",
    "postal_code",
    "credit_limit",
    "created_on",
]
EMAIL_LIMIT = 30

CITIES: dict[str, list[tuple[str, str]]] = {
    "DE": [("Dresden", "01067"), ("Leipzig", "04109"), ("Berlin", "10115"), ("Munich", "80331")],
    "FR": [("Paris", "75001"), ("Lyon", "69001"), ("Bourg-en-Bresse", "01000"), ("Nice", "06000")],
    "US": [("Boston", "02108"), ("Newark", "07102"), ("Chicago", "60601"), ("Portland", "97201")],
    "IN": [("Mumbai", "400001"), ("Bengaluru", "560001"), ("Surat", "395003"), ("Pune", "411001")],
    "GB": [("London", "SW1A 1AA"), ("Leeds", "LS1 1UR"), ("Bristol", "BS1 4DJ")],
    "NL": [("Amsterdam", "1012 AB"), ("Utrecht", "3511 AA"), ("Rotterdam", "3011 AA")],
}
COUNTRY_WEIGHTS = [25, 20, 20, 20, 8, 7]
PREFIXES = [
    "Apex",
    "Blue River",
    "Cedar",
    "Delta",
    "Evergreen",
    "Falcon",
    "Granite",
    "Harbor",
    "Ivory",
    "Juniper",
    "Kestrel",
    "Lotus",
    "Meridian",
    "Northwind",
    "Orchid",
    "Summit",
]
INDUSTRIES = [
    "Traders",
    "Foods",
    "Logistics",
    "Pharma",
    "Textiles",
    "Motors",
    "Retail",
    "Chemicals",
    "Packaging",
    "Electronics",
]
SUFFIXES = ["GmbH", "Ltd", "Pvt Ltd", "Inc", "SA", "BV", "LLC"]
LOCALS = ["info", "sales", "accounts", "billing", "accounts.payable", "procurement.team"]


class PlantedDefect(BaseModel):
    name: str
    description: str
    categories: list[Category]
    real_issue: bool | None  # None means it is a judgement call and is not graded
    kind: MismatchKind
    source_column: str | None
    mismatch_ids: list[str]


class Truth(BaseModel):
    seed: int
    rows: int
    mapping: Mapping
    defects: list[PlantedDefect]


def generate(
    rows: int = 2000, seed: int = 7
) -> tuple[list[dict[str, str]], list[dict[str, str]], Truth]:
    rng = random.Random(seed)
    source: list[dict[str, str]] = []
    three_decimals: set[str] = set()
    padded: set[str] = set()
    for i in range(rows):
        key = f"{100000 + i:010d}"
        country = rng.choices(list(CITIES), weights=COUNTRY_WEIGHTS)[0]
        city, postal = rng.choice(CITIES[country])
        prefix, industry = rng.choice(PREFIXES), rng.choice(INDUSTRIES)
        name = f"{prefix} {industry} {rng.choice(SUFFIXES)}"
        if rng.random() < 0.05:
            name += "  "
            padded.add(key)
        domain = re.sub(r"[^a-z]", "", (prefix + industry).lower()) + ".com"
        cents = rng.randint(50_000, 5_000_000)
        if rng.random() < 0.15:
            credit = f"{Decimal(cents * 10 + rng.randint(1, 9)) / 1000:.3f}"
            three_decimals.add(key)
        else:
            credit = f"{Decimal(cents) / 100:.2f}"
        created = date(2005, 1, 1) + timedelta(days=rng.randint(0, 7300))
        source.append(
            {
                "KUNNR": key,
                "NAME1": name,
                "LAND1": country,
                "ORT01": city,
                "PSTLZ": postal,
                "STATUS": "ACTIVE" if rng.random() < 0.9 else "INACTIVE",
                "CREDIT_LIMIT": credit,
                "ERDAT": created.strftime("%d.%m.%Y"),
                "SMTP_ADDR": f"{rng.choice(LOCALS)}@{domain}",
            }
        )

    keys = [r["KUNNR"] for r in source]
    blocked = set(rng.sample(keys, max(3, rows * 7 // 1000)))
    for r in source:
        if r["KUNNR"] in blocked:
            r["STATUS"] = "BLOCKED"

    remaining = [r for r in source if r["KUNNR"] not in blocked]
    dup_keys = set(rng.sample([r["KUNNR"] for r in remaining], max(2, rows // 250)))
    unique_remaining = [r for r in remaining if r["KUNNR"] not in dup_keys]
    city_keys = set(rng.sample([r["KUNNR"] for r in unique_remaining], max(3, rows // 330)))

    target: list[dict[str, str]] = []
    for r in remaining:
        k = r["KUNNR"]
        city = r["ORT01"]
        if k in city_keys:
            city = rng.choice([c for c, _ in CITIES[r["LAND1"]] if c != city])
        postal = r["PSTLZ"].lstrip("0") if r["PSTLZ"].isdigit() else r["PSTLZ"]
        row = {
            "customer_id": k,
            "customer_name": r["NAME1"].rstrip(),
            "email": r["SMTP_ADDR"][:EMAIL_LIMIT],
            "status": r["STATUS"],
            "country_code": r["LAND1"],
            "city": city,
            "postal_code": postal,
            "credit_limit": str(
                Decimal(r["CREDIT_LIMIT"]).quantize(Decimal("0.01"), ROUND_HALF_UP)
            ),
            "created_on": datetime.strptime(r["ERDAT"], "%d.%m.%Y").date().isoformat(),
        }
        target.append(row)
        if k in dup_keys:
            target.append(dict(row))

    test_keys = [f"{9_990_000 + j:010d}" for j in range(1, 4)]
    for j, k in enumerate(test_keys, start=1):
        target.append(
            {
                "customer_id": k,
                "customer_name": f"TEST CUSTOMER {j}",
                "email": "test@example.com",
                "status": "ACTIVE",
                "country_code": "DE",
                "city": "Berlin",
                "postal_code": "10115",
                "credit_limit": "0.00",
                "created_on": "2026-11-01",
            }
        )
    rng.shuffle(target)

    def vids(col: str, pick: set[str] | None = None) -> list[str]:
        return [
            f"value:{r['KUNNR']}:{col}"
            for r in unique_remaining
            if pick is None or r["KUNNR"] in pick
        ]

    long_email = {r["KUNNR"] for r in unique_remaining if len(r["SMTP_ADDR"]) > EMAIL_LIMIT}
    zero_postal = {
        r["KUNNR"] for r in unique_remaining if r["PSTLZ"].isdigit() and r["PSTLZ"].startswith("0")
    }
    defects = [
        PlantedDefect(
            name="date_format",
            description="ERDAT exported as DD.MM.YYYY, created_on stored as ISO YYYY-MM-DD",
            categories=["format_difference"],
            real_issue=False,
            kind="value_mismatch",
            source_column="ERDAT",
            mismatch_ids=vids("ERDAT"),
        ),
        PlantedDefect(
            name="rounding",
            description="Credit limits with 3 decimals rounded to 2 in the target",
            categories=["rounding"],
            real_issue=None,
            kind="value_mismatch",
            source_column="CREDIT_LIMIT",
            mismatch_ids=vids("CREDIT_LIMIT", three_decimals),
        ),
        PlantedDefect(
            name="trailing_spaces",
            description="Trailing spaces in NAME1 trimmed in the target",
            categories=["whitespace_or_case", "format_difference"],
            real_issue=False,
            kind="value_mismatch",
            source_column="NAME1",
            mismatch_ids=vids("NAME1", padded),
        ),
        PlantedDefect(
            name="email_truncated",
            description=f"Emails longer than {EMAIL_LIMIT} characters cut off in the target",
            categories=["truncation"],
            real_issue=True,
            kind="value_mismatch",
            source_column="SMTP_ADDR",
            mismatch_ids=vids("SMTP_ADDR", long_email),
        ),
        PlantedDefect(
            name="postal_leading_zeros",
            description="Postal codes lost their leading zeros in the target",
            categories=["format_difference", "value_change"],
            real_issue=True,
            kind="value_mismatch",
            source_column="PSTLZ",
            mismatch_ids=vids("PSTLZ", zero_postal),
        ),
        PlantedDefect(
            name="wrong_city",
            description="A few cities changed to another city in the same country",
            categories=["value_change"],
            real_issue=True,
            kind="value_mismatch",
            source_column="ORT01",
            mismatch_ids=vids("ORT01", city_keys),
        ),
        PlantedDefect(
            name="blocked_not_loaded",
            description="Customers with STATUS = BLOCKED were not loaded",
            categories=["missing_rows"],
            real_issue=True,
            kind="missing_in_target",
            source_column=None,
            mismatch_ids=[f"missing:{k}" for k in sorted(blocked)],
        ),
        PlantedDefect(
            name="test_rows",
            description="Test customers exist only in the target",
            categories=["extra_rows"],
            real_issue=True,
            kind="extra_in_target",
            source_column=None,
            mismatch_ids=[f"extra:{k}" for k in test_keys],
        ),
        PlantedDefect(
            name="duplicate_load",
            description="Some customers were loaded twice into the target",
            categories=["duplicate_keys"],
            real_issue=True,
            kind="duplicate_key_target",
            source_column=None,
            mismatch_ids=[f"dup_tgt:{k}" for k in sorted(dup_keys)],
        ),
    ]
    mapping = Mapping(
        keys=[ColumnPair(source="KUNNR", target="customer_id")],
        compare=[ColumnPair(source=s, target=t) for s, t in COLUMN_MAP.items() if s != "KUNNR"],
    )
    truth = Truth(
        seed=seed, rows=rows, mapping=mapping, defects=[d for d in defects if d.mismatch_ids]
    )
    return source, [{c: r[c] for c in TARGET_ORDER} for r in target], truth


def write_dataset(out_dir: Path, rows: int = 2000, seed: int = 7) -> tuple[Path, Path, Path]:
    source, target, truth = generate(rows, seed)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = (out_dir / "source.csv", out_dir / "target.csv", out_dir / "truth.json")
    for path, data in ((paths[0], source), (paths[1], target)):
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(data[0]))
            writer.writeheader()
            writer.writerows(data)
    paths[2].write_text(truth.model_dump_json(indent=2), "utf-8")
    return paths
