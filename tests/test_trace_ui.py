"""Test the step-by-step trace and its local server without a live model.

Checks the trace agrees with agents.answer.main and leaves global state as found.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from datetime import date
from http.server import HTTPServer
from pathlib import Path

import pytest

os.environ["LLM_MODE"] = "mock"

import agents.answer as answer
import agents.plan as plan_mod
from curator.write import write_parquet
from demo.trace import trace
from demo.trace_ui import make_handler

APPLE_PLAN = {
    "intent": "rank", "metric": "value", "issuers": ["Apple"],
    "quarters": ["2026Q2"], "put_call": "COMMON",
}


@pytest.fixture
def data(tmp_path: Path) -> Path:
    filing = {
        "accession_number": "0001423053-26-000012", "cik": "0001423053",
        "fund_name": "Citadel Advisors LLC", "filing_manager": "CITADEL ADVISORS LLC",
        "form_type": "13F-HR", "report_period": date(2026, 6, 30), "report_quarter": "2026Q2",
        "filing_date": date(2026, 8, 14), "is_amendment": False, "amendment_no": None,
        "amendment_type": None, "report_type": "13F HOLDINGS REPORT",
        "form_13f_file_number": "028-1", "crd_number": "001", "sec_file_number": "801-1",
        "other_included_managers_count": 0, "table_entry_total": 2, "table_value_total": 300,
    }
    holding = {
        "accession_number": "0001423053-26-000012", "cik": "0001423053",
        "report_quarter": "2026Q2", "name_of_issuer": "APPLE INC", "title_of_class": "COM",
        "cusip": "037833100", "figi": None, "value": 100, "ssh_prnamt": 10,
        "ssh_prnamt_type": "SH", "put_call": None, "investment_discretion": "SOLE",
        "other_manager": None, "voting_sole": 10, "voting_shared": 0, "voting_none": 0,
    }
    reit = dict(holding, name_of_issuer="APPLE HOSPITALITY REIT", cusip="03784Y200", value=9999)
    write_parquet(tmp_path, [filing], [holding, reit])
    return tmp_path


def _keys(result: dict) -> list[str]:
    return [s["key"] for s in result["steps"]]


def test_manual_plan_matches_answer_main(data, monkeypatch):
    traced = trace("Who held the most Apple in 2026 Q2?", "manual", APPLE_PLAN, data)
    monkeypatch.setattr(answer, "propose_plan", lambda q, roster: dict(APPLE_PLAN))
    assert traced["final"] == answer.main("Who held the most Apple in 2026 Q2?", data)
    assert traced["final"]["answer"] == 100
    assert _keys(traced) == ["precheck", "plan", "validate", "resolve", "execute", "postcheck"]
    resolve = traced["steps"][3]["detail"]
    assert resolve["issuers"][0]["names"] == ["APPLE INC"]


def test_mock_stops_at_validate_and_restores_state(data):
    real = plan_mod.complete_json
    os.environ["LLM_MODE"] = "live"
    try:
        traced = trace("Who held the most Apple in 2026 Q2?", "mock", output_dir=data)
        assert os.environ["LLM_MODE"] == "live"
    finally:
        os.environ["LLM_MODE"] = "mock"
    assert plan_mod.complete_json is real
    assert traced["stopped_at"] == "validate"
    assert traced["final"]["answer"] is None
    plan = traced["steps"][1]["detail"]
    assert plan["messages"][0]["role"] == "system"
    assert plan["usage"]["calls"] == 0


def test_out_of_scope_never_reaches_the_model(data):
    traced = trace("Average portfolio value in 2026 Q3?", "mock", output_dir=data)
    assert _keys(traced) == ["precheck"]
    assert "out of scope" in traced["reason"]


def test_forbidden_plan_key_is_rejected(data):
    traced = trace("Apple 2026 Q2", "manual", dict(APPLE_PLAN, sql="drop table holdings"), data)
    assert traced["stopped_at"] == "validate"
    assert "forbidden" in traced["steps"][2]["log"]


def test_example_plans_answer_every_in_scope_question():
    from agents.usage_run import example_questions
    from demo.trace_ui import EXAMPLE_PLANS

    plans = json.loads(EXAMPLE_PLANS.read_text())
    for q in example_questions():
        traced = trace(q, "manual", plans[q])
        if "Q3" in q:
            assert traced["stopped_at"] == "precheck"
        else:
            assert traced["final"]["answer"] is not None, q
            assert traced["final"]["sources"], q


def test_unknown_manager_warns_then_nulls(data):
    plan = dict(APPLE_PLAN, managers=["Nobody Capital"])
    traced = trace("Apple 2026 Q2", "manual", plan, data)
    assert traced["steps"][3]["status"] == "warn"
    assert traced["stopped_at"] == "execute"
    assert traced["final"]["answer"] is None


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), make_handler())
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _post(url: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_server_serves_page_info_and_rejects_bad_mode(server):
    with urllib.request.urlopen(server + "/") as resp:
        assert b"Agent trace" in resp.read()
    with urllib.request.urlopen(server + "/api/info") as resp:
        info = json.loads(resp.read())
    assert info["modes"] == ["mock", "live", "manual"]
    assert len(info["examples"]) == 10
    assert all(e["plan"] for e in info["examples"]), "every example needs a reference plan"
    status, body = _post(server + "/api/trace", {"question": "x", "mode": "shell"})
    assert status == 400 and "mode" in body["error"]
