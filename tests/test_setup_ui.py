# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""First run in a real browser: setup link -> admin sign-in -> Server setup (keys, team) with no terminal."""

from __future__ import annotations

import os

import pytest

pytest.importorskip("playwright")

FAKE_KEY = "sk-test-ui-not-a-real-key-42"


@pytest.fixture()
def control_plane(axl_env, monkeypatch):
    from conftest import serve_app

    from axlaunchpad import firstrun
    from axlaunchpad.api.app import app

    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    firstrun._failures.clear()
    yield from serve_app(app)


def test_first_run_to_a_connected_model_and_an_invited_teammate(control_plane, monkeypatch):
    from playwright.sync_api import sync_playwright

    from axlaunchpad import gateway
    from axlaunchpad.firstrun import issue_code

    checked: list[str] = []

    def fake_check(provider: str) -> tuple[bool, str]:  # no call to the real vendor from tests
        checked.append(provider)
        return True, "Connected: OpenAI accepted the key."

    monkeypatch.setattr(gateway, "check_provider", fake_check)
    code = issue_code()
    errors: list[str] = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(viewport={"width": 1300, "height": 950})
        pg = ctx.new_page()
        pg.on("pageerror", lambda e: errors.append(str(e)))

        # The link `axl serve` opens on first start.
        pg.goto(f"{control_plane}/#/setup?code={code}")
        pg.get_by_role("heading", name="Welcome to AX Launchpad").wait_for()
        assert code not in pg.url  # taken out of the address bar and history
        assert pg.get_by_label("Setup code").count() == 0  # it came with the link
        pg.get_by_label("Your name").fill("Priya Shah")
        pg.get_by_role("button", name="Create my admin sign-in").click()
        pg.get_by_role("heading", name="Save your sign-in link").wait_for()
        link = pg.locator(".code-row code").inner_text()
        assert "#token=axl_" in link
        cont = pg.get_by_role("button", name="Continue to server setup")
        assert cont.is_disabled()
        pg.get_by_label("I've saved my sign-in link").check()
        cont.click()

        pg.get_by_role("heading", name="Server setup", level=1).wait_for()
        assert "Signed in as" in pg.locator(".sidebar-foot").inner_text()
        assert "Priya Shah" in pg.locator(".sidebar-foot").inner_text()
        openai = pg.locator("#model-openai")
        assert "not connected" in openai.inner_text()
        openai.get_by_label("OpenAI API key").fill(FAKE_KEY)
        openai.get_by_role("button", name="Save").click()
        openai.get_by_text("connected: key saved here").wait_for()
        assert openai.get_by_label("Replace: OpenAI API key").input_value() == ""  # cleared once sent
        assert os.environ.get("OPENAI_API_KEY") == FAKE_KEY  # live, no restart
        assert FAKE_KEY not in pg.content()
        openai.get_by_role("button", name="Check the connection").click()
        openai.get_by_text("Connected: OpenAI accepted the key.").wait_for()
        assert checked == ["openai"]
        assert "✓" in pg.locator(".checklist li").nth(1).inner_text()  # "Connect at least one AI model" done

        # Invite a teammate: they get their own link, and can't see Server setup's keys.
        pg.get_by_label("Their name").fill("Sam (QA)")
        pg.get_by_label("What they can do").select_option("editor")
        pg.get_by_role("button", name="Create their sign-in link").click()
        invite = pg.locator(".invite-made code").inner_text()
        assert "#token=axl_" in invite and invite != link

        # The guide sees the new agent as ready.
        pg.get_by_role("link", name="Guided setup").first.click()
        pg.get_by_text("My site's public pages").click()
        pg.get_by_role("button", name="Next: AI agents").click()
        pg.locator("label.choice", has_text="openai").get_by_text("ready").wait_for()

        sam = b.new_context().new_page()
        sam.on("pageerror", lambda e: errors.append(str(e)))
        sam.goto(invite)
        sam.get_by_text("Sam (QA)").wait_for()
        sam.get_by_role("link", name="Server setup").click()
        sam.get_by_text("Only admins can connect AI models").wait_for()
        assert FAKE_KEY not in sam.content()

        # A second visit to the old setup link: the server is set up, so it's a normal sign-in page.
        late = b.new_context().new_page()
        late.goto(f"{control_plane}/#/setup?code={code}")
        late.get_by_text("This server is already set up").wait_for()
        b.close()
    assert not errors


def test_without_the_link_the_welcome_asks_for_the_code(control_plane):
    from playwright.sync_api import sync_playwright

    from axlaunchpad.firstrun import issue_code

    code = issue_code()
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.goto(control_plane)
        pg.get_by_role("heading", name="Welcome to AX Launchpad").wait_for()
        pg.get_by_label("Your name").fill("Ops")
        pg.get_by_label("Setup code").fill("wrong-code-12345")
        pg.get_by_role("button", name="Create my admin sign-in").click()
        pg.get_by_text("that setup code is wrong").wait_for()
        pg.get_by_label("Setup code").fill(f"http://127.0.0.1:8700/#/setup?code={code}")  # a pasted link works too
        pg.get_by_role("button", name="Create my admin sign-in").click()
        pg.get_by_role("heading", name="Save your sign-in link").wait_for()
        b.close()
