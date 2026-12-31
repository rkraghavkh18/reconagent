"""The money bridge: exact, complete, and never silent about what it could not read."""

from __future__ import annotations

import hashlib
import json
import random
import re
import subprocess
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest

from reconagent import engine
from reconagent.jobs import Job
from reconagent.models import AmountPair, Bridge, ColumnPair, FindingInput, JobMeta
from reconagent.money import BridgeError, bridge_table, money_text, unparsed_text
from reconagent.synth import Truth, write_dataset

from .conftest import oracle_finding

CASES = Path(__file__).resolve().parent.parent / "evals" / "cases"


def _pair(text: str) -> ColumnPair:
    source, target = text.split("=")
    return ColumnPair(source=source, target=target)


def _amount(text: str, currency: str | None = None) -> AmountPair:
    p = _pair(text)
    return AmountPair(
        source=p.source, target=p.target, currency=_pair(currency) if currency else None
    )


def _case_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, amount: AmountPair
) -> tuple[str, Path, Truth]:
    folder = CASES / case
    monkeypatch.setenv("RECONAGENT_DATA_DIRS", str(folder))
    truth = Truth.model_validate_json((folder / "truth.json").read_text("utf-8"))
    root = tmp_path / "ws"
    data = folder / "data"
    job = engine.start(str(data / "source.csv"), str(data / "target.csv"), case, root=root)
    engine.set_mapping(
        job.job_id, truth.mapping.keys, truth.mapping.compare, root=root, amounts=[amount]
    )
    engine.diff(job.job_id, root=root)
    return job.job_id, root, truth


def _job(
    tmp_path: Path,
    src: str,
    tgt: str,
    compare: list[str],
    amounts: list[AmountPair],
    totals_by: str | None = None,
    keys: str = "id=id",
) -> str:
    (tmp_path / "s.csv").write_text(src, "utf-8")
    (tmp_path / "t.csv").write_text(tgt, "utf-8")
    root = tmp_path / "ws"
    job = engine.start(str(tmp_path / "s.csv"), str(tmp_path / "t.csv"), "money", root=root)
    engine.set_mapping(
        job.job_id,
        [_pair(k) for k in keys.split(",")],
        [_pair(c) for c in compare],
        root=root,
        amounts=amounts,
        totals_by=_pair(totals_by) if totals_by else None,
    )
    engine.diff(job.job_id, root=root)
    return job.job_id


def _bridge(job_id: str, root: Path) -> Bridge:
    b = engine.money_bridge(job_id, root=root)
    assert b is not None
    return b


ORDERS = {
    "EUR": (
        ("2658224.45", "2537688.23", "-120536.22"),
        {"rejected_not_loaded": "-105677.05", "quantity_value_swap": "-14859.17"},
    ),
    "JPY": (
        ("43230277", "402642.95", "-42827634.05"),
        {"yen_divided_by_100": "-39861652.05", "rejected_not_loaded": "-2965982"},
    ),
    "USD": (
        ("1344989.94", "1297245.84", "-47744.10"),
        {"rejected_not_loaded": "-47744.10"},
    ),
}
CUSTOMERS = {
    None: (
        ("24559871.072", "24446438.54", "-113432.532"),
        {
            "blocked_not_loaded": "-196422.32",
            "duplicate_load": "82989.68",
            "rounding": "0.108",
        },
    )
}


@pytest.mark.parametrize(
    ("case", "family", "amount", "expected"),
    [
        ("orders-1000", "orders", _amount("NETWR=net_value", "WAERS=currency"), ORDERS),
        ("customers-1000", "customers", _amount("CREDIT_LIMIT=credit_limit"), CUSTOMERS),
    ],
)
def test_bridge_matches_independent_figures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    family: str,
    amount: AmountPair,
    expected: dict[str | None, tuple[tuple[str, str, str], dict[str, str]]],
) -> None:
    job_id, root, truth = _case_job(tmp_path, monkeypatch, case, amount)
    names: dict[str, str] = {}
    for d in truth.defects:
        result = engine.submit(
            job_id, oracle_finding(d.name, len(d.mismatch_ids), family), root=root
        )
        assert result.verified and result.finding_id
        names[result.finding_id] = d.name
        # The submit response carries this finding's own effects.
        assert {(e.currency, e.net) for e in result.amounts} == {
            (c, Decimal(v[1][d.name])) for c, v in expected.items() if d.name in v[1]
        }
    b = _bridge(job_id, root)
    assert {x.currency: (x.source, x.target, x.difference) for x in b.lines} == {
        c: tuple(Decimal(n) for n in totals) for c, (totals, _) in expected.items()
    }
    found: dict[str | None, dict[str, Decimal]] = defaultdict(dict)
    for f in b.findings:
        for effect in f.effects:
            found[effect.currency][names[f.finding_id]] = effect.net
    assert found == {c: {k: Decimal(v) for k, v in e.items()} for c, (_, e) in expected.items()}
    for x in b.lines:
        assert x.unexplained.net == x.unexplained.gross == 0
        assert x.real.net + x.cosmetic.net == x.difference
    if family == "customers":
        rounding = next(f for f in b.findings if names[f.finding_id] == "rounding")
        assert rounding.effects[0].gross == Decimal("0.412")  # net 0.108 hides most of it


# --- a separate calculation in Python Decimal ----------------------------------------------

NUMBER = re.compile(r"-?[0-9]{1,18}([.][0-9]{1,6})?|[0-9]{1,18}([.][0-9]{1,6})?-")


def _read(value: str) -> Decimal | None:
    text = value.strip(" ")
    if not NUMBER.fullmatch(text):
        return None
    return -Decimal(text[:-1]) if text.endswith("-") else Decimal(text)


Rows = list[tuple[str, str, str]]  # key, currency, amount


def _reference(src: Rows, tgt: Rows) -> dict[tuple[str, str], Decimal]:
    """(mismatch id, currency) -> effect, written from the table in the spec, no SQL."""
    out: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    sides: list[dict[str, Rows]] = [defaultdict(list), defaultdict(list)]
    for side, (rows, sign, prefix) in enumerate(((src, -1, "null_src"), (tgt, 1, "null_tgt"))):
        for i, (key, cur, amt) in enumerate(rows):
            if key:
                sides[side][key].append((key, cur, amt))
            else:
                out[f"{prefix}:{i}", cur.strip().upper()] += sign * (_read(amt) or Decimal(0))
    s_by, t_by = sides
    for key in {*s_by, *t_by}:
        s, t = s_by.get(key, []), t_by.get(key, [])
        if len(s) == len(t) == 1:
            s_cur, t_cur = s[0][1].strip().upper(), t[0][1].strip().upper()
            s_amt, t_amt = _read(s[0][2]) or Decimal(0), _read(t[0][2]) or Decimal(0)
            if s_cur != t_cur:
                out[f"value:{key}:cur", s_cur] -= s_amt
                out[f"value:{key}:cur", t_cur] += s_amt
            out[f"value:{key}:amt", t_cur] += t_amt - s_amt
            continue
        if not t:
            mid = f"missing:{key}"
        elif not s:
            mid = f"extra:{key}"
        else:
            mid = f"dup_tgt:{key}" if len(t) > 1 else f"dup_src:{key}"
        for _, cur, amt in s:
            out[mid, cur.strip().upper()] -= _read(amt) or Decimal(0)
        for _, cur, amt in t:
            out[mid, cur.strip().upper()] += _read(amt) or Decimal(0)
    return {k: v for k, v in out.items() if v}


def _random_rows(rng: random.Random) -> tuple[Rows, Rows]:
    def amount() -> str:
        n = f"{rng.randint(0, 99999)}.{rng.randint(0, 999999):06d}"[: rng.choice([3, 5, 8, 12])]
        n = n.rstrip(".")
        return rng.choice(
            [n, n, n, f"-{n}", f"{n}-", f"  {n} ", "", " ", "n/a", "1,234.50", f"-{n}-", "1e5"]
        )

    def currency() -> str:
        return rng.choice(["EUR", "eur", " EUR ", "USD", "Usd", "JPY", "", " "])

    src: Rows = []
    tgt: Rows = []
    for i in range(60):
        key, cur, amt = f"K{i}", currency(), amount()
        shape = rng.random()
        if shape < 0.08:
            src += [("", cur, amt)]
        elif shape < 0.16:
            tgt += [("", cur, amt)]
        elif shape < 0.24:
            src += [(key, cur, amt)] * rng.choice([1, 2])
        elif shape < 0.32:
            tgt += [(key, cur, amt)] * rng.choice([1, 2])
        elif shape < 0.44:
            src += [(key, currency(), amount()) for _ in range(rng.choice([1, 2]))]
            tgt += [(key, currency(), amount()) for _ in range(rng.choice([1, 2]))]
        else:
            src += [(key, cur, amt)]
            tgt += [
                (
                    key,
                    cur if rng.random() < 0.7 else currency(),
                    amt if rng.random() < 0.6 else amount(),
                )
            ]
    rng.shuffle(src)
    rng.shuffle(tgt)
    return src, tgt


def _write(path: Path, rows: Rows) -> None:
    """Quoted values, and nothing at all for an empty one, which DuckDB loads as NULL."""
    lines = [",".join(f'"{v}"' if v else "" for v in row) for row in rows]
    path.write_text("\n".join(["id,cur,amt", *lines]) + "\n", "utf-8")


@pytest.mark.parametrize("seed", range(12))
def test_bridge_matches_python_decimal_on_random_files(tmp_path: Path, seed: int) -> None:
    src, tgt = _random_rows(random.Random(seed))
    _write(tmp_path / "s.csv", src)
    _write(tmp_path / "t.csv", tgt)
    root = tmp_path / "ws"
    job = engine.start(str(tmp_path / "s.csv"), str(tmp_path / "t.csv"), "random", root=root)
    engine.set_mapping(
        job.job_id,
        [_pair("id=id")],
        [_pair("cur=cur"), _pair("amt=amt")],
        root=root,
        amounts=[_amount("amt=amt", "cur=cur")],
    )
    engine.diff(job.job_id, root=root)
    con = duckdb.connect(str(Job(job.job_id, root).db_path), read_only=True)
    try:
        stored = {
            (m, c): e
            for m, c, e in con.execute(
                "SELECT mismatch_id, currency, effect FROM amount_effects"
            ).fetchall()
        }
    finally:
        con.close()
    assert stored == _reference(src, tgt)

    b = _bridge(job.job_id, root)
    totals: dict[str, list[Decimal]] = defaultdict(lambda: [Decimal(0), Decimal(0)])
    for side, rows in enumerate((src, tgt)):
        for _, cur, amt in rows:
            totals[cur.strip().upper()][side] += _read(amt) or Decimal(0)
    assert {x.currency: [x.source, x.target] for x in b.lines} == dict(totals)
    for x in b.lines:
        assert x.unexplained.net == x.difference == x.target - x.source
    u = b.unparsed[0]
    for rows, blank, unreadable in (
        (src, u.source_blank, u.source_unreadable),
        (tgt, u.target_blank, u.target_unreadable),
    ):
        assert blank == sum(not a.strip() for _, _, a in rows)
        assert unreadable == sum(bool(a.strip()) and _read(a) is None for _, _, a in rows)


# --- rules ------------------------------------------------------------------------------


def test_a_currency_error_does_not_hide_an_amount_error(tmp_path: Path) -> None:
    job_id = _job(
        tmp_path,
        "id,cur,amt\n1,USD,100.00-\n",
        "id,cur,amt\n1,EUR,-90\n",
        ["cur=cur", "amt=amt"],
        [_amount("amt=amt", "cur=cur")],
    )
    root = tmp_path / "ws"
    for column in ("cur", "amt"):
        engine.submit(
            job_id,
            FindingInput(
                title=f"Only {column}",
                category="value_change",
                real_issue=True,
                evidence_sql=f"SELECT mismatch_id FROM mismatches WHERE source_column = '{column}'",
                claimed_count=1,
                explanation="x",
                business_impact="x",
                suggested_fix="x",
            ),
            root=root,
        )
    effects = {
        f.finding_id: {e.currency: e.net for e in f.effects} for f in _bridge(job_id, root).findings
    }
    assert effects == {
        "F1": {"USD": Decimal(100), "EUR": Decimal(-100)},
        "F2": {"EUR": Decimal(10)},
    }


def test_large_amounts_are_exact_and_longer_ones_are_unreadable(tmp_path: Path) -> None:
    big = "999999999999999999.999999"
    job_id = _job(
        tmp_path,
        f"id,amt\n1,{big}\n2,{big}\n3,1234567890123456789\n",
        "id,amt\n1,0.000001\n2,1.1234567\n3,1\n",
        ["amt=amt"],
        [_amount("amt=amt")],
    )
    b = _bridge(job_id, tmp_path / "ws")
    assert b.lines[0].source == Decimal("1999999999999999999.999998")
    assert b.lines[0].difference == Decimal("-1999999999999999998.999997")
    assert (b.unparsed[0].source_unreadable, b.unparsed[0].target_unreadable) == (1, 1)
    assert money_text(b.lines[0].source) == "1,999,999,999,999,999,999.999998"


@pytest.mark.parametrize(
    ("compare", "amount", "totals_by", "message"),
    [
        (["cur=cur"], _amount("amt=amt"), None, "Add amt=amt to compare"),
        (["amt=amt"], _amount("amt=amt", "cur=cur"), None, "Add cur=cur to compare"),
        (["amt=amt"], _amount("amt=amt"), "cur=cur", "Add cur=cur to compare"),
    ],
)
def test_amount_columns_must_be_compared(
    tmp_path: Path, compare: list[str], amount: AmountPair, totals_by: str | None, message: str
) -> None:
    text = "id,cur,amt\n1,EUR,1\n"
    with pytest.raises(ValueError, match=message):
        _job(tmp_path, text, text, compare, [amount], totals_by)


def test_control_totals_and_report(tmp_path: Path) -> None:
    job_id = _job(
        tmp_path,
        "id,co,cur,amt\n1,A|<b>,EUR,10\n2,B,EUR,oops\n3,B,USD,\n",
        "id,co,cur,amt\n1,A|<b>,EUR,7.5\n2,B,EUR,4\n3,B,USD,\n",
        ["co=co", "cur=cur", "amt=amt"],
        [_amount("amt=amt", "cur=cur")],
        "co=co",
    )
    root = tmp_path / "ws"
    b = _bridge(job_id, root)
    assert [(c.currency, c.group, c.difference) for c in b.control_totals] == [
        ("EUR", "A|<b>", Decimal("-2.5")),
        ("EUR", "B", Decimal(4)),
        ("USD", "B", Decimal(0)),
    ]
    paths = engine.report(job_id, root=root)
    html, text = Path(paths.html).read_text("utf-8"), Path(paths.markdown).read_text("utf-8")
    assert "Money bridge" in html and "Control totals" in html and "Money bridge" in text
    assert "<b>," not in html and "A|&lt;b&gt;" in html
    assert "source 1 blank, 1 unreadable; target 1 blank, 0 unreadable" in html
    assert r"A\|\<b\>" in text


def test_a_bridge_that_does_not_add_up_is_an_error(tmp_path: Path) -> None:
    job_id = _job(tmp_path, "id,amt\n1,1\n", "id,amt\n1,2\n", ["amt=amt"], [_amount("amt=amt")])
    root = tmp_path / "ws"
    con = duckdb.connect(str(Job(job_id, root).db_path))
    con.execute("UPDATE amount_effects SET effect = 5")
    con.close()
    with pytest.raises(BridgeError, match="does not add up"):
        engine.findings(job_id, root=root)
    with pytest.raises(BridgeError, match="does not add up"):
        engine.report(job_id, root=root)


def test_agent_sql_cannot_read_the_effects_table(tmp_path: Path) -> None:
    text = "id,amt\n1,1\n"
    job_id = _job(tmp_path, text, text, ["amt=amt"], [_amount("amt=amt")])
    with pytest.raises(ValueError, match="Unknown table"):
        engine.sql(job_id, "SELECT * FROM amount_effects", root=tmp_path / "ws")


def test_the_bridge_names_its_currency_columns(tmp_path: Path) -> None:
    text = "id,co,cur,amt\n1,EUR,JPY,5\n"
    job_id = _job(
        tmp_path, text, text, ["co=co", "cur=cur", "amt=amt"], [_amount("amt=amt", "co=co")]
    )
    html = Path(engine.report(job_id, root=tmp_path / "ws").html).read_text("utf-8")
    assert (
        "&quot;amt&quot;: currency from &quot;co&quot; -&gt; &quot;co&quot;; source 0 blank" in html
    )


def test_groups_that_differ_by_a_hidden_character_look_different(tmp_path: Path) -> None:
    text = 'id,cur,amt\n1,EUR,1\n2,"EUR\t",2\n3,EUR\u200b,3\n'
    job_id = _job(tmp_path, text, text, ["cur=cur", "amt=amt"], [_amount("amt=amt", "cur=cur")])
    labels = {row[1] for row in bridge_table(_bridge(job_id, tmp_path / "ws"))[1]}
    assert labels == {"EUR", "EUR\\u0009", "EUR\\u200b"}


def test_floating_point_files_are_flagged(tmp_path: Path) -> None:
    for name, value in (("s", "1234567890123.78"), ("t", '"1234567890123.79"')):
        (tmp_path / f"{name}.json").write_text(f'[{{"id": "1", "amt": {value}}}]', "utf-8")
    root = tmp_path / "ws"
    job = engine.start(str(tmp_path / "s.json"), str(tmp_path / "t.json"), "json", root=root)
    pairs = [_pair("amt=amt")]
    engine.set_mapping(job.job_id, [_pair("id=id")], pairs, root=root, amounts=[_amount("amt=amt")])
    engine.diff(job.job_id, root=root)
    text = unparsed_text(_bridge(job.job_id, root).unparsed[0])
    assert "The source file stores this amount as floating point" in text


def test_one_source_currency_for_two_targets_gets_a_useful_message(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="already compared with 'c1'"):
        _job(
            tmp_path,
            "id,cur,a1,a2\n1,EUR,1,2\n",
            "id,c1,c2,a1,a2\n1,EUR,EUR,1,2\n",
            ["cur=c1", "a1=a1", "a2=a2"],
            [_amount("a1=a1", "cur=c1"), _amount("a2=a2", "cur=c2")],
        )


def test_amount_option_accepts_colons_in_column_names(tmp_path: Path) -> None:
    text = "id,Betrag: netto,cur\n1,5,EUR\n2,6,EUR\n"
    (tmp_path / "s.csv").write_text(text, "utf-8")
    amount = "Betrag: netto=Betrag: netto:cur=cur"
    out = _cli(tmp_path, "run", "s.csv", "s.csv", "--key", "id=id", "--amount", amount)
    assert '"Betrag: netto": currency from "cur" -> "cur"' in out


# --- nothing changes without amounts ---------------------------------------------------------


def test_job_files_from_v0_3_0_still_load(ready_job: tuple[str, Path, Truth]) -> None:
    """A job.json with exactly the fields v0.3.0 wrote."""
    job_id, root, truth = ready_job
    n = next(len(d.mismatch_ids) for d in truth.defects if d.name == "test_rows")
    engine.submit(job_id, oracle_finding("test_rows", n), root=root)
    job = Job(job_id, root)
    data = json.loads(job.meta_path.read_text("utf-8"))
    old_finding = {
        "title", "category", "real_issue", "evidence_sql", "claimed_count", "explanation",
        "business_impact", "suggested_fix", "finding_id", "verified_count",
        "evidence_fingerprint", "kinds", "verifier_notes", "review", "decision",
        "decision_note", "decision_source", "decision_history",
    }  # fmt: skip
    old_diff = {
        "source_rows", "target_rows", "source_null_keys", "target_null_keys", "matched_keys",
        "total_mismatches", "by_kind", "columns", "group_hints", "cross_column_hints",
        "rows_under_duplicate_keys_source", "rows_under_duplicate_keys_target",
        "key_normalization_matches", "tables",
    }  # fmt: skip
    old_meta = {
        "job_id", "name", "created_at", "source", "target", "suggestion", "mapping", "diff",
        "findings",
    }  # fmt: skip
    data = {k: v for k, v in data.items() if k in old_meta}
    data["mapping"] = {k: data["mapping"][k] for k in ("keys", "compare")}
    data["diff"] = {k: v for k, v in data["diff"].items() if k in old_diff}
    data["findings"] = [{k: v for k, v in f.items() if k in old_finding} for f in data["findings"]]
    job.meta_path.write_text(json.dumps(data), "utf-8")
    con = duckdb.connect(str(job.db_path))
    con.execute("DROP TABLE amount_effects")  # v0.3.0 had no such table
    con.close()

    meta = JobMeta.model_validate(data)
    assert meta.mapping is not None and meta.mapping.amounts == []
    view = engine.findings(job_id, root=root)
    assert view.bridge is None and view.coverage.explained == n
    paths = engine.report(job_id, root=root)
    total = sum(len(d.mismatch_ids) for d in truth.defects)
    assert paths.headline.startswith(
        f"{total:,} mismatches. {n:,} come from real data problems, 0 are cosmetic and "
        f"{total - n:,} are not explained yet."
    )
    assert "Money bridge" not in Path(paths.html).read_text("utf-8")


# SHA-256 of what the v0.3.0 generators wrote (source.csv, target.csv, truth.json).
V030_FILES = {
    ("customers", 1000, 7): (
        "35c89ec4152f9337f23fd86cd5698dc1f21d3760fb843d4387820ec20a0f4148",
        "47b3d90da1dc5717db8ad07769d2ec40e2e7920da720746458ea55308c09dd3e",
        "6659c82a7b96459f89ff54cc641f31f865a87ab49da97aad512cd01a827f678c",
    ),
    ("orders", 1000, 5): (
        "8bad3ba04c73ffa0a48d7b49d651ad447a12ad5524afdab08f4e17910dd7d165",
        "3cfd35b14d7ba5162b9f9db8440736f6a38aed2356bd89d30768044ceccf94b9",
        "0c3a79aafb19823db1474206b6166d15995e10dbfdf1b62cdf3569fbbae2b799",
    ),
}


@pytest.mark.parametrize(("family", "rows", "seed"), list(V030_FILES))
def test_existing_generators_write_the_same_bytes(
    tmp_path: Path, family: str, rows: int, seed: int
) -> None:
    paths = write_dataset(tmp_path / "out", rows, seed, family)
    # Path.write_text uses the platform's line ending for truth.json; the CSVs are always CRLF.
    paths[2].write_bytes(paths[2].read_bytes().replace(b"\r\n", b"\n"))
    found = tuple(hashlib.sha256(p.read_bytes()).hexdigest() for p in paths)
    assert found == V030_FILES[family, rows, seed]


def _cli(tmp_path: Path, *args: str) -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "reconagent.cli", *args],
        capture_output=True, text=True, cwd=tmp_path, check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_run_prints_the_same_lines_and_then_the_bridge(tmp_path: Path) -> None:
    _cli(tmp_path, "demo")
    files = ("examples/customers/source.csv", "examples/customers/target.csv")
    plain = _cli(tmp_path, "run", *files).splitlines()
    assert "Key: KUNNR=customer_id" in plain and "Mismatches: 1,777" in plain
    assert not any("bridge" in line for line in plain)
    money = _cli(tmp_path, "run", *files, "--amount", "CREDIT_LIMIT=credit_limit").splitlines()
    assert money[1 : len(plain)] == plain[1:]  # the first line holds a random job id
    assert money[len(plain)].startswith("Money bridge")
    assert any("currency not given" in line for line in money)
