"""Run the agent pipeline one stage at a time and record what each stage saw.

Mirrors agents.answer._answer step for step, using the same modules, so the UI
shows the real pipeline rather than a re-implementation. Read-only.
"""

from __future__ import annotations

import contextlib
import io
import os
import threading
import time
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import agents.plan as plan_mod
from agents import llm
from agents.answer import _HOSTILE, _OUT_OF_SCOPE, NULL, OUTPUT, finalize
from agents.execute import _holding_ok, _roster, execute, load_dataset
from agents.resolve import issuer_cusips, resolve_managers, roster_names
from agents.validate import match_question, validate_plan

MODES = ("mock", "live", "manual")
SAMPLE_ROWS = 25
SAMPLE_ISSUERS = 30
_SAMPLE_COLS = (
    "accession_number", "fund_name", "report_quarter", "name_of_issuer",
    "title_of_class", "cusip", "value", "ssh_prnamt", "ssh_prnamt_type",
    "put_call", "other_manager",
)
# The LLM mode lives in the environment and plan.complete_json is patched while
# recording, so traces run one at a time.
_LOCK = threading.Lock()


@lru_cache(maxsize=2)
def _dataset(output_dir: str, mtime: float) -> tuple[list[dict], list[dict]]:
    return load_dataset(Path(output_dir))


def _cached_dataset(output_dir: Path) -> tuple[list[dict], list[dict]]:
    mtime = max((output_dir / f).stat().st_mtime for f in ("filings.parquet", "holdings.parquet"))
    return _dataset(str(output_dir), mtime)


class _Trace:
    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []

    def run(self, key: str, title: str, fn: Callable[[dict], str]) -> str:
        """Run one stage. `fn` fills `detail` and returns pass, stop, or skip."""
        detail: dict[str, Any] = {}
        log = io.StringIO()
        t0 = time.perf_counter()
        try:
            with contextlib.redirect_stderr(log):
                status = fn(detail)
        except Exception as exc:
            status = "error"
            detail["error"] = f"{type(exc).__name__}: {exc}"
        self.steps.append({
            "key": key,
            "title": title,
            "status": status,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
            "log": log.getvalue().strip(),
            "detail": detail,
        })
        return status

    def done(self, final: dict[str, Any], reason: str = "") -> dict[str, Any]:
        stopped = next((s["key"] for s in self.steps if s["status"] in {"stop", "error"}), None)
        if not reason and stopped:
            step = next(s for s in self.steps if s["key"] == stopped)
            reason = step["detail"].get("error") or step["log"] or step["detail"].get("reason", "")
        return {"final": final, "stopped_at": stopped, "reason": reason, "steps": self.steps}


def _llm_info(mode: str) -> dict[str, Any]:
    if mode == "mock":
        return {"mode": "mock", "endpoint": None, "model": "canned (agents.llm._mock)"}
    return {
        "mode": mode,
        "endpoint": os.environ.get("LLM_BASE_URL"),
        "model": os.environ.get("LLM_MODEL") or "auto-discover",
    }


def trace(
    question: str,
    mode: str = "mock",
    manual_plan: dict[str, Any] | None = None,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    with _LOCK:
        previous = os.environ.get("LLM_MODE")
        if mode != "manual":
            os.environ["LLM_MODE"] = mode
        try:
            return _trace(question, mode, manual_plan, output_dir or OUTPUT)
        finally:
            if previous is None:
                os.environ.pop("LLM_MODE", None)
            else:
                os.environ["LLM_MODE"] = previous


def _trace(question: str, mode: str, manual_plan: dict | None, output_dir: Path) -> dict[str, Any]:
    t = _Trace()
    state: dict[str, Any] = {}

    # 1 · Pre-checks: the same gates answer.py applies before any model call.
    def precheck(d: dict) -> str:
        q = question if isinstance(question, str) else ""
        checks = [
            ("non-empty question", bool(q.strip()), "empty question"),
            ("not hostile (_HOSTILE)", not _HOSTILE.search(q),
             "refused: question looks like an attack, not a holdings query"),
            ("in scope: 2026 Q1/Q2 (_OUT_OF_SCOPE)", not _OUT_OF_SCOPE.search(q),
             "out of scope: this dataset is 2026 Q1 and 2026 Q2 only"),
            ("dataset present", (output_dir / "filings.parquet").exists()
             and (output_dir / "holdings.parquet").exists(), "dataset missing: run main.py first"),
        ]
        d["checks"] = []
        for name, ok, why in checks:
            d["checks"].append({"name": name, "ok": ok})
            if not ok:
                d["reason"] = why
                return "stop"
        return "pass"

    if t.run("precheck", "Pre-checks", precheck) != "pass":
        return t.done(dict(NULL))

    # 2 · Plan: one schema-guided completion, recorded on the way through.
    def plan(d: dict) -> str:
        roster = roster_names(output_dir)
        d["roster"] = roster
        if mode == "manual":
            d["llm"] = {"mode": "manual", "endpoint": None, "model": "none — plan typed by hand"}
            d["raw"] = manual_plan
            state["raw"] = manual_plan
            return "pass"
        d["llm"] = _llm_info(mode)
        call: dict[str, Any] = {}
        real = plan_mod.complete_json

        def recording(messages, schema, **kwargs):
            call["messages"] = list(messages)
            call["max_tokens"] = kwargs.get("max_tokens")
            return real(messages, schema, **kwargs)

        before = llm.usage()
        plan_mod.complete_json = recording
        try:
            state["raw"] = plan_mod.propose_plan(question, roster)
        finally:
            plan_mod.complete_json = real
            after = llm.usage()
            d["messages"] = call.get("messages", [])
            d["max_tokens"] = call.get("max_tokens")
            d["usage"] = {k: after[k] - before[k] for k in ("calls", "prompt_tokens", "completion_tokens")}
        d["schema"] = plan_mod.PLAN_SCHEMA
        d["raw"] = state["raw"]
        return "pass"

    if t.run("plan", "LLM → query plan", plan) != "pass":
        return t.done(dict(NULL))

    # 3 · Validate: untrusted model output → typed Plan, or nothing runs.
    def validate(d: dict) -> str:
        d["raw"] = state["raw"]
        p = validate_plan(state["raw"])
        if p is None:
            d["reason"] = "no executable plan"
            return "stop"
        d["plan"] = asdict(p)
        raw = state["raw"] if isinstance(state["raw"], dict) else {}
        d["defaulted"] = sorted(k for k, v in d["plan"].items()
                                if k not in raw or raw.get(k) in (None, "", []))
        filings, _ = _cached_dataset(output_dir)
        p = match_question(question, p, _roster(filings))
        if p is None:
            d["reason"] = "plan does not match the question"
            return "stop"
        d["plan"] = asdict(p)
        state["plan"] = p
        return "pass"

    if t.run("validate", "Validate plan", validate) != "pass":
        return t.done(dict(NULL))

    p = state["plan"]

    # 4 · Resolve: plan names → roster CIKs and filed issuer names. No model involved.
    def resolve(d: dict) -> str:
        filings, holdings = _cached_dataset(output_dir)
        roster = _roster(filings)
        by_cik = {cik: name for name, cik in roster}
        d["managers"] = []
        for q in p.managers:
            ciks = resolve_managers([q], roster)
            d["managers"].append({"query": q, "matches": [{"cik": c, "fund_name": by_cik[c]} for c in ciks]})
        d["all_managers"] = not p.managers
        ciks = resolve_managers(list(p.managers), roster)
        state["ciks"] = [c for _, c in roster] if not p.managers else ciks
        # Same path as the executor: names pick the securities, CUSIPs pick the rows.
        state["cusips"] = issuer_cusips(p.issuers, holdings) if p.issuers else None
        d["issuers"] = []
        for q in p.issuers:
            cusips = issuer_cusips([q], holdings)
            hit = sorted({r["name_of_issuer"] for r in holdings if r.get("cusip") in cusips})
            d["issuers"].append({"query": q, "count": len(hit), "names": hit[:SAMPLE_ISSUERS],
                                 "cusips": sorted(cusips)})
        if p.managers and not ciks:
            d["reason"] = "no unique manager match — executor will return null"
            return "warn"
        return "pass"

    t.run("resolve", "Resolve names", resolve)

    # 5 · Execute: fixed Python over the Parquet files.
    def run_exec(d: dict) -> str:
        filings, holdings = _cached_dataset(output_dir)
        ciks = state.get("ciks") or []
        rows = [r for r in holdings if _holding_ok(r, p, ciks, state.get("cusips"))]
        d["intent"] = p.intent
        d["rows_matched"] = len(rows)
        d["sample"] = [{c: r.get(c) for c in _SAMPLE_COLS} for r in rows[:SAMPLE_ROWS]]
        result = execute(p, output_dir)
        state["result"] = result
        d["result"] = result
        if result.get("answer") is None:
            d["reason"] = "executor found nothing that answers this"
            return "stop"
        return "pass"

    if t.run("execute", "Execute over Parquet", run_exec) == "error":
        return t.done(dict(NULL))

    # 6 · Post-check: answer.finalize, the contract guard answer.py applies last.
    def postcheck(d: dict) -> str:
        raw = state["result"]
        result = finalize(raw)
        state["final"] = result
        if result["answer"] is None and isinstance(raw, dict) and raw.get("answer") is not None:
            d["reason"] = "result failed the output contract"
            return "stop"
        kept = result["sources"]
        raw_sources = raw.get("sources") if isinstance(raw, dict) else None
        d["dropped_sources"] = [s for s in (raw_sources or []) if s not in kept]
        filings, _ = _cached_dataset(output_dir)
        by_acc = {f["accession_number"]: f for f in filings}
        d["sources"] = [
            {
                "accession_number": a,
                "fund_name": by_acc.get(a, {}).get("fund_name"),
                "form_type": by_acc.get(a, {}).get("form_type"),
                "report_quarter": by_acc.get(a, {}).get("report_quarter"),
                "filing_date": str(by_acc.get(a, {}).get("filing_date") or ""),
                "url": _edgar_url(by_acc.get(a, {}).get("cik"), a),
            }
            for a in kept
        ]
        return "pass"

    t.run("postcheck", "Post-check & sources", postcheck)
    return t.done(state.get("final") or dict(NULL))


def _edgar_url(cik: str | None, accession: str) -> str | None:
    if not cik:
        return None
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
