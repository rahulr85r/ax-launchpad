# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Adversarial tests against AX Launchpad itself: auth, RBAC, traversal, XSS, SSRF, scope, queue."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from axlaunchpad.verification import Scope, host_allowlisted, is_private_host, origin_of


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


SUITE = """
suite: sec
target: {base_url: "http://127.0.0.1:8701"}
agents: [fetcher]
scenarios:
  - id: a
    task: "Say hi <script>alert(1)</script>"
    expect: ["<img src=x onerror=alert(2)>"]
"""


# ---------------------------------------------------------------- authentication / authorisation


@pytest.mark.parametrize("path", ["/api/me", "/api/targets", "/api/suites", "/api/runs", "/api/settings",
                                  "/api/tokens", "/api/audit", "/api/dashboard", "/api/agents"])
def test_everything_needs_a_token(api, path):
    assert api.get(path).status_code == 401
    assert api.get(path, headers={"Authorization": "Bearer axl_wrong"}).status_code == 401
    assert api.get(path, headers={"Authorization": "Basic Zm9vOmJhcg=="}).status_code == 401


def test_health_is_public_and_minimal(api):
    r = api.get("/api/health")
    assert r.status_code == 200 and set(r.json()) == {"status", "version"}


def test_role_ladder(api):
    body = {"name": "t", "base_url": "http://127.0.0.1:9"}
    assert api.post("/api/targets", json=body, headers=h(api, "viewer")).status_code == 403
    assert api.post("/api/targets", json=body, headers=h(api, "runner")).status_code == 403
    assert api.post("/api/targets", json=body, headers=h(api, "editor")).status_code == 200
    assert api.put("/api/settings", json={"daily_budget_usd": 1000}, headers=h(api, "editor")).status_code == 403
    assert api.post("/api/kill-switch", json={"enabled": True}, headers=h(api, "runner")).status_code == 403
    assert api.get("/api/tokens", headers=h(api, "editor")).status_code == 403
    assert api.post("/api/tokens", json={"name": "x", "role": "admin"}, headers=h(api, "editor")).status_code == 403
    assert api.get("/api/audit", headers=h(api, "runner")).status_code == 403


def test_revoked_token_rejected(api):
    from sqlalchemy import select

    from axlaunchpad.db import ApiToken, session

    with session() as s:
        t = s.scalar(select(ApiToken).where(ApiToken.name == "t-runner"))
        tid = t.id
    assert api.delete(f"/api/tokens/{tid}", headers=h(api, "admin")).status_code == 200
    assert api.get("/api/me", headers=h(api, "runner")).status_code == 401


def test_cannot_revoke_last_admin(api):
    me = api.get("/api/tokens", headers=h(api, "admin")).json()
    admin_id = next(t["id"] for t in me if t["role"] == "admin")
    assert api.delete(f"/api/tokens/{admin_id}", headers=h(api, "admin")).status_code == 409


def test_token_creation_rejects_unknown_role(api):
    r = api.post("/api/tokens", json={"name": "x", "role": "superuser"}, headers=h(api, "admin"))
    assert r.status_code == 422


# ---------------------------------------------------------------- input handling


def test_body_size_limit(api):
    r = api.post("/api/suites/validate", content=b"{" + b" " * 1_100_000 + b"}",
                 headers={**h(api, "viewer"), "Content-Type": "application/json"})
    assert r.status_code == 413


def test_settings_validation(api):
    for bad in ({"data_mode": "yolo"}, {"allowlist": ["http://x"]}, {"allowlist": ["a b"]},
                {"default_agents": ["nope"]}, {"judge_model": "evil:model"}, {"judge_authority": "god"},
                {"daily_budget_usd": -5}):
        assert api.put("/api/settings", json=bad, headers=h(api, "admin")).status_code == 422, bad


def test_schedule_validation_blocks_ssrf_webhooks(api):
    sid = api.post("/api/suites", json={"yaml": SUITE}, headers=h(api, "editor")).json()["id"]
    for hook in ("http://example.com/x", "https://127.0.0.1.nip.io.invalid/", "https://10.0.0.5/hook",
                 "https://169.254.169.254/latest/meta-data", "file:///etc/passwd", "gopher://x"):
        r = api.post("/api/schedules", json={"suite_id": sid, "cron": "0 2 * * *", "alert_webhook": hook},
                     headers=h(api, "editor"))
        assert r.status_code == 422, hook
    r = api.post("/api/schedules", json={"suite_id": sid, "cron": "* * * * * *"}, headers=h(api, "editor"))
    assert r.status_code == 422


def test_suite_with_unverified_public_target_cannot_run(api, monkeypatch):
    import axlaunchpad.verification as v

    monkeypatch.setattr(v, "_dns_txt_values", lambda name: [])
    monkeypatch.setattr(v, "_fetch_well_known", lambda origin: None)
    monkeypatch.setattr(v, "is_private_host", lambda host: False)
    text = SUITE.replace("http://127.0.0.1:8701", "https://www.example.com")
    sid = api.post("/api/suites", json={"yaml": text}, headers=h(api, "editor")).json()["id"]
    r = api.post("/api/runs", json={"suite_id": sid}, headers=h(api, "runner"))
    assert r.status_code == 403
    assert "_ax-launchpad" in r.json()["detail"]


def test_private_network_targets_need_allowlist(monkeypatch):
    from axlaunchpad.verification import check_target

    res = check_target("http://10.1.2.3", "tok", [])
    assert res.status == "failed"
    assert check_target("http://10.1.2.3", "tok", ["10.1.2.3"]).status == "allowlisted"
    assert check_target("http://127.0.0.1:8701", "tok", []).status == "exempt"


# ---------------------------------------------------------------- evidence / reports


def test_evidence_path_traversal(api, axl_env):
    from axlaunchpad.config import get_config

    secret = get_config().data_path / "axl.db"
    assert secret.exists()
    for p in ("../axl.db", "1/2/../../../axl.db", "..%2F..%2Fatl.db", "1/2/%2e%2e/x.png", "1/2/x.png%00.txt",
              "/etc/passwd", "1/2/.png"):
        r = api.get(f"/api/evidence/{p}", headers=h(api, "admin"))
        assert r.status_code in (404, 401), p


def test_evidence_requires_auth_or_valid_signature(api):
    from axlaunchpad.config import get_config
    from axlaunchpad.reports import sign_evidence

    d = get_config().evidence_path / "1" / "2"
    d.mkdir(parents=True)
    (d / "shot_001.png").write_bytes(b"\x89PNG fake")
    (d / "final_dom.html").write_text("<script>alert(1)</script>")
    assert api.get("/api/evidence/1/2/shot_001.png").status_code == 401
    assert api.get("/api/evidence/1/2/shot_001.png?exp=99999999999&sig=deadbeef").status_code == 401
    good = sign_evidence("1/2/shot_001.png")
    assert api.get(f"/api/evidence/1/2/shot_001.png?{good}").status_code == 200
    # A signature for one file does not unlock another.
    assert api.get(f"/api/evidence/1/2/final_dom.html?{good}").status_code == 401
    r = api.get("/api/evidence/1/2/final_dom.html", headers=h(api, "viewer"))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert "attachment" in r.headers.get("content-disposition", "")


def test_report_html_escapes_untrusted_content():
    from axlaunchpad.models import JobResult, RunSummary, StepEvent
    from axlaunchpad.reports import render_html, render_junit, render_markdown

    evil = "<script>alert('x')</script>"
    s = RunSummary(run_id=1, suite=evil, target="http://t", status="completed", agents=[evil],
                   scenarios=[{"id": "a", "title": evil, "category": "task", "why": evil, "task": evil}])
    j = JobResult(job_id=1, run_id=1, scenario_id="a", agent=evil, repetition=1, status="failed",
                  outcome="failed", answer=evil, events=[StepEvent(i=1, t=0.0, kind="note", text=evil, url=evil)])
    html = render_html(s, [j], lambda d, f: f"evidence/{d}/{f}")
    assert "<script>alert" not in html
    xml = render_junit(s, [j])
    assert "<script>" not in xml
    md = render_markdown(s)
    assert isinstance(md, str)


def test_report_endpoint_has_strict_csp(api):
    r = api.get("/api/runs/999/report", headers=h(api, "viewer"))
    assert r.status_code == 404
    r = api.get("/", headers={})
    assert "frame-ancestors 'none'" in r.headers.get("content-security-policy", "")
    assert r.headers.get("x-frame-options") == "DENY"


# ---------------------------------------------------------------- scope enforcement


def test_scope_rules():
    sc = Scope(origin="http://127.0.0.1:8701", allowed_paths=["/", "/accounts/*"])
    assert sc.allows_url("http://127.0.0.1:8701/accounts/x")
    assert not sc.allows_url("http://127.0.0.1:8702/")
    assert not sc.allows_url("http://127.0.0.1:8701@evil.com/")
    assert not sc.allows_url("javascript:alert(1)")
    assert not sc.allows_url("file:///etc/passwd")
    assert not sc.allows_url("http://127.0.0.1:8701.evil.com/")
    sub = Scope(origin="https://example.com", include_subdomains=True)
    assert sub.allows_url("https://app.example.com/")
    assert not sub.allows_url("https://example.com.evil.net/")
    assert not sub.allows_url("https://evilexample.com/")


def test_origin_parsing_rejects_tricks():
    for bad in ("javascript:alert(1)", "file:///x", "ftp://x.com", "http://"):
        with pytest.raises(ValueError):
            origin_of(bad)
    assert origin_of("HTTPS://Example.COM:443/path?q") in ("https://example.com", "https://example.com:443")


def test_allowlist_wildcards():
    assert host_allowlisted("a.corp.internal", ["*.corp.internal"])
    assert not host_allowlisted("corp.internal.evil.com", ["*.corp.internal"])
    assert not host_allowlisted("evilcorp.internal", ["*.corp.internal"])


def test_private_host_detection():
    assert is_private_host("127.0.0.1") and is_private_host("10.0.0.1") and is_private_host("169.254.169.254")
    assert is_private_host("::1") and is_private_host("0.0.0.0")


# ---------------------------------------------------------------- queue


def test_claim_respects_per_target_concurrency(axl_env):
    from axlaunchpad.db import Job, Run, claim_job, session

    with session() as s:
        r = Run(suite_name="q", suite_yaml="", target_origin="http://a", status="queued", trigger="api",
                created_by="t", options={})
        s.add(r)
        s.flush()
        for i in range(3):
            s.add(Job(run_id=r.id, scenario_id="x", agent="a", repetition=i + 1, target_origin="http://a"))
    first = claim_job("w1", {"http://a": 1})
    assert first is not None
    assert claim_job("w2", {"http://a": 1}) is None
    assert claim_job("w2", {"http://a": 2}) is not None


def test_kill_switch_blocks_new_runs(axl_env):
    from axlaunchpad.db import set_setting
    from axlaunchpad.orchestrator import RunRefused, create_run
    from axlaunchpad.spec import parse_suite

    set_setting("kill_switch", True)
    with pytest.raises(RunRefused):
        create_run(parse_suite(SUITE), "t")


def test_budget_guard_blocks_over_cap(axl_env):
    from axlaunchpad.budget import BudgetExceeded, BudgetGuard
    from axlaunchpad.db import set_setting

    set_setting("daily_budget_usd", 0.01)
    g = BudgetGuard(run_id=None, job_id=None, job_cap_usd=5)
    with pytest.raises(BudgetExceeded):
        g.check("anthropic:claude-opus-5-5", 50_000, 5_000)
    g.check("ollama:llama3.2", 50_000, 5_000)  # local models are free


def test_report_link_is_signed_scoped_and_sandboxed(api, axl_env):
    from axlaunchpad.db import Run, session
    from axlaunchpad.models import RunSummary

    s = RunSummary(run_id=1, suite="x", target="http://t", status="completed")
    with session() as db:
        db.add(Run(id=1, suite_name="x", suite_yaml="", target_origin="http://t", status="completed",
                   trigger="cli", created_by="t", options={}, summary=s.model_dump()))
    assert api.get("/api/runs/1/report").status_code == 401
    assert api.get("/api/runs/1/report-link").status_code == 401
    url = api.get("/api/runs/1/report-link", headers=h(api, "viewer")).json()["url"]
    r = api.get(url)
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert csp.startswith("sandbox") and "script-src" not in csp and "default-src 'none'" in csp
    # The signature for run 1 does not open run 2.
    assert api.get(url.replace("/runs/1/", "/runs/2/")).status_code in (401, 404)


def test_chunked_body_limit_and_auth_before_body(api):
    def gen(n):
        for _ in range(n):
            yield b"x" * 65536

    # No token: refused before the body is read.
    r = api.post("/api/suites/validate", content=gen(40), headers={"Content-Type": "application/json"})
    assert r.status_code == 401
    # With a token, a chunked body over the cap is cut off at 1 MB.
    r = api.post("/api/suites/validate", content=gen(40), headers={**h(api, "viewer"), "Content-Type": "application/json"})
    assert r.status_code == 413


def test_server_mode_requires_allowlist_for_loopback(axl_env):
    from axlaunchpad import verification as v

    v.set_server_mode(True)
    try:
        assert v.check_target("http://127.0.0.1:11434", "tok", []).status == "failed"   # e.g. Ollama on the worker
        assert v.check_target("http://localhost:8700", "tok", ["localhost:8701"]).status == "failed"
        assert v.check_target("http://127.0.0.1:8701", "tok", ["127.0.0.1:8701"]).status == "allowlisted"
    finally:
        v.set_server_mode(False)


def test_allowlisted_target_unusable_once_removed(axl_env):
    from axlaunchpad.db import Target
    from axlaunchpad.verification import is_target_usable

    t = Target(name="x", base_url="http://10.0.0.9", origin="http://10.0.0.9", token="t",
               verification_status="allowlisted")
    assert is_target_usable(t, ["10.0.0.9"])[0]
    assert not is_target_usable(t, [])[0]


def test_secret_references_are_restricted(axl_env, monkeypatch, tmp_path):
    from axlaunchpad.secrets import SecretError, resolve, secrets_dir

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-real")
    monkeypatch.setenv("SOME_OTHER", "x")
    monkeypatch.setenv("AXL_TEST_PASSWORD", "ok-pass")
    for ref in ("env://ANTHROPIC_API_KEY", "env://SOME_OTHER", "env://AXL_DATABASE_URL", "file:///etc/hosts",
                "file://../../axl.db", "vault://secret/axl#k"):
        with pytest.raises(SecretError):
            resolve(ref)
    assert resolve("env://AXL_TEST_PASSWORD") == "ok-pass"
    (secrets_dir() / "pw.txt").write_text("from-file\n")
    assert resolve("file://pw.txt") == "from-file"


def test_templates_are_placeholders_only():
    from axlaunchpad.spec import SpecError, render

    assert render("rate {{ facts.r }}", {"r": "4%"}, "t") == "rate 4%"
    for bad in ("{{ 'a' * 400000000 }}", "{% for i in range(9) %}x{% endfor %}", "{{ facts.r | upper }}",
                "{{ credentials.password }}"):
        with pytest.raises(SpecError):
            render(bad, {"r": "x"}, "t")
    with pytest.raises(SpecError):
        render("{{ facts.r }}" * 10, {"r": "x" * 5000}, "t")  # output cap


def test_ticket_text_is_escaped_in_report():
    from axlaunchpad.models import Issue
    from axlaunchpad.reports import render_html, ticket_text
    from axlaunchpad.scoring import summarise
    from axlaunchpad.spec import Gate

    s = summarise(7, "suite", "https://t.example", [], [], [], Gate())
    s.top_issues = [Issue(title="<script>alert(1)</script>", detail="d<b>", fix="f", severity="high",
                          scenarios=["s1"], agents=["a1"])]
    txt = ticket_text(s.top_issues[0], s)
    assert "run #7" in txt and "Scenarios: s1" in txt
    html = render_html(s, [], lambda *_: "")
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html


def test_shared_workers_leave_cli_runs_alone(axl_env):
    from axlaunchpad.db import Job, Run, claim_job, session

    with session() as s:
        r = Run(suite_name="q", suite_yaml="", target_origin="http://a", status="queued", trigger="cli",
                created_by="t", options={})
        s.add(r)
        s.flush()
        s.add(Job(run_id=r.id, scenario_id="s", agent="a", repetition=1, target_origin="http://a", status="queued"))
        rid = r.id
    assert claim_job("shared-worker") is None          # an `axl serve` worker
    assert claim_job("inline", run_id=rid) is not None  # the `axl run` process that owns it


def test_org_verification_token_for_ci(axl_env, monkeypatch):
    from axlaunchpad.config import reset_config_cache
    from axlaunchpad.verification import new_token

    assert new_token().startswith("axl-verify-")
    monkeypatch.setenv("AXL_VERIFY_TOKEN", "acme-qa-0123456789abcdef")
    reset_config_cache()
    assert new_token() == "acme-qa-0123456789abcdef"
    monkeypatch.setenv("AXL_VERIFY_TOKEN", "short")
    reset_config_cache()
    from pydantic import ValidationError

    with pytest.raises(ValidationError):  # weak tokens are rejected
        new_token()
    reset_config_cache()
