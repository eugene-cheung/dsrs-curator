"""Test answer shapes: rank lists, totals vs averages, position grouping, contract flattening.

Uses a small fixture dataset and hand-written plans; no model is contacted.
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import pytest

os.environ["LLM_MODE"] = "mock"

from agents.answer import finalize
from agents.execute import execute
from agents.validate import match_question, validate_plan
from curator.write import write_parquet

CITADEL = ("0001423053", "Citadel Advisors LLC", "0001423053-26-000012")
AQR = ("0001167557", "AQR Capital Management LLC", "0001167557-26-000226")
ROSTER = [(CITADEL[1], CITADEL[0]), (AQR[1], AQR[0])]


def _filing(mgr, total):
    cik, name, acc = mgr
    return {
        "accession_number": acc, "cik": cik, "fund_name": name, "filing_manager": name.upper(),
        "form_type": "13F-HR", "report_period": date(2026, 6, 30), "report_quarter": "2026Q2",
        "filing_date": date(2026, 8, 14), "is_amendment": False, "amendment_no": None,
        "amendment_type": None, "report_type": "13F HOLDINGS REPORT",
        "form_13f_file_number": "028-1", "crd_number": "001", "sec_file_number": "801-1",
        "other_included_managers_count": 0, "table_entry_total": 3, "table_value_total": total,
    }


def _holding(mgr, issuer, cusip, value, shares=10):
    cik, _, acc = mgr
    return {
        "accession_number": acc, "cik": cik, "report_quarter": "2026Q2",
        "name_of_issuer": issuer, "title_of_class": "COM", "cusip": cusip, "figi": None,
        "value": value, "ssh_prnamt": shares, "ssh_prnamt_type": "SH", "put_call": None,
        "investment_discretion": "SOLE", "other_manager": None,
        "voting_sole": shares, "voting_shared": 0, "voting_none": 0,
    }


@pytest.fixture
def data(tmp_path: Path) -> Path:
    filings = [_filing(CITADEL, 300), _filing(AQR, 100)]
    holdings = [
        # Two iShares ETFs (different CUSIPs) outweigh Nvidia only if added together.
        _holding(CITADEL, "ISHARES TR", "464287655", 60),
        _holding(CITADEL, "ISHARES TR", "464287200", 60),
        _holding(CITADEL, "NVIDIA CORPORATION", "67066G104", 100),
        _holding(AQR, "NVIDIA CORPORATION", "67066G104", 70),
    ]
    write_parquet(tmp_path, filings, holdings)
    return tmp_path


def _plan(question: str, **raw):
    plan = validate_plan(raw)
    assert plan is not None
    return match_question(question, plan, ROSTER)


def test_largest_position_is_one_security_not_an_issuer_name(data):
    q = "What was Citadel Advisors LLC's largest position by value in 2026 Q2?"
    plan = _plan(q, intent="lookup", metric="value", managers=["Citadel Advisors LLC"],
                 issuers=[], quarters=["2026Q2"], put_call="COMMON")
    assert execute(plan, data)["answer"] == ["NVIDIA CORPORATION", 100]


def test_single_winner_rank_returns_the_number(data):
    q = "Which manager held the largest Nvidia position in 2026 Q2?"
    plan = _plan(q, intent="rank", metric="value", managers=[], issuers=["Nvidia"],
                 quarters=["2026Q2"], put_call="COMMON", limit=1)
    result = execute(plan, data)
    assert (result["answer"], result["unit"]) == (100, "USD")


def test_list_rank_returns_names_and_takes_n_from_the_question(data):
    q = "Which two managers held the largest Nvidia positions in 2026 Q2?"
    plan = _plan(q, intent="rank", metric="value", managers=[], issuers=["Nvidia"],
                 quarters=["2026Q2"], put_call="COMMON", limit=1)
    assert plan.limit == 2
    result = execute(plan, data)
    assert result["answer"] == ["Citadel Advisors LLC", "AQR Capital Management LLC"]
    assert result["unit"] == "NAME"


def test_total_across_managers_is_a_sum_unless_average_is_asked(data):
    raw = dict(intent="aggregate", metric="value", managers=[], issuers=[],
               quarters=["2026Q2"], put_call="COMMON")
    total = _plan("What was the total reported value of all managers' holdings in 2026 Q2?", **raw)
    average = _plan("What was the average portfolio value across all managers in 2026 Q2?", **raw)
    assert execute(total, data)["answer"] == 400
    assert execute(average, data)["answer"] == 200


def test_average_position_is_per_manager_not_per_row(data):
    q = "What was the average Nvidia position value across managers in 2026 Q2?"
    plan = _plan(q, intent="aggregate", metric="value", managers=[], issuers=["Nvidia"],
                 quarters=["2026Q2"], put_call="COMMON")
    assert execute(plan, data)["answer"] == 85


def test_finalize_flattens_nested_rows_to_the_contract():
    out = finalize({"answer": [["A", "grew", 5], ["B", "shrunk", -3]], "unit": "SHARES",
                    "sources": ["0001423053-26-000012", "not-an-accession"]})
    assert out["answer"] == ["A", "grew", 5, "B", "shrunk", -3]
    assert out["sources"] == ["0001423053-26-000012"]
