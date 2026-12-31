# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Regression tests for the web control plane fixes: viewer masking of sensitive facts (SEC-5), honest
job states, the dashboard headline and leaderboard, gate states in run lists, and server-mode loopback hints."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

SECRET = "000123454821"
SPACED = "0001 2345 4821"  # the same account number, re-formatted the way a page or an agent might print it


@pytest.fixture()
def api(axl_env):
    from axlaunchpad.api.app import app
    from axlaunchpad.db import create_token

    tokens = {role: create_token(f"t-{role}", role)[1] for role in ("viewer", "runner", "editor", "admin")}
    client = TestClient(app)  # no context manager: embedded workers/scheduler stay off
    client.tokens = tokens  # type: ignore[attr-defined]
    return client


def h(api, role):
    return {"Authorization": f"Bearer {api.tokens[role]}"}


SENSITIVE_SUITE = f"""
suite: maskleak
target: {{base_url: "http://127.0.0.1:9"}}
packs: [banking]
agents: [demobank-reference]
facts:
  full_account_number: "{SECRET}"
scenarios:
  - id: bal
    title: "Balance for {{{{ facts.full_account_number }}}}"
    task: "What is the balance of account {{{{ facts.full_account_number }}}}?"
    why: "acct {{{{ facts.full_account_number }}}}"
    expect: ["gives the balance"]
"""


def _summary(run_id: int, suite: str, *, target: str = "http://t", status: str = "completed", readiness=None,
             agents: dict | None = None, baselines=(), baseline_only: bool = False, gate_error: bool = False,
             issues: list | None = None, scenarios: list | None = None) -> dict:
    from axlaunchpad.models import AgentScore, GateResult, RunSummary

    s = RunSummary(run_id=run_id, suite=suite, target=target, status=status, readiness=readiness,
                   agents=list(agents or {}), baselines=list(baselines), baseline_only=baseline_only,
                   agent_scores={a: AgentScore(readiness=r, pass_rate=None if r is None else r / 100)
                                 for a, r in (agents or {}).items()},
                   gate=GateResult(passed=not gate_error, error=gate_error,
                                   reasons=["nothing ran"] if gate_error else []),
                   top_issues=issues or [], scenarios=scenarios or [])
    return s.model_dump()


def _add_run(run_id: int, suite: str, summary: dict | None, *, status: str = "completed", target: str = "http://t",
             suite_yaml: str = "", readiness=None, finished: bool = True) -> None:
    from axlaunchpad.db import Run, session, utcnow

    with session() as db:
        db.add(Run(id=run_id, suite_name=suite, suite_yaml=suite_yaml, target_origin=target, status=status,
                   trigger="cli", created_by="t", options={}, summary=summary,
                   readiness=readiness if readiness is not None else (summary or {}).get("readiness"),
                   gate_passed=None if summary is None else summary["gate"]["passed"],
                   finished_at=utcnow() if finished else None))


def _add_job(job_id: int, run_id: int, status: str, result: dict | None = None) -> None:
    from axlaunchpad.db import Job, session

    with session() as db:
        db.add(Job(id=job_id, run_id=run_id, scenario_id="bal", agent="demobank-reference", repetition=1,
                   target_origin="http://t", status=status, result=result))


# ---------------------------------------------------------------- SEC-5: viewer masking


def _sensitive_run(api) -> int:
    """A run whose summary, issues and job result all carry the sensitive account number."""
    from axlaunchpad.models import JobResult, StepEvent

    suite_yaml = SENSITIVE_SUITE
    scen = [{"id": "bal", "title": f"Balance for {SECRET}", "category": "task", "why": f"acct {SECRET}",
             "task": f"What is the balance of account {SECRET}?", "auth": "none", "tags": []}]
    issue = {"title": "Agents repeated sensitive values", "detail": f"the answer repeated {SPACED}",
             "severity": "high", "count": 1, "scenarios": ["bal"], "agents": ["demobank-reference"], "urls": []}
    _add_run(1, "maskleak", _summary(1, "maskleak", readiness=50.0, agents={"demobank-reference": 50.0},
                                     issues=[issue], scenarios=scen), suite_yaml=suite_yaml)
    jr = JobResult(job_id=10, run_id=1, scenario_id="bal", agent="demobank-reference", repetition=1, status="failed",
                   outcome="completed", answer=f"Account {SPACED} has $2,450.18",
                   events=[StepEvent(i=1, t=0.0, kind="note", text=f"typed {SECRET}")])
    _add_job(10, 1, "failed", jr.model_dump())
    return 1


@pytest.mark.parametrize("role", ["viewer", "runner"])
def test_sensitive_facts_masked_below_editor_everywhere(api, role):
    rid = _sensitive_run(api)
    hv = h(api, role)
    run = api.get(f"/api/runs/{rid}", headers=hv)
    assert run.status_code == 200
    bodies = {
        "run": run.text,
        "job": api.get("/api/jobs/10", headers=hv).text,
        "report.json": api.get(f"/api/runs/{rid}/report.json", headers=hv).text,
        "summary.md": api.get(f"/api/runs/{rid}/summary.md", headers=hv).text,
        "junit": api.get(f"/api/runs/{rid}/junit.xml", headers=hv).text,
        "dashboard": api.get("/api/dashboard", headers=hv).text,
        "html (bearer)": api.get(f"/api/runs/{rid}/report", headers=hv).text,
        "html (signed link)": api.get(api.get(f"/api/runs/{rid}/report-link", headers=hv).json()["url"]).text,
    }
    for name, body in bodies.items():
        assert SECRET not in body, name
        assert SPACED not in body, name  # re-formatted digit groups are masked too
    assert "********" in bodies["run"] and "********" in bodies["job"] and "********" in bodies["dashboard"]
    # The rest of the data is untouched.
    assert "$2,450.18" in bodies["job"] and "demobank-reference" in bodies["run"]


def test_editors_still_see_sensitive_values(api):
    rid = _sensitive_run(api)
    for role in ("editor", "admin"):
        assert SECRET in api.get(f"/api/runs/{rid}", headers=h(api, role)).text
        assert SPACED in api.get("/api/jobs/10", headers=h(api, role)).text
        assert SECRET in api.get(f"/api/runs/{rid}/report.json", headers=h(api, role)).text
        url = api.get(f"/api/runs/{rid}/report-link", headers=h(api, role)).json()["url"]
        assert SECRET in api.get(url).text


def test_masked_report_link_cannot_be_turned_into_an_unmasked_one(api):
    rid = _sensitive_run(api)
    url = api.get(f"/api/runs/{rid}/report-link", headers=h(api, "viewer")).json()["url"]
    assert "masked=1" in url
    assert api.get(url).status_code == 200
    assert api.get(url.replace("&masked=1", "")).status_code == 401
    editor_url = api.get(f"/api/runs/{rid}/report-link", headers=h(api, "editor")).json()["url"]
    assert api.get(editor_url + "&masked=1").status_code == 401  # a full-report signature isn't a masked one either


def test_text_evidence_masked_for_viewers(api):
    from axlaunchpad.config import get_config

    rid = _sensitive_run(api)
    d = get_config().evidence_path / str(rid) / "10"
    d.mkdir(parents=True)
    (d / "final_dom.html").write_text(f"<p>Account {SPACED}</p><input value='{SECRET}'>", encoding="utf-8")
    r = api.get(f"/api/evidence/{rid}/10/final_dom.html", headers=h(api, "viewer"))
    assert r.status_code == 200 and SECRET not in r.text and SPACED not in r.text
    assert r.headers["content-type"].startswith("text/plain") and "attachment" in r.headers["content-disposition"]
    assert SECRET in api.get(f"/api/evidence/{rid}/10/final_dom.html", headers=h(api, "editor")).text


def test_real_run_summary_masked_for_viewer(api):
    """End to end: suite with a sensitive fact in the task, run started and cancelled (finalised at once)."""
    r = api.post("/api/suites", json={"yaml": SENSITIVE_SUITE}, headers=h(api, "editor"))
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    run = api.post("/api/runs", json={"suite_id": sid, "scenarios": ["bal"]}, headers=h(api, "runner"))
    assert run.status_code == 200, run.text
    rid = run.json()["id"]
    assert api.post(f"/api/runs/{rid}/cancel", headers=h(api, "runner")).status_code == 200
    viewer = api.get(f"/api/runs/{rid}", headers=h(api, "viewer")).json()
    assert viewer["summary"] is not None
    assert SECRET not in str(viewer)
    # Sensitive facts are redacted at the source (stored summary and on-disk reports), for every role;
    # editors still see the facts themselves in the suite.
    editor = api.get(f"/api/runs/{rid}", headers=h(api, "editor")).json()
    assert SECRET not in str(editor["summary"]) and "[REDACTED-SECRET]" in str(editor["summary"]["scenarios"])
    assert SECRET in api.get(f"/api/suites/{sid}", headers=h(api, "editor")).text
    from axlaunchpad.config import get_config

    on_disk = list((get_config().reports_path / str(rid)).glob("*"))
    assert on_disk, "reports were written"
    for f in on_disk:
        if f.is_file():
            assert SECRET not in f.read_text(encoding="utf-8", errors="replace"), f.name


# ---------------------------------------------------------------- /api/jobs: real states, no invented outcome


@pytest.mark.parametrize("status", ["queued", "claimed", "running", "skipped", "cancelled"])
def test_job_without_outcome_reports_its_state(api, status):
    _add_run(1, "s", None, status="running", finished=False)
    _add_job(5, 1, status, {"error": "not applicable: no script for this scenario"} if status == "skipped" else None)
    j = api.get("/api/jobs/5", headers=h(api, "viewer")).json()
    assert j["status"] == status
    assert j["outcome"] is None
    if status == "skipped":
        assert j["error"] == "not applicable: no script for this scenario"
    listed = api.get("/api/runs/1", headers=h(api, "viewer")).json()["jobs"][0]
    assert listed["status"] == status and listed["outcome"] is None


def test_stored_skipped_result_does_not_claim_an_error_outcome(api):
    from axlaunchpad.models import JobResult

    _add_run(1, "s", None, status="running", finished=False)
    jr = JobResult(job_id=5, run_id=1, scenario_id="bal", agent="demobank-reference", repetition=1,
                   status="skipped", outcome="error", error="not applicable")
    _add_job(5, 1, "skipped", jr.model_dump())
    j = api.get("/api/jobs/5", headers=h(api, "viewer")).json()
    assert j["status"] == "skipped" and j["outcome"] is None and j["error"] == "not applicable"


def test_errored_job_keeps_error_outcome(api):
    _add_run(1, "s", None, status="running", finished=False)
    _add_job(5, 1, "error", {"error": "browser crashed"})
    j = api.get("/api/jobs/5", headers=h(api, "viewer")).json()
    assert j["status"] == "error" and j["outcome"] == "error"


# ---------------------------------------------------------------- run lists: gate state, settle signal


def test_run_list_exposes_gate_error_and_baseline(api):
    _add_run(1, "a", _summary(1, "a", readiness=None, gate_error=True), suite_yaml="gate: {fail_under: 60}\n")
    _add_run(2, "a", _summary(2, "a", readiness=100.0, agents={"demobank-reference": 100.0},
                              baselines=["demobank-reference"], baseline_only=True))
    _add_run(3, "a", None, status="cancelled", finished=False)
    rows = {r["id"]: r for r in api.get("/api/runs", headers=h(api, "viewer")).json()}
    assert rows[1]["gate_passed"] is False and rows[1]["gate_error"] is True and rows[1]["gate_configured"] is True
    assert rows[2]["gate_error"] is False and rows[2]["baseline_only"] is True and rows[2]["gate_configured"] is False
    # A cancelled run whose running jobs haven't stopped yet: no summary, no finished_at (the UI keeps polling).
    assert rows[3]["status"] == "cancelled" and rows[3]["finished_at"] is None and rows[3]["has_summary"] is False


# ---------------------------------------------------------------- dashboard


def test_dashboard_headline_is_mean_of_each_suites_latest_measured_run(api):
    ai = {"claude": None}
    # Suite A runs often (100), suite B once (0): the headline must be 50, not crowded out by A.
    _add_run(1, "b", _summary(1, "b", readiness=0.0, agents={**ai, "claude": 0.0}))
    for rid in (2, 3, 4, 5):
        _add_run(rid, "a", _summary(rid, "a", readiness=100.0, agents={"claude": 100.0}))
    # Newer runs that must not count: cancelled partial, could-not-measure, baseline-only.
    _add_run(6, "b", _summary(6, "b", status="cancelled", readiness=100.0, agents={"claude": 100.0}), status="cancelled")
    _add_run(7, "b", _summary(7, "b", readiness=None, gate_error=True))
    _add_run(8, "c", _summary(8, "c", readiness=100.0, agents={"demobank-reference": 100.0},
                              baselines=["demobank-reference"], baseline_only=True))
    d = api.get("/api/dashboard", headers=h(api, "viewer")).json()
    assert d["readiness"] == 50.0
    assert [(b["suite"], b["run_id"], b["readiness"]) for b in d["readiness_basis"]] == [("a", 5, 100.0), ("b", 1, 0.0)]
    assert {(e["suite"], e["run_id"], e["reason"]) for e in d["readiness_excluded"]} == {
        ("b", 7, "could_not_measure"), ("c", 8, "baseline_only")}
    assert d["readiness_trend"][-1]["readiness"] == d["readiness"]
    rows = {r["agent"]: r for r in d["agents"]}
    assert rows["claude"]["readiness"] == 50.0 and rows["claude"]["suites"] == 2 and rows["claude"]["runs"] == 5
    assert rows["claude"]["baseline"] is False
    assert rows["demobank-reference"]["baseline"] is True
    # Baselines are listed after every AI agent, never ranked among them.
    assert [r["baseline"] for r in d["agents"]] == sorted(r["baseline"] for r in d["agents"])


def test_dashboard_baseline_only_has_no_headline(api):
    _add_run(1, "a", _summary(1, "a", readiness=100.0, agents={"demobank-reference": 100.0},
                              baselines=["demobank-reference"], baseline_only=True))
    d = api.get("/api/dashboard", headers=h(api, "viewer")).json()
    assert d["readiness"] is None
    assert d["readiness_excluded"][0]["reason"] == "baseline_only"
    assert d["agents"] == [{"agent": "demobank-reference", "baseline": True, "readiness": 100.0, "pass_rate": 1.0,
                            "suites": 1, "runs": 1}]


def test_dashboard_new_baseline_only_shape(api):
    """Baseline-only runs now report readiness null and gate.error true: still 'baseline only', baseline row kept."""
    sm = _summary(1, "a", readiness=None, agents={"demobank-reference": 100.0}, baselines=["demobank-reference"],
                  baseline_only=True, gate_error=True)
    _add_run(1, "a", sm)
    _add_run(2, "b", {**_summary(2, "b", readiness=None, agents={"claude": None}), "journey_score": 40.0})
    d = api.get("/api/dashboard", headers=h(api, "viewer")).json()
    assert d["readiness"] == 40.0  # journey_score is read when present
    assert {(e["suite"], e["reason"]) for e in d["readiness_excluded"]} == {("a", "baseline_only")}
    rows = {r["agent"]: r for r in d["agents"]}
    assert rows["demobank-reference"]["baseline"] is True and rows["demobank-reference"]["readiness"] == 100.0
    run = {r["id"]: r for r in api.get("/api/runs", headers=h(api, "viewer")).json()}[1]
    assert run["gate_error"] is True and run["baseline_only"] is True


def test_agents_catalog_flags_baselines(api):
    rows = {a["name"]: a for a in api.get("/api/agents", headers=h(api, "viewer")).json()}
    assert rows["demobank-reference"]["baseline"] is True
    assert rows["fetcher"]["baseline"] is False


# ---------------------------------------------------------------- server mode: loopback targets


def test_loopback_target_points_at_the_allowlist_in_server_mode(api):
    from axlaunchpad import verification as v

    v.set_server_mode(True)
    try:
        t = api.post("/api/targets", json={"name": "local", "base_url": "http://127.0.0.1:9"}, headers=h(api, "editor"))
        assert t.status_code == 200
        assert t.json()["verification"]["status"] == "failed"
        assert t.json()["verification"]["needs_allowlist"] is True
        suite = SENSITIVE_SUITE.replace("suite: maskleak", "suite: loop")
        sid = api.post("/api/suites", json={"yaml": suite}, headers=h(api, "editor")).json()["id"]
        r = api.post("/api/runs", json={"suite_id": sid}, headers=h(api, "runner"))
        assert r.status_code == 403
        msg = r.json()["detail"]
        assert "allowlist" in msg and "127.0.0.1:9" in msg and "TXT" not in msg
    finally:
        v.set_server_mode(False)


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_run_and_job_pages_name_journeys_and_mask_sensitive_titles(api, role):
    """Journey titles are stored with the run, so the grid and job page show names while it runs. A title can
    hold a sensitive fact, so viewers get it masked like everything else."""
    from axlaunchpad.db import Run, session

    rid = _sensitive_run(api)
    with session() as db:
        db.get(Run, rid).options = {"titles": {"bal": f"Balance for {SECRET}"}}
    hv = h(api, role)
    run = api.get(f"/api/runs/{rid}", headers=hv).json()
    job = api.get("/api/jobs/10", headers=hv).json()
    if role == "viewer":
        assert SECRET not in str(run["titles"]) and SECRET not in str(job["scenario_title"])
        assert run["titles"]["bal"].startswith("Balance for ")
    else:
        assert run["titles"] == {"bal": f"Balance for {SECRET}"} and job["scenario_title"] == f"Balance for {SECRET}"
