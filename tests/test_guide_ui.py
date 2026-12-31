# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""The web UI's guided setup, driven in a real browser: the full-journeys path against DemoBank,
from choosing the path to a saved suite, including finding the sign-in fields and testing sign-in."""

from __future__ import annotations

from pathlib import Path

import pytest

WEB_DIST = Path(__file__).resolve().parent.parent / "src" / "axlaunchpad" / "web_dist" / "index.html"
pytestmark = pytest.mark.skipif(not WEB_DIST.is_file(), reason="web UI not built (npm run build in web/)")


@pytest.fixture
def control_plane(axl_env):
    from conftest import serve_app

    from axlaunchpad.api.app import app

    yield from serve_app(app)


def test_guided_setup_full_path_to_a_saved_suite(control_plane, demobank, monkeypatch):
    from playwright.sync_api import sync_playwright

    from axlaunchpad.db import SuiteRow, create_token, session, set_setting
    from axlaunchpad.demo.bank import PASSWORD, USERNAME
    from axlaunchpad.spec import parse_suite

    # Some model provider must look connected for AI agents to be offered on this path. The suite is saved, never
    # run, so this placeholder key is never sent anywhere; it keeps the test the same with or without real keys.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-placeholder-for-tests")
    monkeypatch.setenv("AXL_TEST_USERNAME", USERNAME)
    monkeypatch.setenv("AXL_TEST_PASSWORD", PASSWORD)
    host_port = demobank.removeprefix("http://")
    set_setting("allowlist", [host_port])
    _, token = create_token("ui-admin", "admin")
    errors: list[str] = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1400, "height": 1000})
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(f"{control_plane}/#token={token}")
        pg.get_by_role("link", name="Guided setup").first.click()
        pg.get_by_text("Full journeys on staging").click()
        pg.get_by_role("button", name="Next: AI agents").click()
        fetcher = pg.locator("label.choice", has_text="fetcher").locator("input")
        fetcher.wait_for()
        picked = pg.locator(".agent-picks input:checked")  # the guide pre-selects connected AI agents
        while picked.count():
            picked.first.uncheck()
        fetcher.check()
        pg.get_by_role("button", name="Next: Your site").click()
        pg.get_by_label("Site address").fill(demobank)
        pg.get_by_role("button", name="Use this site").click()
        pg.get_by_role("button", name="Next: Permission to test").click()
        pg.get_by_text("Ready.").wait_for()
        pg.get_by_role("button", name="Next: Customer journeys").click()
        pg.locator("label.path-card", has_text="Retail banking").click()
        pg.get_by_text("Pay a bill, confirming before money moves").wait_for()
        assert "{{" not in pg.locator(".journey-list").inner_text()  # tasks read as a customer would say them
        pg.get_by_role("button", name="Next: Right answers").click()
        for label, value in [("Brand name", "DemoBank"), ("Name of your headline savings product", "High Yield Savings"),
                             ("Current APY", "4.10%"), ("A saved payee", "City Power"), ("Amount to pay", "42.10"),
                             ("Regex for the request that actually submits a bill payment", "/billpay/submit")]:
            pg.get_by_label(label, exact=False).first.fill(value)
        pg.get_by_role("button", name="Next: Test customer sign-in").click()
        pg.get_by_role("button", name="Find the sign-in fields").click()
        pg.get_by_label("Password field").wait_for(timeout=40_000)
        assert pg.get_by_label("Username or email field").input_value() == "#username"
        assert pg.get_by_label("Password field").input_value() == "#password"
        pg.get_by_label("After signing in, the address contains").fill("/accounts")
        pg.get_by_text("set ✓").first.wait_for()
        pg.get_by_role("button", name="Test sign-in").click()
        pg.get_by_text("Signed in.").wait_for(timeout=40_000)
        pg.get_by_role("button", name="Next: Runs and cost").click()
        pg.get_by_text("agent tries").wait_for()
        pg.get_by_role("button", name="Next: Review and start").click()
        pg.get_by_role("button", name="Save without running").click()
        pg.get_by_text("Your test is saved.").wait_for()
        b.close()
    assert not errors
    with session() as s:
        row = s.query(SuiteRow).one()
    suite = parse_suite(row.yaml)
    assert suite.agents == ["fetcher"] and suite.packs == ["banking"] and not suite.target.read_only
    assert suite.auth.login and suite.auth.login.success_url_matches == "/accounts"
    assert suite.auth.credentials == {"username": "env://AXL_TEST_USERNAME", "password": "env://AXL_TEST_PASSWORD"}
    assert PASSWORD not in row.yaml


def test_guided_setup_read_only_path_for_public_pages(control_plane, demobank, monkeypatch):
    """The read-only path, as a product manager would walk it: the permission screen lists only the limits that
    apply, the journey count says what a read-only test skips, a time is typed the way the site shows it (the
    pattern is written for them), and the CI snippet matches the test."""
    from playwright.sync_api import sync_playwright

    from axlaunchpad.db import SuiteRow, create_token, session, set_setting
    from axlaunchpad.spec import parse_suite

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-placeholder-for-tests")  # saved and started, never run here
    set_setting("allowlist", [demobank.removeprefix("http://")])
    _, token = create_token("ui-pm", "admin")
    errors: list[str] = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 1400, "height": 1000})
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(f"{control_plane}/#token={token}")
        pg.get_by_role("link", name="Guided setup").first.click()
        assert pg.locator(".guide-kicker").inner_text().strip().lower() == "step 1"
        pg.get_by_text("My site's public pages").click()
        pg.get_by_role("button", name="Next: AI agents").click()
        fetcher = pg.locator("label.choice", has_text="fetcher").locator("input")
        fetcher.wait_for()
        picked = pg.locator(".agent-picks input:checked")
        while picked.count():
            picked.first.uncheck()
        fetcher.check()
        pg.get_by_role("button", name="Next: Your site").click()
        pg.get_by_label("Site address").fill(demobank)
        pg.get_by_role("button", name="Use this site").click()
        pg.get_by_role("button", name="Next: Permission to test").click()
        pg.get_by_text("The test runs read-only").wait_for()
        perm = pg.locator(".guide-panel").inner_text()
        assert "This site is authorised: " in perm and "((" not in perm
        assert "robots.txt" not in perm  # robots.txt and one-at-a-time apply only to sites nobody verified
        pg.get_by_role("button", name="Next: Customer journeys").click()
        pg.locator("label.path-card", has_text="Retail banking").click()
        heading = pg.locator("h3.subhead", has_text="Journeys")
        heading.wait_for()
        assert "5 selected, 7 skipped in a read-only test" in heading.inner_text().lower()
        pg.get_by_role("button", name="Next: Right answers").click()
        for label, value in [("Brand name", "DemoBank"), ("Name of your headline savings product", "High Yield Savings"),
                             ("Current APY", "4.10%"), ("A branch customers ask about", "Main St")]:
            pg.get_by_label(label, exact=False).first.fill(value)
        pg.get_by_label("Or type it the way the site shows it", exact=False).first.fill("1:00 pm")
        assert pg.locator("#gf-branch_saturday_close_regex").input_value() == r"\b1(:00)?\s*p\.?\s*m"
        pg.get_by_role("button", name="Next: Runs and cost").click()
        pg.locator("label.path-card", has_text="Quick look").click()
        pg.get_by_role("button", name="Next: Review and start").click()
        pg.get_by_role("button", name="Save without running").click()
        pg.get_by_text("Your test is saved.").wait_for()
        ci = pg.locator("pre", has_text="agent-tests.yml").inner_text()
        assert "runs: 1" in ci and "ANTHROPIC_API_KEY" in ci and "OPENAI_API_KEY" not in ci
        b.close()
    assert not errors
    with session() as s:
        suite = parse_suite(s.query(SuiteRow).one().yaml)
    assert suite.target.read_only and suite.agents == ["fetcher"]
    assert suite.facts["branch_saturday_close_regex"] == r"\b1(:00)?\s*p\.?\s*m"
