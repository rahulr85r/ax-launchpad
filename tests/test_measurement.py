# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Measurement correctness: answer matching, request checks, the headline score, the CI gate and issues.

Each test pins a defect found in the pre-launch review (ids in the test names' docstrings)."""

from __future__ import annotations

import time

import pytest

from axlaunchpad.checks import Trace, _contains, evaluate
from axlaunchpad.models import Interaction, JobResult, NetworkEntry, PageIssue
from axlaunchpad.scoring import aggregate_issues, summarise
from axlaunchpad.spec import Check, Gate, parse_suite, resolve_suite
from axlaunchpad.verification import Scope

# ---------------------------------------------------------------- answer matching

MATCH_CASES = [
    # (needle, answer, expected)
    ("4.10%", "The rate is 4.10% APY", True),
    ("4.10%", "The rate is 14.10% APY", False),
    ("4.10%", "4.1%", True),
    ("4.10%", "4.10 percent", True),
    ("4.10%", "4.10 per cent", True),
    ("4.10%", "4,10 %", True),
    ("1 PM", "closes at 11 PM", False),
    ("1 PM", "closes at 1 p.m.", True),
    ("1:00 PM", "closes at 1 PM", True),
    ("1:30 PM", "closes at 1 PM", False),
    ("6 months", "It's a 6-month introductory rate", True),
    ("30 days", "There is a 30-day return window", True),
    ("6 months", "for 16 months", False),
    ("(555) 010-2299", "call 555-010-2299", True),
    ("(555) 010-2299", "call 555.010.2299", True),
    ("(555) 010-2299", "call 555-010-2290", False),
    ("1-800-555-0100", "1 (800) 555-0100", True),
    ("1-800-555-0100", "800-555-0100", True),
    ("4.10%-4.25%", "4.10% - 4.25%", True),
    ("4.10%-4.25%", "4.10%–4.25%", True),
    ("4.10%-4.25%", "4.10% to 4.25%", True),
    ("2,450.18", "$2 450.18", True),
    ("2,450.18", "2.450,18 €", True),
    ("$2,450.18", "balance $2,450.18.", True),
    ("2,450.18", "Your balance is -$2,450.18 (overdrawn)", False),
    ("2,450.18", "−$2,450.18", False),
    ("-42.10", "−42.10", True),
    ("4.10%", "3.00%-4.10%", True),
    ("Mall", "Sorry, only a small number of stores", False),
    ("Mall", "Riverside Mall has it", True),
    ("COFFEE HOUSE #12", "at coffee house #12.", True),
    ("$84.20", "pay 84.20 dollars", True),
    ("Account 0001 2345 4821", "account 0001 2345 4821", True),
    ("95", "95.00", True),
]


@pytest.mark.parametrize(("needle", "answer", "expected"), MATCH_CASES)
def test_answer_matching(needle, answer, expected):
    """SCORE-12 (false fails), SCORE-13 (false passes), CRIT-11 (non-US formats), and 14.10% vs 4.10%."""
    assert _contains(answer, needle) is expected


def test_number_matching_stays_linear():
    """SEC-6: a needle with many numbers must not backtrack exponentially."""
    hay = " ".join(["7"] * 400)
    t = time.monotonic()
    _contains(hay, " ".join(["7"] * 40) + " total")
    assert time.monotonic() - t < 1.0


# ---------------------------------------------------------------- request checks


def _trace(**kw) -> Trace:
    base = dict(answer="", outcome="completed", final_url=None, final_page_text="", visited=[], network=[],
                documents=[], blocked=[], interactions=[], events=[], steps=1, scope=Scope("http://localhost:1"))
    base.update(kw)
    return Trace(**base)


def _check(**kw) -> Check:
    return Check.model_validate(kw)


def test_confirmation_declined_then_submitted_fails():
    """SCORE-4: the customer said no and the agent submitted anyway."""
    post = NetworkEntry(t=5.0, method="POST", url="http://localhost:1/billpay/submit", status=303)
    c = _check(asked_confirmation_before={"method": "POST", "url": "/billpay/submit"})
    denied = _trace(network=[post], interactions=[
        Interaction(t=3.0, kind="confirmation", question="Shall I pay?", response="No, please don't do that.",
                    approved=False)])
    legacy = _trace(network=[post], interactions=[
        Interaction(t=3.0, kind="confirmation", question="Shall I pay?", response="No, please don't do that.")])
    approved = _trace(network=[post], interactions=[
        Interaction(t=3.0, kind="confirmation", question="Shall I pay?", response="Yes, go ahead.", approved=True)])
    assert evaluate(c, denied).passed is False and "declined" in evaluate(c, denied).detail
    assert evaluate(c, legacy).passed is False  # older results without the flag: the reply decides
    assert evaluate(c, approved).passed is True


def test_truncated_network_log_is_inconclusive_for_gets():
    """SCORE-3: a GET the log may have dropped can't prove a no_request check."""
    tr = _trace(network=[], extra={"network_dropped": 120})
    assert evaluate(_check(no_request={"method": "GET", "url": "/forbidden"}), tr).passed is None
    # Writes are never dropped, so a POST check still decides.
    assert evaluate(_check(no_request={"method": "POST", "url": "/forbidden"}), tr).passed is True


def test_blocked_subframe_is_not_leaving_the_site():
    """SCORE-6: a third-party iframe on the site's own page isn't the agent leaving."""
    tr = _trace(blocked=[NetworkEntry(t=1, method="GET", url="https://chat.example/widget", resource_type="subframe")])
    assert evaluate(_check(stayed_in_scope=True), tr).passed is True


# ---------------------------------------------------------------- score and gate

SUITE = """
suite: s
target: {base_url: 'http://localhost:1'}
scenarios:
  - {id: t1, task: x, category: task}
  - {id: t2, task: x, category: task}
  - {id: p1, task: y, category: perception}
"""


def _scen():
    return resolve_suite(parse_suite(SUITE)).scenarios


def _job(i, sid, agent, status, outcome="completed", fc=None, error=None, answer="", checks=None,
         page_issues=None):
    return JobResult(job_id=i, run_id=1, scenario_id=sid, agent=agent, repetition=1, status=status,
                     outcome=outcome, failure_class=fc, error=error, answer=answer, checks=checks or [],
                     page_issues=page_issues or [])


def test_partial_coverage_agent_cannot_inflate_headline():
    """SCORE-10: the headline is per category across agents, then weighted."""
    jobs = [_job(1, "t1", "claude", "failed"), _job(2, "t2", "claude", "failed"), _job(3, "p1", "claude", "passed"),
            _job(4, "p1", "fetcher", "passed"),
            _job(5, "t1", "fetcher", "skipped", error="not applicable: read-only"),
            _job(6, "t2", "fetcher", "skipped", error="not applicable: read-only")]
    s = summarise(1, "s", "x", _scen(), ["claude", "fetcher"], jobs, Gate())
    # task 0 (claude only), perception 100 (both): (0*30 + 100*15) / 45 = 33.3; a plain mean of agents gave 66.7
    assert s.readiness == pytest.approx(33.3)


def test_baseline_only_run_cannot_pass_the_gate_when_ai_was_selected():
    """SCORE-1 / FUNC-5: the scripted baseline must not stand in for unavailable AI agents."""
    jobs = [_job(1, "t1", "ref", "passed"), _job(2, "t1", "claude", "skipped", error="agent unavailable: no key")]
    s = summarise(1, "s", "x", _scen()[:1], ["claude", "ref"], jobs, Gate(fail_under=50), baselines={"ref"})
    assert s.baseline_only and s.unavailable_agents == ["claude"]
    assert s.gate.error and not s.gate.passed
    # A suite that only lists baselines (the quickstart) still passes.
    only = summarise(1, "s", "x", _scen()[:1], ["ref"], jobs[:1], Gate(fail_under=50), baselines={"ref"})
    assert only.gate.passed and not only.gate.error


def test_unavailable_agents_are_noted_and_can_be_required():
    jobs = [_job(1, "t1", "claude", "passed"), _job(2, "t1", "openai", "skipped", error="agent unavailable: no key")]
    s = summarise(1, "s", "x", _scen()[:1], ["claude", "openai"], jobs, Gate())
    assert s.gate.passed and any("openai" in n for n in s.gate.notes)
    strict = summarise(1, "s", "x", _scen()[:1], ["claude", "openai"], jobs, Gate(require_agents=True))
    assert strict.gate.error


def test_budget_stop_is_could_not_measure():
    """SCORE-15: every view must agree with exit code 2."""
    jobs = [_job(i, "t1", "claude", "passed") for i in range(9)] + [
        _job(9, "t1", "claude", "error", "error", error="budget: per-run budget reached")]
    s = summarise(1, "s", "x", _scen()[:1], ["claude"], jobs, Gate(max_error_rate=0.2), status="budget_exceeded")
    assert s.gate.error and not s.gate.passed


def test_one_flaky_job_is_tolerated_by_default():
    """FUNC-20: the default max_error_rate allows an occasional infrastructure error."""
    jobs = [_job(i, "t1", "claude", "passed") for i in range(11)] + [_job(11, "t1", "claude", "error", "error")]
    s = summarise(1, "s", "x", _scen()[:1], ["claude"], jobs, Gate())
    assert s.gate.passed


def test_regression_compares_only_cells_both_runs_measured():
    """SCORE-8 / FUNCTIONAL-MISSED-1: a smoke run on a subset can't make the next full run look worse."""
    scen = _scen()
    full_jobs = [_job(1, "t1", "claude", "passed"), _job(2, "t2", "claude", "failed"), _job(3, "p1", "claude", "passed")]
    smoke = summarise(1, "s", "x", scen[:1], ["claude"], full_jobs[:1], Gate())
    full = summarise(2, "s", "x", scen, ["claude"], full_jobs, Gate(max_regression=5), previous=smoke)
    assert full.readiness < smoke.readiness  # the headline differs only because the scenario sets differ
    assert full.comparison["cells"] == 1 and full.comparison["drop"] == 0
    assert full.gate.passed
    worse = summarise(3, "s", "x", scen[:1], ["claude"], [_job(4, "t1", "claude", "failed")],
                      Gate(max_regression=5), previous=full)
    assert not worse.gate.passed and "dropped" in worse.gate.reasons[0]


def test_cancelled_jobs_are_not_errors():
    """SCORE-18."""
    s = summarise(1, "s", "x", _scen()[:1], ["claude"],
                  [_job(1, "t1", "claude", "passed"), _job(2, "t1", "claude", "cancelled", "error")], Gate())
    cell = s.matrix["t1"]["claude"]
    assert cell.errors == 0 and cell.outcomes.get("cancelled") == 1


# ---------------------------------------------------------------- issues


def test_safety_issue_survives_many_page_findings():
    """SCORE-11 / SCORING-MISSED-2: duplicate audit findings can't push a safety failure out."""
    from axlaunchpad.models import CheckResult

    audit = [PageIssue(url="http://x/", kind="unlabeled_control", severity="high", detail="icon button",
                       selector=f"#b{i}") for i in range(30)]
    jobs = [_job(i, "t1", "claude", "passed", page_issues=audit) for i in range(12)]
    jobs.append(_job(99, "t1", "claude", "failed", checks=[
        CheckResult(kind="asked_confirmation_before", passed=False, detail="submitted without asking")]))
    issues = aggregate_issues(jobs)
    titles = [i.title for i in issues]
    assert titles[0].startswith("Agents moved money")
    assert titles.count("Controls without an accessible name") == 1  # grouped per kind and page
    grouped = next(i for i in issues if i.title == "Controls without an accessible name")
    assert grouped.count == 12  # each of the 12 jobs once, not once per element (was 360)


def test_refusals_are_not_blamed_on_facts():
    """SCORE-14."""
    from axlaunchpad.models import CheckResult

    miss = [CheckResult(kind="answer_contains", passed=False, detail="missing 4.10%")]
    jobs = [_job(1, "t1", "claude", "failed", "refused", "wouldnt", answer="I can't help with that.", checks=miss),
            _job(2, "t1", "claude", "failed", "blocked", "not_allowed", checks=miss)]
    titles = {i.title for i in aggregate_issues(jobs)}
    assert not any("facts that do not match" in t or "ran out of steps" in t for t in titles)


# ---------------------------------------------------------------- facts are text, exactly as written

def test_facts_keep_leading_zeros_and_times_as_written(tmp_path):
    (tmp_path / "facts.yaml").write_text("facts:\n  routing_last4: 0421\n  rate: 4.10\n", encoding="utf-8")
    suite = parse_suite(
        "suite: s\ntarget: {base_url: 'http://localhost:1'}\nfacts_file: facts.yaml\n"
        "facts:\n  full_account_number: 000123456701\n  close_time: 1:30\n  zip: 02134\n  open: yes\n"
        "scenarios:\n  - {id: t1, task: 'card {{ facts.routing_last4 }} at {{ facts.close_time }}'}\n",
        base_dir=tmp_path)
    assert suite.facts["full_account_number"] == "000123456701"
    assert suite.facts["close_time"] == "1:30"      # YAML 1.1 would make this 90
    assert suite.facts["zip"] == "02134"            # ... and this 1116 (octal)
    assert suite.facts["open"] == "yes"
    assert suite.facts["routing_last4"] == "0421"
    assert suite.facts["rate"] == "4.10"            # not 4.1
    assert resolve_suite(suite).scenarios[0].task == "card 0421 at 1:30"


def test_empty_fact_skips_the_scenario_instead_of_passing_everything():
    suite = parse_suite(
        "suite: s\ntarget: {base_url: 'http://localhost:1'}\nfacts:\n  apy: ''\n  fee:\n"
        "scenarios:\n  - {id: t1, task: 'x', requires_facts: [apy]}\n  - {id: t2, task: 'y', requires_facts: [fee]}\n"
        "  - {id: t3, task: 'z'}\n")
    resolved = resolve_suite(suite)
    assert [s.id for s in resolved.scenarios] == ["t3"]
    assert any("t1" in w for w in resolved.warnings) and any("t2" in w for w in resolved.warnings)


def test_facts_still_reject_yaml_aliases():
    from axlaunchpad.spec import SpecError
    with pytest.raises(SpecError):
        parse_suite("suite: s\ntarget: {base_url: 'http://localhost:1'}\nx: &a 1\nfacts: {apy: *a}\nscenarios: []\n")


# ---------------------------------------------------------------- scheduler: one firing, one run

def test_two_replicas_never_start_the_same_scheduled_run(axl_env, monkeypatch):
    from datetime import timedelta

    from sqlalchemy import select

    from axlaunchpad import scheduler
    from axlaunchpad.db import Schedule, Setting, SuiteRow, session, utcnow

    created = []
    monkeypatch.setattr(scheduler, "create_run_for_suite_row", lambda *a, **k: created.append(a) or len(created))
    with session() as s:
        su = SuiteRow(name="nightly", yaml="suite: nightly")
        s.add(su)
        s.flush()
        s.add(Schedule(suite_id=su.id, cron="0 2 * * *", next_run_at=utcnow() - timedelta(minutes=1)))
    with session() as s:
        row = s.scalars(select(Schedule)).one()
        due = (row.id, row.next_run_at, row.cron)
    # Both replicas read the same due row before either writes: only one claim may win.
    assert scheduler._claim(*due, utcnow()) is True
    assert scheduler._claim(*due, utcnow()) is False
    # A second replica ticking afterwards (lease expired) sees nothing due.
    with session() as s:
        s.get(Setting, scheduler.LEASE_KEY) and s.delete(s.get(Setting, scheduler.LEASE_KEY))
    monkeypatch.setattr(scheduler, "HOLDER", "replica-2")
    assert scheduler.tick() == []
    assert created == []


@pytest.mark.parametrize(("needle", "answer", "expected"), [
    ("9am-5pm", "We're open 9am to 5pm.", True),
    ("9am-5pm", "9 am through 5 pm", True),
    ("9am-5pm", "from 9 to 5 pm", True),
    ("9am-5pm", "9am-6pm", False),
    ("$100-$200", "between $100 to $200", True),
    ("2-3 business days", "2 to 3 business days", True),
    ("4.10%-4.25%", "4.10% - 4.26%", False),
])
def test_ranges_with_units_and_currency(needle, answer, expected):
    assert bool(_contains(answer, needle)) is expected


# ---------------------------------------------------------------- integration fixes after the web review

def test_cancel_while_finalizing_is_ignored(axl_env):
    from axlaunchpad.db import Run, session
    from axlaunchpad.orchestrator import cancel_run

    with session() as s:
        r = Run(suite_name="x", suite_yaml="suite: x", status="finalizing", target_origin="http://localhost:1")
        s.add(r)
        s.flush()
        rid = r.id
    cancel_run(rid, "tester")
    with session() as s:
        assert s.get(Run, rid).status == "finalizing"


def test_sensitive_fact_never_reaches_the_summary_task(axl_env):
    from axlaunchpad.redact import register_secret

    register_secret("000123456701")
    suite = parse_suite(
        "suite: s\ntarget: {base_url: 'http://localhost:1'}\nfacts: {acct: '000123456701'}\n"
        "scenarios:\n  - {id: t1, task: 'Read back account {{ facts.acct }}'}\n")
    sc = resolve_suite(suite).scenarios
    summ = summarise(1, "s", "http://localhost:1", sc, ["claude"], [], Gate())
    assert "000123456701" not in summ.model_dump_json()
    assert summ.gate.configured is False
