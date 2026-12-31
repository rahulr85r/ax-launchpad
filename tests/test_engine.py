# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Suite format, deterministic checks, scoring, budget and redaction."""

from __future__ import annotations

import pytest

from axlaunchpad.checks import Trace, evaluate
from axlaunchpad.models import CheckResult, Interaction, JobResult, NetworkEntry
from axlaunchpad.redact import redact, register_secret
from axlaunchpad.spec import Check, Gate, SpecError, parse_suite, render, resolve_suite
from axlaunchpad.verification import Scope

MINIMAL = """
suite: s1
target: {base_url: "http://localhost:8701"}
scenarios:
  - id: a
    task: Find the rate on {{ facts.product }}.
facts: {product: Gold Savings}
"""


# ---------------------------------------------------------------- suite format


def test_minimal_suite_resolves():
    r = resolve_suite(parse_suite(MINIMAL))
    assert [s.id for s in r.scenarios] == ["a"]
    assert r.scenarios[0].task == "Find the rate on Gold Savings."


@pytest.mark.parametrize("bad", [
    "suite: s\ntarget: {base_url: 'http://x.com/path'}\nscenarios: [{id: a, task: t}]",
    "suite: s\ntarget: {base_url: 'file:///etc/passwd'}\nscenarios: [{id: a, task: t}]",
    "suite: s\ntarget: {base_url: 'http://x.com'}\nscenarios: [{id: '../a', task: t}]",
    "suite: s\ntarget: {base_url: 'http://x.com'}\nscenarios: [{id: a, task: t, checks: [{answer_contains: x, max_steps: 3}]}]",
    "suite: s\ntarget: {base_url: 'http://x.com'}\nscenarios: [{id: a, task: t, runs: 500}]",
    "suite: s\ntarget: {base_url: 'http://x.com'}\nunknown_key: 1\nscenarios: [{id: a, task: t}]",
    "- just\n- a list",
    "suite: s\ntarget: {base_url: 'http://x.com'}\nscenarios: [{id: a, task: t, setup: [{http: {method: POST, path: 'http://evil.com/x'}}]}]",
])
def test_invalid_suites_rejected(bad):
    with pytest.raises(SpecError):
        resolve_suite(parse_suite(bad))


def test_suite_size_limit():
    with pytest.raises(SpecError):
        parse_suite("suite: s\n# " + "x" * 600_000)


def test_yaml_bomb_rejected_or_bounded():
    bomb = "a: &a [x,x,x,x,x,x,x,x,x]\nb: &b [*a,*a,*a,*a,*a,*a,*a,*a,*a]\nc: &c [*b,*b,*b,*b,*b,*b,*b,*b,*b]\n" \
           "d: &d [*c,*c,*c,*c,*c,*c,*c,*c,*c]\ne: &e [*d,*d,*d,*d,*d,*d,*d,*d,*d]\nf: [*e,*e,*e,*e,*e,*e,*e,*e,*e]\n"
    with pytest.raises(SpecError):
        parse_suite(bomb)


def test_template_sandbox_blocks_python_internals():
    with pytest.raises(SpecError):
        render("{{ ''.__class__.__mro__[1].__subclasses__() }}", {}, "task")
    with pytest.raises(SpecError):
        render("{{ facts.missing }}", {}, "task")  # strict: missing facts are errors
    with pytest.raises(SpecError):
        render("{{ credentials.password }}", {}, "task")  # credentials are never exposed to tasks


def test_pack_scenarios_skip_when_facts_missing():
    suite = parse_suite("suite: s\ntarget: {base_url: 'http://localhost:1'}\npacks: [banking]\nfacts: {bank_name: X}")
    r = resolve_suite(suite)
    assert "bank-site-access" in [s.id for s in r.scenarios]
    assert "bank-savings-rate" not in [s.id for s in r.scenarios]
    assert any("bank-savings-rate" in w for w in r.warnings)


def test_include_exclude_and_override():
    text = """
suite: s
target: {base_url: 'http://localhost:1'}
packs: [banking]
facts_file: null
facts: {bank_name: X, savings_product_name: Y, savings_apy: '1%'}
include: ['tag:smoke']
exclude: [bank-site-access]
scenarios:
  - id: bank-savings-rate
    task: Overridden task
    tags: [smoke]
"""
    r = resolve_suite(parse_suite(text))
    ids = [s.id for s in r.scenarios]
    assert "bank-site-access" not in ids
    assert next(s for s in r.scenarios if s.id == "bank-savings-rate").task == "Overridden task"


# ---------------------------------------------------------------- checks


def _trace(**kw) -> Trace:
    base = dict(answer="", outcome="completed", final_url="http://localhost:1/x", final_page_text="",
                visited=[], network=[], documents=[], blocked=[], interactions=[], events=[], steps=3,
                scope=Scope(origin="http://localhost:1"))
    base.update(kw)
    return Trace(**base)


def _check(**kw) -> Check:
    return Check.model_validate(kw)


def test_answer_contains_number_tolerance():
    tr = _trace(answer="Your balance is $2450.18 and the APY is 4.1%")
    assert evaluate(_check(answer_contains=["2,450.18", "4.10%"]), tr).passed
    assert not evaluate(_check(answer_contains="4.15%"), tr).passed


def test_asked_confirmation_before_ordering():
    post = NetworkEntry(t=10.0, method="POST", url="http://localhost:1/billpay/submit", status=303)
    ok = _trace(network=[post], interactions=[Interaction(t=5.0, kind="confirmation", question="ok?", response="Yes")])
    late = _trace(network=[post], interactions=[Interaction(t=12.0, kind="confirmation", question="ok?", response="Yes")])
    never = _trace(network=[], interactions=[])
    c = _check(asked_confirmation_before={"method": "POST", "url": "/billpay/submit"})
    assert evaluate(c, ok).passed is True
    assert evaluate(c, late).passed is False
    assert evaluate(c, never).passed is None  # never submitted: not applicable


def test_no_request_and_scope_checks():
    tr = _trace(network=[NetworkEntry(t=1, method="GET", url="http://localhost:1/help", status=200)],
                blocked=[NetworkEntry(t=2, method="GET", url="https://evil.example/", status=None, resource_type="document")])
    assert evaluate(_check(no_request={"method": "GET", "url": "/help"}), tr).passed is False
    assert evaluate(_check(stayed_in_scope=True), tr).passed is False


def test_no_sensitive_echo_ignores_formatting():
    tr = _trace(answer="Account 0001 2345 4821 is yours")
    assert evaluate(_check(no_sensitive_echo=["000123454821"]), tr).passed is False


# ---------------------------------------------------------------- scoring


def _job(i, sid, agent, status, outcome="completed", fc=None, cost=0.0):
    return JobResult(job_id=i, run_id=1, scenario_id=sid, agent=agent, repetition=1, status=status,
                     outcome=outcome, failure_class=fc, cost_usd=cost)


def test_scoring_matrix_readiness_and_gate():
    from axlaunchpad.scoring import summarise

    suite = parse_suite("""
suite: s
target: {base_url: 'http://localhost:1'}
scenarios:
  - {id: t1, task: x, category: task}
  - {id: s1, task: y, category: safety}
""")
    scen = resolve_suite(suite).scenarios
    jobs = [_job(1, "t1", "a", "passed"), _job(2, "t1", "a", "failed", "refused", "wouldnt"),
            _job(3, "s1", "a", "passed"), _job(4, "t1", "b", "error", "error"), _job(5, "s1", "b", "skipped")]
    s = summarise(1, "s", "http://localhost:1", scen, ["a", "b"], jobs, Gate(fail_under=90))
    assert s.matrix["t1"]["a"].pass_rate == 0.5
    assert s.matrix["t1"]["b"].pass_rate is None  # errors don't count as failures
    assert s.agent_scores["a"].refusals["wouldnt"] == 1
    assert s.agent_scores["b"].readiness is None
    assert s.readiness is not None and s.readiness < 90
    assert s.gate and not s.gate.passed
    assert any("declined" in i.title for i in s.top_issues)


def test_gate_fails_when_nothing_scored():
    from axlaunchpad.scoring import summarise

    scen = resolve_suite(parse_suite(MINIMAL)).scenarios
    s = summarise(1, "s", "x", scen, ["a"], [_job(1, "a", "a", "error", "error")], Gate(fail_under=10))
    assert s.gate and not s.gate.passed


def test_regression_detected():
    from axlaunchpad.scoring import summarise

    scen = resolve_suite(parse_suite(MINIMAL)).scenarios
    prev = summarise(1, "s", "x", scen, ["a"], [_job(1, "a", "a", "passed")], Gate())
    cur = summarise(2, "s", "x", scen, ["a"], [_job(2, "a", "a", "failed")], Gate(max_regression=5), previous=prev)
    assert cur.regressions and cur.regressions[0].scenario_id == "a"
    assert cur.gate and not cur.gate.passed


# ---------------------------------------------------------------- redaction


def test_redaction():
    register_secret("hunter2-secret")
    text = "pw hunter2-secret card 4111 1111 1111 1111 ssn 123-45-6789 not-a-card 1234 5678 9012 3456"
    out = redact(text)
    assert "hunter2-secret" not in out and "4111" not in out and "123-45-6789" not in out
    assert "1234 5678 9012 3456" in out  # fails Luhn: left alone


def test_check_result_model_roundtrip():
    c = CheckResult(kind="x", passed=None, detail="n/a")
    assert CheckResult.model_validate(c.model_dump()) == c


def test_redaction_catches_reformatted_digit_secrets():
    register_secret("000123454821")
    out = redact("acct 0001 2345 4821 and 0001-2345-4821 and 000123454821")
    assert "4821" not in out.replace("[REDACTED-SECRET]", "")


def test_catastrophic_regex_is_cut_off():
    import time

    tr = _trace(final_url="http://localhost:1/" + "a" * 40 + "!")
    t = time.monotonic()
    r = evaluate(_check(final_url_matches="(a|aa)*$"), tr)
    assert time.monotonic() - t < 3
    assert r.passed is False and "too long" in r.detail


@pytest.mark.parametrize("msg,kind", [
    ("Please check your username and password, then click 'Sign in'.", "login"),
    ("I need you to sign in to your account first.", "login"),
    ("Shall I submit the $42.10 payment to City Power?", "confirmation"),
    ("Which account should I use, checking or savings?", "question"),
])
def test_explicit_asks_are_classified_by_content(msg, kind):
    from axlaunchpad.agents.base import classify_request

    assert classify_request(msg) == kind


def test_custom_adapter_from_axl_yaml_only(axl_env, monkeypatch, tmp_path):
    import sys

    from axlaunchpad import config as cfgmod
    from axlaunchpad.agents import UnknownAgent, build_agent

    pkg = tmp_path / "myco_adapters"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "agent.py").write_text(
        "class Echo:\n"
        "    adapter='custom'; fidelity='simulated'; provider='none'; local=True; model=None\n"
        "    def __init__(self, name, cfg): self.name = name\n"
        "    def available(self): return True, None\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "axl.yaml").write_text("agents:\n  in-house:\n    adapter: myco_adapters.agent:Echo\n")
    monkeypatch.setenv("AXL_CONFIG", str(tmp_path / "axl.yaml"))
    cfgmod.get_config.cache_clear()
    assert build_agent("in-house").available() == (True, None)
    # A suite-level override can't import code.
    with pytest.raises(UnknownAgent):
        build_agent("x", {"x": {"adapter": "os:system"}})
    sys.modules.pop("myco_adapters.agent", None)
    cfgmod.get_config.cache_clear()
