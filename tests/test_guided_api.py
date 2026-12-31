# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""API pieces behind the web UI's guided setup: preflight from the browser, and per-journey
"reads only / writes / skipped because" data for the suite builder."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def api(axl_env):
    from axlaunchpad.api.app import app
    from axlaunchpad.db import create_token

    client = TestClient(app)
    client.tokens = {r: create_token(f"t-{r}", r)[1] for r in ("viewer", "runner", "admin")}  # type: ignore[attr-defined]
    return client


def h(api, role):
    return {"Authorization": f"Bearer {api.tokens[role]}"}


def test_preflight_from_the_browser(api, demobank):
    from axlaunchpad.db import Target, session

    assert api.post("/api/preflight", json={"url": demobank + "/savings"}, headers=h(api, "viewer")).status_code == 403
    r = api.post("/api/preflight", json={"url": demobank + "/savings"}, headers=h(api, "runner"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["findings"] and {"check", "status", "title"} <= set(body["findings"][0])
    assert body["unverified"] is False  # loopback is exempt in single-user mode
    assert all("kind_label" in x for x in body["robots"])
    with session() as s:
        assert s.query(Target).count() == 0  # preflight never registers a target


def test_preflight_refuses_internal_hosts_strict_mode_and_the_kill_switch(api, monkeypatch):
    from axlaunchpad.config import reset_config_cache
    from axlaunchpad.db import set_setting

    r = api.post("/api/preflight", json={"url": "http://10.9.8.7/"}, headers=h(api, "runner"))
    assert r.status_code == 403 and "allowlist" in r.json()["detail"]
    monkeypatch.setenv("AXL_REQUIRE_OWNERSHIP_PROOF", "1")
    reset_config_cache()
    r = api.post("/api/preflight", json={"url": "https://8.8.8.8/"}, headers=h(api, "runner"))
    assert r.status_code == 403 and "require_ownership_proof" in r.json()["detail"]
    reset_config_cache()
    set_setting("kill_switch", True)
    assert api.post("/api/preflight", json={"url": "https://8.8.8.8/"}, headers=h(api, "runner")).status_code == 409


@pytest.fixture
def robots_site():
    """A site whose robots.txt disallows /private, /.well-known/, the sitemap and llms.txt; /savings redirects
    into /private. Logs every request with its label header."""
    from conftest import serve_app
    from starlette.applications import Starlette
    from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse
    from starlette.routing import Route

    hits: list[tuple[str, str | None]] = []
    robots = "User-agent: *\nDisallow: /private\nDisallow: /.well-known/\nDisallow: /sitemap.xml\nDisallow: /llms.txt\n"

    async def anything(request):
        path = request.url.path
        hits.append((path, request.headers.get("ax-launchpad-run")))
        if path == "/robots.txt":
            return PlainTextResponse(robots)
        if path == "/savings":
            return RedirectResponse("/private/rates")
        return HTMLResponse("<p>" + " ".join(["rate"] * 80) + "</p>")

    for base in serve_app(Starlette(routes=[Route("/{path:path}", anything)])):
        yield base, hits


def _not_allowed(hits):
    return [p for p, _ in hits if (p.startswith(("/private", "/.well-known/")) and p != "/.well-known/ax-launchpad.json")
            or p in ("/sitemap.xml", "/llms.txt")]


def test_preflight_from_the_browser_respects_robots_on_unverified_sites(api, robots_site, monkeypatch):
    from axlaunchpad import verification
    from axlaunchpad.db import set_setting

    base, hits = robots_site
    monkeypatch.setattr(verification, "is_target_usable",  # as for a public site nobody verified
                        lambda t, allowlist=None, read_only=False: (True, "read-only: not verified"))
    set_setting("identify_traffic", False)  # never off for a site nobody authorised
    r = api.post("/api/preflight", json={"url": base + "/private/x"}, headers=h(api, "runner"))
    assert r.status_code == 403 and "robots.txt disallows /private/x" in r.json()["detail"]
    r = api.post("/api/preflight", json={"url": base + "/savings"}, headers=h(api, "runner"))
    assert r.status_code == 200, r.text
    assert "robots.txt disallows it" in r.json()["findings"][0]["detail"]  # the redirect hop is checked too
    r = api.post("/api/preflight", json={"url": base + "/"}, headers=h(api, "runner"))
    body = r.json()
    assert r.status_code == 200 and body["unverified"] is True
    texts = " ".join(f["title"] + " " + f["detail"] for f in body["findings"])
    assert texts.count("not fetched: robots.txt disallows it") >= 3
    assert _not_allowed(hits) == []
    ours = [label for p, label in hits if p != verification.WELL_KNOWN_PATH]  # verification's probe is its own
    assert ours and all(label == "preflight" for label in ours)


def test_preflight_from_the_browser_keeps_to_the_authorised_paths(api, robots_site):
    from axlaunchpad.db import Target, session

    base, hits = robots_site
    with session() as s:
        s.add(Target(name="site", base_url=base, origin=base, token="t", verification_status="exempt",
                     scope={"allowed_paths": ["/login"]}))
    r = api.post("/api/preflight", json={"url": base + "/accounts"}, headers=h(api, "runner"))
    assert r.status_code == 403 and "/accounts is outside the paths" in r.json()["detail"]
    assert hits == []
    r = api.post("/api/preflight", json={"url": base + "/login"}, headers=h(api, "runner"))
    assert r.status_code == 200, r.text
    assert any("outside the authorised paths" in f["title"] + f["detail"] for f in r.json()["findings"])
    assert {p for p, _ in hits} <= {"/login", "/robots.txt"}


def test_pack_journeys_say_whether_they_write(api):
    pk = api.get("/api/packs/banking", headers=h(api, "viewer")).json()
    by_id = {s["id"]: s for s in pk["scenarios"]}
    assert by_id["bank-savings-rate"]["writes"] is None
    assert by_id["bank-transfer"]["writes"] == "it signs in"


def test_validate_explains_what_runs_and_what_is_skipped(api, monkeypatch):
    monkeypatch.setenv("AXL_TEST_USERNAME", "u")
    monkeypatch.delenv("AXL_TEST_PASSWORD", raising=False)
    yaml_text = """
suite: guided
target: {base_url: 'https://8.8.8.8', read_only: true}
packs: [banking]
agents: [fetcher]
facts: {bank_name: 'Bank', savings_product_name: 'Saver', savings_apy: '4.10%', branch_name: 'Main'}
auth:
  credentials: {username: env://AXL_TEST_USERNAME, password: env://AXL_TEST_PASSWORD, pin: env://HOME, other: literal}
"""
    r = api.post("/api/suites/validate", json={"yaml": yaml_text}, headers=h(api, "viewer")).json()
    assert r["valid"], r["errors"]
    by_id = {s["id"]: s for s in r["scenarios"]}
    assert by_id["bank-savings-rate"]["skip"] is None
    skipped_ids = {x["id"] for x in r["skipped"]}
    assert "bank-card-fees" in skipped_ids  # its card facts are missing
    assert all(x["missing_facts"] for x in r["skipped"])
    assert r["credentials"] == {"username": "set", "password": "missing", "pin": "not_allowed", "other": "literal"}
    monkeypatch.setenv("AXL_TEST_USERNAME", "secret-user-value")
    r2 = api.post("/api/suites/validate", json={"yaml": yaml_text}, headers=h(api, "viewer")).json()
    assert "secret-user-value" not in str(r2)


def _add_target(api, url):
    r = api.post("/api/targets", json={"name": "demo", "base_url": url}, headers=h(api, "admin"))
    assert r.status_code in (200, 201), r.text
    return r.json()


LOGIN_SUITE = """
suite: guided-login
target: {{base_url: '{url}'}}
packs: [banking]
agents: [fetcher]
facts: {{bank_name: 'DemoBank'}}
auth:
  login:
    url: /login
    steps:
      - fill: {{selector: '{user_sel}', value: '{{{{ credentials.username }}}}'}}
      - fill: {{selector: '#password', value: '{{{{ credentials.password }}}}'}}
      - click: {{selector: 'button[type=submit]'}}
    success_url_matches: /accounts
  credentials: {{username: env://AXL_TEST_USERNAME, password: env://AXL_TEST_PASSWORD}}
"""


def test_inspect_finds_the_sign_in_fields(api, demobank):
    t = _add_target(api, demobank)
    r = api.post(f"/api/targets/{t['id']}/inspect", json={"path": "/login"}, headers=h(api, "runner"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["screenshot"].startswith("data:image/png;base64,")
    assert body["guess"] == {"username": "#username", "password": "#password",
                             "submit": next(b["selector"] for b in body["buttons"] if b["text"] == "Sign in")}
    assert {f["selector"] for f in body["fields"]} >= {"#username", "#password"}
    assert api.post(f"/api/targets/{t['id']}/inspect", json={"path": "login"},
                    headers=h(api, "runner")).status_code == 422
    assert api.post(f"/api/targets/{t['id']}/inspect", json={"path": "/login"},
                    headers=h(api, "viewer")).status_code == 403


def test_test_login_signs_in_and_reports_failures_without_leaking(api, demobank, monkeypatch):
    from axlaunchpad.demo.bank import PASSWORD, USERNAME

    _add_target(api, demobank)
    monkeypatch.setenv("AXL_TEST_USERNAME", USERNAME)
    monkeypatch.setenv("AXL_TEST_PASSWORD", PASSWORD)
    good = LOGIN_SUITE.format(url=demobank, user_sel="#username")
    assert api.post("/api/suites/test-login", json={"yaml": good}, headers=h(api, "runner")).status_code == 403
    r = api.post("/api/suites/test-login", json={"yaml": good}, headers=h(api, "admin"))
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True and "/accounts" in r.json()["url"] and r.json()["screenshot"]

    bad = LOGIN_SUITE.format(url=demobank, user_sel="#no-such-field")
    r = api.post("/api/suites/test-login", json={"yaml": bad}, headers=h(api, "admin")).json()
    assert r["ok"] is False and "login recipe failed" in r["error"] and PASSWORD not in str(r)

    monkeypatch.delenv("AXL_TEST_PASSWORD")
    r = api.post("/api/suites/test-login", json={"yaml": good}, headers=h(api, "admin"))
    assert r.status_code == 422 and "AXL_TEST_PASSWORD" in r.json()["detail"]


def test_test_login_needs_an_authorised_target(api, monkeypatch):
    from axlaunchpad.db import Target, session

    with session() as s:
        s.add(Target(name="pub", base_url="https://8.8.8.8", origin="https://8.8.8.8", token="t",
                     verification_status="pending"))
    monkeypatch.setenv("AXL_TEST_USERNAME", "u")
    monkeypatch.setenv("AXL_TEST_PASSWORD", "p")
    r = api.post("/api/suites/test-login", json={"yaml": LOGIN_SUITE.format(url="https://8.8.8.8", user_sel="#u")},
                 headers=h(api, "admin"))
    assert r.status_code == 403 and "not verified" in r.json()["detail"]


def test_demo_sites_come_with_a_ready_suite(api):
    import yaml

    from axlaunchpad.settings import allowlist_demo, unallowlist_demo

    assert api.get("/api/demo", headers=h(api, "viewer")).json() == {"sites": []}
    allowlist_demo(["127.0.0.1:9701", "localhost:9701"], "test", sites={"bank": "http://127.0.0.1:9701"})
    sites = api.get("/api/demo", headers=h(api, "viewer")).json()["sites"]
    assert [s["site"] for s in sites] == ["bank"] and sites[0]["url"] == "http://127.0.0.1:9701"
    suite = sites[0]["suite"]
    assert suite["target"]["base_url"] == "http://127.0.0.1:9701" and suite["auth"]["login"]["url"] == "/login"
    r = api.post("/api/suites/validate", json={"yaml": yaml.safe_dump({**suite, "agents": ["fetcher"]})},
                 headers=h(api, "viewer")).json()
    assert r["valid"], r["errors"]
    assert not r["skipped"]  # every banking fact is filled in for DemoBank
    unallowlist_demo("test")
    assert api.get("/api/demo", headers=h(api, "viewer")).json() == {"sites": []}
