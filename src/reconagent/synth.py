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

from .models import AmountPair, Category, ColumnPair, Mapping, MismatchKind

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


def truth_json(truth: Truth) -> str:
    """Without default values, so a new optional field never changes the existing files."""
    return truth.model_dump_json(indent=2, exclude_defaults=True)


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


ORDER_COLUMNS = {
    "VBELN": "order_id",
    "POSNR": "line_no",
    "KUNNR": "customer_id",
    "NAME1": "customer_name",
    "MATNR": "material",
    "WERKS": "plant",
    "MENGE": "quantity",
    "WAERS": "currency",
    "NETWR": "net_value",
    "AUDAT": "order_date",
    "ABGRU": "rejection_reason",
}
NAMES_PLAIN = [
    "Becker Bau",
    "Schmidt Logistik",
    "Weber Foods",
    "Klein Textil",
    "Wagner Metall",
    "Hoffmann Pharma",
    "Koch Retail",
    "Richter Chemie",
    "Wolf Motors",
    "Neumann Pack",
]
NAMES_UMLAUT = [
    "Müller Handel",
    "Schäfer Technik",
    "Größe Werke",
    "Bäckerei Jürgens",
    "Köhler Elektro",
    "Krüger Möbel",
]


def generate_orders(
    rows: int = 2000, seed: int = 7
) -> tuple[list[dict[str, str]], list[dict[str, str]], Truth]:
    """Sales order lines. Composite key (VBELN + POSNR) and a different set of problems:
    yen amounts divided by 100, mojibake in names, lowercased materials for one plant,
    quantities reformatted, rejected lines dropped, header rows added, and two columns
    swapped in a few rows (one cause across two columns)."""
    rng = random.Random(seed)
    customers = []
    for i in range(60):
        pool = NAMES_UMLAUT if rng.random() < 0.25 else NAMES_PLAIN
        customers.append((f"{200000 + i:010d}", rng.choice(pool) + f" {rng.choice(SUFFIXES)}"))

    source: list[dict[str, str]] = []
    order_no = 0
    while len(source) < rows:
        order_no += 1
        vbeln = f"{4500000000 + order_no:010d}"
        kunnr, name = rng.choice(customers)
        currency = rng.choices(["EUR", "USD", "JPY"], weights=[60, 30, 10])[0]
        ordered = date(2024, 1, 1) + timedelta(days=rng.randint(0, 700))
        for j in range(rng.randint(1, 5)):
            amount = rng.randint(1_000, 900_000)  # in minor units
            net = str(amount) if currency == "JPY" else f"{Decimal(amount) / 100:.2f}"
            source.append(
                {
                    "VBELN": vbeln,
                    "POSNR": f"{(j + 1) * 10:06d}",
                    "KUNNR": kunnr,
                    "NAME1": name,
                    "MATNR": f"MAT-{rng.randint(10000, 99999)}",
                    "WERKS": rng.choice(["1000", "1100", "1200"]),
                    "MENGE": str(rng.randint(1, 250)),
                    "WAERS": currency,
                    "NETWR": net,
                    "AUDAT": ordered.strftime("%Y%m%d"),
                    "ABGRU": "02" if rng.random() < 0.02 else "",
                }
            )
    source = source[:rows]

    def key(r: dict[str, str]) -> str:
        return f"{r['VBELN']}|{r['POSNR']}"

    rejected = {key(r) for r in source if r["ABGRU"] == "02"}
    loaded = [r for r in source if key(r) not in rejected]
    swapped = set(rng.sample([key(r) for r in loaded], max(3, rows // 400)))

    target: list[dict[str, str]] = []
    for r in loaded:
        k = key(r)
        quantity = f"{int(r['MENGE']):.3f}"
        net_value = r["NETWR"]
        if r["WAERS"] == "JPY":
            net_value = f"{Decimal(r['NETWR']) / 100:.2f}"
        if k in swapped:
            quantity, net_value = net_value, quantity
        target.append(
            {
                "order_id": r["VBELN"],
                "line_no": r["POSNR"],
                "customer_id": r["KUNNR"],
                "customer_name": r["NAME1"].encode("utf-8").decode("latin-1"),
                "material": r["MATNR"].lower() if r["WERKS"] == "1100" else r["MATNR"],
                "plant": r["WERKS"],
                "quantity": quantity,
                "currency": r["WAERS"],
                "net_value": net_value,
                "order_date": datetime.strptime(r["AUDAT"], "%Y%m%d").date().isoformat(),
                "rejection_reason": r["ABGRU"],
            }
        )
    headers = sorted({r["VBELN"] for r in loaded})[: max(3, rows // 500)]
    for vbeln in headers:
        first = next(t for t in target if t["order_id"] == vbeln)
        target.append(
            {**first, "line_no": "000000", "material": "", "quantity": "", "net_value": ""}
        )
    rng.shuffle(target)

    def vid(k: str, col: str) -> str:
        return f"value:{k}:{col}"

    plain = [r for r in loaded if key(r) not in swapped]
    defects = [
        PlantedDefect(
            name="quantity_format",
            description="Quantities written with three decimals in the target (5 -> 5.000)",
            categories=["format_difference"],
            real_issue=False,
            kind="value_mismatch",
            source_column="MENGE",
            mismatch_ids=[vid(key(r), "MENGE") for r in plain],
        ),
        PlantedDefect(
            name="date_format",
            description="AUDAT as YYYYMMDD, order_date as ISO",
            categories=["format_difference"],
            real_issue=False,
            kind="value_mismatch",
            source_column="AUDAT",
            mismatch_ids=[vid(key(r), "AUDAT") for r in loaded],
        ),
        PlantedDefect(
            name="yen_divided_by_100",
            description="JPY amounts divided by 100 (yen has no minor unit)",
            categories=["unit_or_scale"],
            real_issue=True,
            kind="value_mismatch",
            source_column="NETWR",
            mismatch_ids=[vid(key(r), "NETWR") for r in plain if r["WAERS"] == "JPY"],
        ),
        PlantedDefect(
            name="mojibake",
            description="UTF-8 names read as Latin-1 (Müller -> MÃ¼ller)",
            categories=["other", "value_change", "format_difference"],
            real_issue=True,
            kind="value_mismatch",
            source_column="NAME1",
            mismatch_ids=[vid(key(r), "NAME1") for r in loaded if r["NAME1"].isascii() is False],
        ),
        PlantedDefect(
            name="material_lowercase",
            description="Material numbers lowercased for plant 1100",
            categories=["whitespace_or_case", "format_difference"],
            real_issue=None,
            kind="value_mismatch",
            source_column="MATNR",
            mismatch_ids=[vid(key(r), "MATNR") for r in loaded if r["WERKS"] == "1100"],
        ),
        PlantedDefect(
            name="quantity_value_swap",
            description="Quantity and net value swapped in a few rows",
            categories=["mapping_error", "value_change"],
            real_issue=True,
            kind="value_mismatch",
            source_column=None,
            mismatch_ids=sorted(vid(k, col) for k in swapped for col in ("MENGE", "NETWR")),
        ),
        PlantedDefect(
            name="rejected_not_loaded",
            description="Lines with rejection reason 02 were not loaded",
            categories=["missing_rows"],
            real_issue=True,
            kind="missing_in_target",
            source_column=None,
            mismatch_ids=[f"missing:{k}" for k in sorted(rejected)],
        ),
        PlantedDefect(
            name="header_rows",
            description="Order header rows (line 000000) exist only in the target",
            categories=["extra_rows"],
            real_issue=True,
            kind="extra_in_target",
            source_column=None,
            mismatch_ids=[f"extra:{v}|000000" for v in headers],
        ),
    ]
    mapping = Mapping(
        keys=[
            ColumnPair(source="VBELN", target="order_id"),
            ColumnPair(source="POSNR", target="line_no"),
        ],
        compare=[
            ColumnPair(source=s, target=t)
            for s, t in ORDER_COLUMNS.items()
            if s not in ("VBELN", "POSNR")
        ],
    )
    truth = Truth(
        seed=seed, rows=rows, mapping=mapping, defects=[d for d in defects if d.mismatch_ids]
    )
    return source, target, truth


OPEN_ITEM_COLUMNS = {
    "BELNR": "document_no",
    "BUZEI": "line_no",
    "BUKRS": "company_code",
    "KUNNR": "customer_id",
    "BLART": "document_type",
    "WAERS": "currency",
    "WRBTR": "amount",
    "BUDAT": "posting_date",
    "AUGST": "clearing_status",
}
COMPANY_CODES = {"1000": "DE01", "1100": "FR01", "1200": "US01"}
OPEN_ITEM_LOADS = 3
OPEN_ITEM_ROWS = 300

# The setup and the accepted differences for this family, as a customer would confirm them.
OPEN_ITEMS_PROFILE = """\
version: 1
name: Acme S/4 cutover
keys:
  - {source: BELNR, target: document_no}
  - {source: BUZEI, target: line_no}
compare:
  - {source: BUKRS, target: company_code}
  - {source: KUNNR, target: customer_id}
  - {source: BLART, target: document_type}
  - {source: WAERS, target: currency}
  - {source: WRBTR, target: amount}
  - {source: BUDAT, target: posting_date}
  - {source: AUGST, target: clearing_status}
amounts:
  - {source: WRBTR, target: amount, currency: {source: WAERS, target: currency}}
totals_by: {source: BUKRS, target: company_code}
agreed:
  - id: dates
    type: same_date
    column: BUDAT
    source_format: "%d.%m.%Y"
    target_format: "%Y-%m-%d"
    reason: "ISO dates in S/4"
  - id: company_codes
    type: value_map
    column: BUKRS
    map: {"1000": "DE01", "1100": "FR01", "1200": "US01"}
    reason: "New company codes"
  - id: rounding
    type: numeric_tolerance
    column: WRBTR
    max_difference: "0.01"
    reason: "Two decimals"
  - id: cleared_items
    type: excluded_rows
    side: source
    column: AUGST
    values: ["C"]
    reason: "Only open items migrate"
"""


def generate_open_items(
    rows: int = OPEN_ITEM_ROWS, seed: int = 7, load: int = 1
) -> tuple[list[dict[str, str]], list[dict[str, str]], Truth]:
    """Open customer items in three mock loads of one migration. Most documents are in every
    extract. What goes wrong changes from load to load: some problems are fixed, one stays, one
    comes back, one is new, and one leaves the extract so nobody can tell."""
    if not 1 <= load <= OPEN_ITEM_LOADS:
        raise ValueError(f"Load must be 1 to {OPEN_ITEM_LOADS}.")
    if rows < 50:
        raise ValueError("open_items needs at least 50 rows.")
    rng = random.Random(seed)
    few = max(3, rows // 60)
    # What a document is for is fixed by its position, so no document has two problems.
    roles = (
        ["cleared"] * (rows // 10)
        + ["yen"] * (rows // 12)
        + ["credit_memo"] * (rows // 15)
        + ["company_1200"] * (rows // 12)
        + ["twice"] * few
        + ["usd_as_eur"] * few
    )
    roles += ["plain"] * (rows - len(roles))
    rng.shuffle(roles)

    def document(number: int, role: str) -> dict[str, str]:
        cents = rng.randint(1_000, 900_000)
        currency = {"yen": "JPY", "usd_as_eur": "USD"}.get(role) or rng.choice(["EUR", "USD"])
        amount = str(cents) if currency == "JPY" else f"{Decimal(cents) / 100:.2f}"
        posted = date(2026, 1, 1) + timedelta(days=rng.randint(0, 270))
        return {
            "BELNR": f"{1800000000 + number:010d}",
            "BUZEI": "001",
            "BUKRS": "1200" if role == "company_1200" else rng.choice(["1000", "1100"]),
            "KUNNR": f"{200000 + rng.randint(0, 59):010d}",
            "BLART": "DG" if role == "credit_memo" else "DR",
            "WAERS": currency,
            "WRBTR": f"-{amount}" if role == "credit_memo" else amount,
            "BUDAT": posted.strftime("%d.%m.%Y"),
            "AUGST": "C" if role == "cleared" else "O",
        }

    items = [(role, document(i, role)) for i, role in enumerate(roles, start=1)]
    # Company code 1200 leaves the extract after load 1; new documents keep the file size.
    replacements = [document(rows + i, "plain") for i in range(1, rows // 12 + 1)]
    if load > 1:
        items = [x for x in items if x[0] != "company_1200"]
        items += [("plain", r) for r in replacements]
    source = [r for _, r in items]

    def key(r: dict[str, str]) -> str:
        return f"{r['BELNR']}|{r['BUZEI']}"

    yen_wrong, sign_wrong, currency_wrong = load == 1, load in (1, 3), load == 3
    ids: dict[str, list[str]] = {}

    def plant(defect: str, mismatch_id: str) -> None:
        ids.setdefault(defect, []).append(mismatch_id)

    target: list[dict[str, str]] = []
    for role, r in items:
        k = key(r)
        if role == "cleared":
            plant("cleared_items", f"missing:{k}")
            continue
        if role == "company_1200":
            plant("company_1200_not_loaded", f"missing:{k}")
            continue
        row = {t: r[s] for s, t in OPEN_ITEM_COLUMNS.items()}
        row["company_code"] = COMPANY_CODES[r["BUKRS"]]
        row["posting_date"] = datetime.strptime(r["BUDAT"], "%d.%m.%Y").date().isoformat()
        if role == "yen" and yen_wrong:
            row["amount"] = f"{Decimal(r['WRBTR']) / 100:.2f}"
            plant("yen_divided_by_100", f"value:{k}:WRBTR")
        if role == "credit_memo" and sign_wrong:
            row["amount"] = r["WRBTR"].lstrip("-")
            plant("credit_memo_sign", f"value:{k}:WRBTR")
        if role == "usd_as_eur" and currency_wrong:
            row["currency"] = "EUR"
            plant("usd_loaded_as_eur", f"value:{k}:WAERS")
        target.append(row)
        if role == "twice":
            target.append(dict(row))
            plant("loaded_twice", f"dup_tgt:{k}")
        else:  # values are not compared under a duplicated key
            plant("date_format", f"value:{k}:BUDAT")
            plant("company_code_recode", f"value:{k}:BUKRS")
    if load == 1:
        for j in range(1, few + 1):
            test = {
                "document_no": f"TEST{j:06d}",
                "line_no": "001",
                "company_code": "DE01",
                "customer_id": "0000999999",
                "document_type": "DR",
                "currency": "EUR",
                "amount": f"{j * 100}.00",
                "posting_date": "2026-10-01",
                "clearing_status": "O",
            }
            target.append(test)
            plant("test_documents", f"extra:{test['document_no']}|001")
    rng.shuffle(target)

    about: dict[str, tuple[str, list[Category], bool, MismatchKind, str | None]] = {
        "date_format": (
            "BUDAT exported as DD.MM.YYYY, posting_date stored as ISO",
            ["format_difference"],
            False,
            "value_mismatch",
            "BUDAT",
        ),
        "company_code_recode": (
            "Company codes changed to the new codes (1000 -> DE01)",
            ["format_difference", "value_change"],
            False,
            "value_mismatch",
            "BUKRS",
        ),
        "cleared_items": (
            "Cleared items (AUGST = C) were not loaded, as agreed",
            ["missing_rows"],
            False,
            "missing_in_target",
            None,
        ),
        "yen_divided_by_100": (
            "JPY amounts divided by 100 (yen has no minor unit)",
            ["unit_or_scale"],
            True,
            "value_mismatch",
            "WRBTR",
        ),
        "loaded_twice": (
            "Some documents were loaded twice",
            ["duplicate_keys"],
            True,
            "duplicate_key_target",
            None,
        ),
        "credit_memo_sign": (
            "Credit memos (document type DG) lost their minus sign",
            ["value_change"],
            True,
            "value_mismatch",
            "WRBTR",
        ),
        "company_1200_not_loaded": (
            "Documents of company code 1200 were not loaded",
            ["missing_rows"],
            True,
            "missing_in_target",
            None,
        ),
        "test_documents": (
            "Test documents exist only in the target",
            ["extra_rows"],
            True,
            "extra_in_target",
            None,
        ),
        "usd_loaded_as_eur": (
            "Some USD items were loaded with currency EUR",
            ["value_change"],
            True,
            "value_mismatch",
            "WAERS",
        ),
    }
    defects = [
        PlantedDefect(
            name=name,
            description=text,
            categories=categories,
            real_issue=real,
            kind=kind,
            source_column=column,
            mismatch_ids=sorted(ids[name]),
        )
        for name, (text, categories, real, kind, column) in about.items()
        if name in ids
    ]
    pairs = [ColumnPair(source=s, target=t) for s, t in OPEN_ITEM_COLUMNS.items()]
    mapping = Mapping(
        keys=pairs[:2],
        compare=pairs[2:],
        amounts=[
            AmountPair(
                source="WRBTR",
                target="amount",
                currency=ColumnPair(source="WAERS", target="currency"),
            )
        ],
        totals_by=ColumnPair(source="BUKRS", target="company_code"),
    )
    return source, target, Truth(seed=seed, rows=rows, mapping=mapping, defects=defects)


def write_open_items(out_dir: Path, rows: int = OPEN_ITEM_ROWS, seed: int = 7) -> list[Path]:
    """load1/ to load3/, each with source, target and truth files, and the profile."""
    loads = []
    for load in range(1, OPEN_ITEM_LOADS + 1):
        folder = out_dir / f"load{load}"
        _write_files(folder, *generate_open_items(rows, seed, load))
        loads.append(folder)
    profile = out_dir / "profile.yaml"
    profile.write_text(OPEN_ITEMS_PROFILE, "utf-8", newline="\n")
    return [*loads, profile]


FAMILIES = {"customers": generate, "orders": generate_orders}


def write_dataset(
    out_dir: Path, rows: int = 2000, seed: int = 7, family: str = "customers"
) -> tuple[Path, Path, Path]:
    if family not in FAMILIES:
        raise ValueError(f"Unknown family {family!r}. Choose from {sorted(FAMILIES)}.")
    return _write_files(out_dir, *FAMILIES[family](rows, seed))


def _write_files(
    out_dir: Path, source: list[dict[str, str]], target: list[dict[str, str]], truth: Truth
) -> tuple[Path, Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = (out_dir / "source.csv", out_dir / "target.csv", out_dir / "truth.json")
    for path, data in ((paths[0], source), (paths[1], target)):
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(data[0]))
            writer.writeheader()
            writer.writerows(data)
    paths[2].write_text(truth_json(truth), "utf-8")
    return paths
