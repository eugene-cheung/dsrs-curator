"""Validate model-generated query parameters before execution.

Accepts a dictionary and returns a typed Plan, or None for rejected input.
Checks supported values, list bounds, and forbidden execution-related fields.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, replace
from typing import Any

from agents.resolve import ISSUER_ALIASES, _alias_family, normalize_issuer, resolve_managers
from curator.cik import normalize_name

ALLOWED_INTENTS = frozenset({"rank", "aggregate", "delta", "lookup", "exists", "unsupported"})
ALLOWED_METRICS = frozenset({"value", "shares", "count", "name", "percent"})
ALLOWED_QUARTERS = frozenset({"2026Q1", "2026Q2"})
ALLOWED_PUT_CALL = frozenset({"COMMON", "CALL", "PUT", "OPTION", "ANY"})
ALLOWED_FORM = frozenset({"ANY", "13F-HR", "13F-NT"})
ALLOWED_SSH = frozenset({"ANY", "SH", "PRN"})
ALLOWED_GROUP = frozenset({"manager", "issuer", "none"})
ALLOWED_ORDER = frozenset({"desc", "asc"})
ALLOWED_BOTH = frozenset({"yes", "no"})
FORBIDDEN_KEYS = frozenset(
    {
        "sql",
        "query",
        "code",
        "python",
        "path",
        "file",
        "eval",
        "exec",
        "cmd",
        "shell",
        "steps",
        "script",
    }
)
MAX_NAME_LEN = 120
MAX_LIST = 20


@dataclass(frozen=True)
class Plan:
    intent: str
    metric: str
    managers: tuple[str, ...]
    issuers: tuple[str, ...]
    quarters: tuple[str, ...]
    put_call: str
    form_type: str
    ssh_prnamt_type: str
    group_by: str
    order: str
    limit: int
    compare_from: str
    compare_to: str
    require_both: str
    # Set from the question text in match_question, never by the model.
    average: bool = False


def _strings(value: Any, label: str) -> tuple[str, ...] | None:
    if value is None:
        return ()
    if not isinstance(value, list):
        print(f"plan rejected: {label} must be a list", file=sys.stderr)
        return None
    if len(value) > MAX_LIST:
        print(f"plan rejected: {label} longer than {MAX_LIST}", file=sys.stderr)
        return None
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            print(f"plan rejected: {label} items must be strings", file=sys.stderr)
            return None
        if len(item) > MAX_NAME_LEN or "\x00" in item:
            print(f"plan rejected: {label} item looks hostile", file=sys.stderr)
            return None
        if ".." in item or "/" in item or "\\" in item:
            print(f"plan rejected: {label} must not contain a path", file=sys.stderr)
            return None
        cleaned = item.strip()
        if cleaned:
            out.append(cleaned)
    return tuple(out)


def validate_plan(raw: Any) -> Plan | None:
    """Return a Plan or None. None means the executor must not run."""
    if not isinstance(raw, dict):
        print("plan rejected: not an object", file=sys.stderr)
        return None
    bad = FORBIDDEN_KEYS & set(raw)
    if bad:
        print(f"plan rejected: forbidden key(s) {sorted(bad)}", file=sys.stderr)
        return None

    intent = raw.get("intent")
    if intent not in ALLOWED_INTENTS:
        print(f"plan rejected: intent {intent!r}", file=sys.stderr)
        return None
    if intent == "unsupported":
        print(
            f"plan unsupported: {raw.get('reason') or 'out of scope'}",
            file=sys.stderr,
        )
        return None

    metric = raw.get("metric", "value")
    if metric not in ALLOWED_METRICS:
        print(f"plan rejected: metric {metric!r}", file=sys.stderr)
        return None

    managers = _strings(raw.get("managers") or [], "managers")
    issuers = _strings(raw.get("issuers") or [], "issuers")
    if managers is None or issuers is None:
        return None

    quarters_raw = raw.get("quarters") or []
    quarters = _strings(quarters_raw, "quarters")
    if quarters is None:
        return None
    if any(q not in ALLOWED_QUARTERS for q in quarters):
        print(f"plan rejected: quarters {quarters}", file=sys.stderr)
        return None

    put_call = raw.get("put_call") or "COMMON"
    form_type = raw.get("form_type") or "ANY"
    ssh = raw.get("ssh_prnamt_type") or "ANY"
    group_by = raw.get("group_by") or "manager"
    order = raw.get("order") or "desc"
    require_both = raw.get("require_both") or "no"
    compare_from = raw.get("compare_from") or "none"
    compare_to = raw.get("compare_to") or "none"

    if put_call not in ALLOWED_PUT_CALL:
        print(f"plan rejected: put_call {put_call!r}", file=sys.stderr)
        return None
    if form_type not in ALLOWED_FORM:
        print(f"plan rejected: form_type {form_type!r}", file=sys.stderr)
        return None
    if ssh not in ALLOWED_SSH:
        print(f"plan rejected: ssh_prnamt_type {ssh!r}", file=sys.stderr)
        return None
    if group_by not in ALLOWED_GROUP:
        print(f"plan rejected: group_by {group_by!r}", file=sys.stderr)
        return None
    if order not in ALLOWED_ORDER:
        print(f"plan rejected: order {order!r}", file=sys.stderr)
        return None
    if require_both not in ALLOWED_BOTH:
        print(f"plan rejected: require_both {require_both!r}", file=sys.stderr)
        return None
    if compare_from not in ALLOWED_QUARTERS | {"none"}:
        print(f"plan rejected: compare_from {compare_from!r}", file=sys.stderr)
        return None
    if compare_to not in ALLOWED_QUARTERS | {"none"}:
        print(f"plan rejected: compare_to {compare_to!r}", file=sys.stderr)
        return None

    limit = raw.get("limit", 1)
    if not isinstance(limit, int) or isinstance(limit, bool):
        print(f"plan rejected: limit {limit!r}", file=sys.stderr)
        return None
    # Models emit 0 or -1 for "no limit". The winner is still the safe reading.
    if limit < 1:
        limit = 1
    if limit > MAX_LIST:
        limit = MAX_LIST

    if intent == "delta":
        if compare_from == "none":
            compare_from = "2026Q1"
        if compare_to == "none":
            compare_to = "2026Q2"
        if compare_from not in ALLOWED_QUARTERS or compare_to not in ALLOWED_QUARTERS:
            print("plan rejected: delta needs in-scope compare quarters", file=sys.stderr)
            return None

    # Two quarter-end snapshots summed is no position anyone holds. A Q1→Q2
    # question is a delta; anything else here would be a confident wrong number.
    if intent in {"rank", "aggregate", "lookup"} and metric in {"value", "shares", "percent"}:
        if len(set(quarters)) > 1:
            print("plan rejected: sums value across quarters; Q1→Q2 needs intent=delta",
                  file=sys.stderr)
            return None

    if not quarters:
        compared = tuple(q for q in (compare_from, compare_to) if q != "none")
        if compared:
            quarters = tuple(dict.fromkeys(compared))
        else:
            print("plan rejected: quarters required", file=sys.stderr)
            return None

    return Plan(
        intent=intent,
        metric=metric,
        managers=managers,
        issuers=issuers,
        quarters=quarters,
        put_call=put_call,
        form_type=form_type,
        ssh_prnamt_type=ssh,
        group_by=group_by,
        order=order,
        limit=limit,
        compare_from=compare_from,
        compare_to=compare_to,
        require_both=require_both,
    )


# ---------------------------------------------------------------------------
# Question ↔ plan cross-check. A valid plan can still answer a different
# question: drop "Apple" and the executor ranks whole books; drop "Third Point"
# and it lists every fund. Both look like confident answers, so refuse instead.

_GENERIC_MANAGER = frozenset(
    {
        "ADVISERS",
        "ADVISORS",
        "AND",
        "ASSET",
        "ASSOCIATES",
        "CAPITAL",
        "CO",
        "FUND",
        "FUNDS",
        "GLOBAL",
        "GROUP",
        "INVESTMENT",
        "INVESTMENTS",
        "INVESTORS",
        "MANAGEMENT",
        "PARTNERS",
        "TECHNOLOGIES",
        "VALUE",
    }
)
# Too ordinary to mark a manager on their own ("third quarter", "Man Group").
_COMMON_WORDS = frozenset({"FIRST", "LONE", "MAN", "POINT", "SECOND", "SQUARE", "THIRD"})

_QUARTER_PATTERNS = {
    "2026Q1": re.compile(r"2026\s*Q\s*1\b|\bQ\s*1\s*(?:of\s+)?2026|\bfirst\s+quarter", re.I),
    "2026Q2": re.compile(r"2026\s*Q\s*2\b|\bQ\s*2\s*(?:of\s+)?2026|\bsecond\s+quarter", re.I),
}


# "added the most" wants one winner; require_both=yes returns every holder.
_SUPERLATIVE = re.compile(r"\b(?:most|least|largest|biggest|smallest|top)\b", re.I)
_BOTH = re.compile(r"\bboth\b", re.I)


_CUT = re.compile(r"\b(?:cut|cuts|reduc\w*|sold|sell\w*|decreas\w*|trim\w*|shrank|shrink\w*|"
                  r"lower\w*|dump\w*|exit\w*)\b", re.I)
_ADD = re.compile(r"\b(?:add\w*|increas\w*|bought|buy\w*|grew|grow\w*|rais\w*)\b", re.I)
# The executor counts holdings rows / issuers, never filings.
_COUNT_FILERS = re.compile(r"\bhow\s+many\s+(?:\w+\s+){0,2}(?:managers?|funds?|filers?|firms?|"
                           r"institutions?)\b", re.I)
# Percent is not implemented, whatever metric the model picked for it.
_PERCENT = re.compile(r"(?:\bpercent\w*|%|\bshare\s+of\b|\bportion\s+of\b|\bfraction\s+of\b)", re.I)
_WHAT_HELD = re.compile(r"\bwhat\s+(?:did|does|do)\s+.+?\s+(?:hold|own)\b", re.I)
# "total across managers" and "average across managers" are different numbers;
# the plan schema has no field for it, so the question decides.
_AVERAGE = re.compile(r"\b(?:average|mean|typical)\b", re.I)
_NUMBER_WORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                 "eight": 8, "nine": 9, "ten": 10}
_TOP_N = re.compile(r"\btop\s+(\d+|two|three|four|five|six|seven|eight|nine|ten)\b|"
                    r"\b(\d+|two|three|four|five|six|seven|eight|nine|ten)\s+"
                    r"(?:\w+\s+)?(?:managers|funds|firms|filers)\b", re.I)


def _asked_limit(question: str) -> int | None:
    m = _TOP_N.search(question)
    if not m:
        return None
    word = (m.group(1) or m.group(2)).lower()
    return int(word) if word.isdigit() else _NUMBER_WORDS[word]


def _unsupported_shape(question: str, plan: Plan) -> str | None:
    """Plans the executor would answer with a number of the wrong kind."""
    if plan.metric == "percent" or _PERCENT.search(question):
        return "percent/share-of questions are not implemented (executor would return dollars)"
    if plan.intent == "aggregate" and plan.metric == "count" and _COUNT_FILERS.search(question):
        return "counting managers/filings is not supported (executor counts issuers)"
    if (plan.intent == "lookup" and plan.issuers and not plan.managers
            and _WHAT_HELD.search(question)):
        return "'what did X hold' names a non-roster entity; an issuer filter would list its holders"
    return None


def _words(text: str) -> str:
    """Upper-case words padded with spaces, so ` X ` is a whole-word test."""
    s = re.sub(r"[^A-Z0-9]+", " ", text.upper().replace("&", " AND "))
    return f" {s.strip()} "


def _manager_aliases(name: str) -> set[str]:
    """Ways a question can name this manager: legal name, then its distinctive core."""
    out: set[str] = set()
    full = normalize_name(name)
    if full and full not in _COMMON_WORDS:
        out.add(full)
    core = [t for t in full.split() if t not in _GENERIC_MANAGER and len(t) > 1]
    if core:
        joined = " ".join(core)
        if len(core) > 1 or joined not in _COMMON_WORDS:
            out.add(joined)
        if len(core) > 1 and core[0] not in _COMMON_WORDS:
            out.add(core[0])  # "Pershing" for Pershing Square
    for inner in re.findall(r"\(([^)]*)\)", name):
        n = normalize_name(inner)
        if n and n not in _COMMON_WORDS:
            out.add(n)  # "Greenlight" for DME Capital Management LP (Greenlight)
    return out


def _named_managers(question: str, roster: list[tuple[str, str]]) -> dict[str, str]:
    """CIK → fund name for every roster manager the question names."""
    owners: dict[str, set[str]] = {}
    for name, cik in roster:
        for alias in _manager_aliases(name):
            owners.setdefault(alias, set()).add(cik)
    words = _words(question)
    by_cik = {cik: name for name, cik in roster}
    hit: dict[str, str] = {}
    for alias, ciks in owners.items():
        if len(ciks) == 1 and f" {alias} " in words:
            cik = next(iter(ciks))
            hit[cik] = by_cik[cik]
    return hit


def _issuer_in_question(issuer: str, words: str) -> bool:
    family = _alias_family(issuer)
    if family and any(f" {alias} " in words for alias in family):
        return True
    key = normalize_issuer(issuer)
    return bool(key) and f" {key.split()[0]} " in words


def match_question(question: str, plan: Plan, roster: list[tuple[str, str]]) -> Plan | None:
    """Return the plan if it answers the question as asked, else None (reason on stderr).

    Checks managers and known issuer aliases in both directions (named but
    dropped, filtered but never named) and, outside delta, the quarters. A
    manager list that is the whole roster means "all managers" and is cleared,
    since the executor reads a non-empty list as "these named managers".
    """
    if plan.managers and not _named_managers(question, roster):
        everyone = {cik for _, cik in roster}
        if set(resolve_managers(list(plan.managers), roster)) == everyone:
            plan = replace(plan, managers=())
    if plan.intent == "delta" and plan.require_both == "yes":
        if _SUPERLATIVE.search(question) and not _BOTH.search(question):
            plan = replace(plan, require_both="no")
    # "cut the most" is the most negative change; desc would return the biggest add.
    if plan.intent == "delta" and _CUT.search(question) and not _ADD.search(question):
        if plan.order != "asc":
            print("plan repaired: cut/reduced/sold question needs order=asc", file=sys.stderr)
            plan = replace(plan, order="asc")
    if plan.intent == "aggregate" and _AVERAGE.search(question):
        plan = replace(plan, average=True)
    # "top 3" / "which three managers" is a list of that length, whatever limit the model set.
    asked = _asked_limit(question)
    if plan.intent == "rank" and asked and asked != plan.limit:
        print(f"plan repaired: question asks for {asked}, plan limit was {plan.limit}",
              file=sys.stderr)
        plan = replace(plan, limit=min(asked, MAX_LIST))
    reason = _unsupported_shape(question, plan)
    if reason:
        print(f"plan not executable: {reason}", file=sys.stderr)
        return None
    reason = _mismatch(question, plan, roster)
    if reason:
        print(f"plan does not match question: {reason}", file=sys.stderr)
        return None
    return plan


def _mismatch(question: str, plan: Plan, roster: list[tuple[str, str]]) -> str | None:
    words = _words(question)

    named = _named_managers(question, roster)
    planned = set(resolve_managers(list(plan.managers), roster)) if plan.managers else set()
    dropped = [named[c] for c in sorted(named) if c not in planned]
    if dropped:
        return f"question names manager(s) {dropped} the plan does not filter on"
    extra = sorted(planned - set(named))
    if extra:
        return f"plan filters on manager(s) {list(plan.managers)} the question does not name"

    planned_families = {_alias_family(q) for q in plan.issuers}
    for key, fam in ISSUER_ALIASES.items():
        if f" {key} " in words and fam not in planned_families:
            return f"question names issuer {key} the plan does not filter on"
    invented = [q for q in plan.issuers if not _issuer_in_question(q, words)]
    if invented:
        return f"plan filters on issuer(s) {invented} the question does not name"

    if plan.intent == "delta" and plan.require_both == "yes" and _SUPERLATIVE.search(question):
        return "a 'most/largest' question needs one winner, not every holder in both quarters"

    if plan.intent != "delta":
        asked = {q for q, pat in _QUARTER_PATTERNS.items() if pat.search(question)}
        if asked and set(plan.quarters) != asked:
            return f"question asks about {sorted(asked)} but plan uses {list(plan.quarters)}"
    return None
