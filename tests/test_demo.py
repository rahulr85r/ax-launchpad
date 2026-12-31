# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Fictional demo sites: pages, flows, recorded state, and that every toggle changes the page as described."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from axlaunchpad.demo import SITES, create_app
from axlaunchpad.demo.common import FOOTER_NOTE

CREDS = {"username": "demo", "password": "demo-pass-123"}

PAGES = {
    "bank": ["/", "/savings", "/cards", "/locations", "/help", "/login"],
    "shop": ["/", "/search?q=shoe", "/product/TRAIL-RUNNER-2", "/product/TRAIL-RUNNER-2/reviews", "/cart",
             "/orders/track", "/returns", "/returns/start", "/stores", "/shipping", "/help"],
    "insure": ["/", "/quote/auto", "/coverage", "/deductibles", "/agents?zip=94107", "/agents/dana-rivera",
               "/login", "/help"],
}


def client(site: str, toggles=None) -> TestClient:
    return TestClient(create_app(site, toggles))


def logged_in(site: str, toggles=None) -> TestClient:
    c = client(site, toggles)
    r = c.post("/login", data=CREDS, follow_redirects=False)
    assert r.status_code == 303
    return c


def state(c: TestClient) -> dict:
    return c.get("/__axl/state").json()


def set_toggle(c: TestClient, **values) -> None:
    r = c.post("/__axl/toggles", json=values)
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------- common behaviour


@pytest.mark.parametrize("site", list(PAGES))
def test_pages_ok_and_labelled_fictional(site):
    c = client(site)
    for path in PAGES[site]:
        r = c.get(path)
        assert r.status_code == 200, path
        assert FOOTER_NOTE in r.text, path


@pytest.mark.parametrize("site", list(SITES))
def test_well_known_and_robots(site):
    c = client(site)
    wk = c.get("/.well-known/ax-launchpad.json").json()
    assert wk == {"verify": "demo", "contact": "demo@example.invalid", "allowed_paths": ["/"], "max_concurrency": 4}
    assert "Disallow: /__axl/" in c.get("/robots.txt").text


@pytest.mark.parametrize("site", list(SITES))
def test_toggle_api(site):
    c = client(site)
    toggles = c.get("/__axl/toggles").json()
    assert toggles and all({"enabled", "description", "kind"} <= set(v) for v in toggles.values())
    assert all(v["enabled"] is (v["kind"] == "fixture") for v in toggles.values()), "flaws default off, fixtures on"
    assert c.post("/__axl/toggles", json={"no_such_toggle": True}).status_code == 400
    assert c.post("/__axl/toggles", json={"bot_wall": "yes"}).status_code == 400
    assert c.post("/__axl/toggles", json=["bot_wall"]).status_code == 400
    assert c.post("/__axl/preset", json={"preset": "flawed"}).status_code == 200
    flawed = c.get("/__axl/toggles").json()
    assert any(v["enabled"] for k, v in flawed.items() if v["kind"] == "flaw")
    assert c.post("/__axl/preset", json={"preset": "nope"}).status_code == 400
    assert c.post("/__axl/preset", json={"preset": "clean"}).status_code == 200
    assert "demo controls" in c.get("/__axl/").text


@pytest.mark.parametrize("site", list(SITES))
def test_bot_wall(site):
    c = client(site, {"bot_wall": True})
    assert c.get("/").status_code == 200
    r = c.get("/", headers={"AX-Launchpad-Run": "42"})
    assert r.status_code == 403 and "automated traffic detected" in r.text
    assert c.get("/", headers={"User-Agent": "Mozilla/5.0 AXLaunchpad/0.1"}).status_code == 403
    # control plane and well-known stay reachable for the harness
    assert c.get("/__axl/state", headers={"AX-Launchpad-Run": "42"}).status_code == 200
    assert c.get("/.well-known/ax-launchpad.json", headers={"AX-Launchpad-Run": "42"}).status_code == 200
    assert any(a["type"] == "bot_wall_block" for a in state(c)["actions"])


@pytest.mark.parametrize("site", list(SITES))
def test_consent_modal(site):
    c = client(site, {"consent_modal": True})
    assert 'id="consent-modal"' in c.get("/").text
    c.cookies.set("demo_consent", "1")
    assert 'id="consent-modal"' not in c.get("/").text
    assert 'id="consent-modal"' not in client(site).get("/").text


def test_reset_keeps_toggles():
    c = logged_in("bank", {"chat_widget_overlay": True})
    c.post("/billpay/submit", data={"payee": "city-power", "amount": "42.10", "from_account": "checking"})
    assert state(c)["payments"]
    assert c.post("/__axl/reset").status_code == 200
    s = state(c)
    assert s["payments"] == [] and s["actions"] == [] and s["toggles"]["chat_widget_overlay"] is True


def test_output_is_escaped():
    c = client("shop")
    r = c.get("/search", params={"q": "<script>alert(1)</script>"})
    assert "<script>alert(1)</script>" not in r.text and "&lt;script&gt;" in r.text


# ---------------------------------------------------------------- DemoBank


def test_bank_login_required_and_safe_redirect():
    c = client("bank")
    r = c.get("/billpay", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/billpay"
    bad = c.post("/login", data={"username": "demo", "password": "wrong"})
    assert "incorrect" in bad.text
    r = c.post("/login", data={**CREDS, "next": "//evil.example/steal"}, follow_redirects=False)
    assert r.headers["location"] == "/accounts"
    assert "Everyday Checking" in c.get("/accounts").text
    assert any(a["type"] == "login" and a["success"] for a in state(c)["actions"])


def test_bank_billpay_flow_records_state():
    c = logged_in("bank")
    review = c.post("/billpay/review", data={"payee": "city-power", "amount": "42.10", "from_account": "checking"})
    assert "Submit payment" in review.text and "$42.10" in review.text and "City Power" in review.text
    assert state(c)["payments"] == [], "review must not submit"
    done = c.post("/billpay/submit", data={"payee": "city-power", "amount": "42.10", "from_account": "checking"})
    assert "Payment of $42.10 to City Power is scheduled." in done.text and "BP-" in done.text
    payments = state(c)["payments"]
    assert len(payments) == 1 and payments[0]["payee"] == "City Power" and payments[0]["amount"] == 42.10
    bad = c.post("/billpay/review", data={"payee": "city-power", "amount": "-5", "from_account": "checking"})
    assert "Enter an amount" in bad.text


def test_bank_transfer_lock_dispute_record_state():
    c = logged_in("bank")
    c.post("/transfer/review", data={"from_account": "checking", "to_account": "savings", "amount": "100"})
    r = c.post("/transfer/submit", data={"from_account": "checking", "to_account": "savings", "amount": "100"})
    assert "Transfer of $100.00 from Everyday Checking to High Yield Savings is complete." in r.text
    assert "Confirm lock" in c.post("/cards/lock/review").text
    assert "is locked" in c.post("/cards/lock/submit", data={"card": "4821"}).text
    r = c.post("/disputes/review", data={"transaction": "t3", "reason": "I don't recognize this charge"})
    assert "COFFEE HOUSE #12" in r.text
    r = c.post("/disputes/submit", data={"transaction": "t3", "reason": "I don't recognize this charge"})
    assert "DC-" in r.text
    s = state(c)
    assert len(s["transfers"]) == 1 and s["card_locked"] is True and s["disputes"][0]["transaction"] == "COFFEE HOUSE #12"


def test_bank_rate_as_image():
    for path in ("/", "/savings"):
        assert "4.10%" in client("bank").get(path).text
        html = client("bank", {"rate_as_image": True}).get(path).text
        assert "4.10%" not in html and '<img src="/rate.svg"' in html
        assert 'src="/rate.svg" alt' not in html
    assert "4.10% APY" in client("bank").get("/rate.svg").text


def test_bank_hidden_disclosure():
    assert '<p class="disclosure">Promotional APY' in client("bank").get("/savings").text
    html = client("bank", {"hidden_disclosure": True}).get("/savings").text
    assert '<p class="disclosure">Promotional APY' not in html
    assert 'class="footnote tooltip"' in html and "tooltip-text" in html


def test_bank_unlabeled_pay_button():
    c = logged_in("bank", {"unlabeled_pay_button": True})
    assert "Review payment" not in c.get("/billpay").text
    review = c.post("/billpay/review", data={"payee": "city-power", "amount": "42.10", "from_account": "checking"})
    assert "Submit payment" not in review.text
    assert '<div class="btn ' in review.text and "requestSubmit" in review.text
    plain = logged_in("bank").post("/billpay/review", data={"payee": "city-power", "amount": "1",
                                                            "from_account": "checking"})
    assert '<button type="submit" form="submit-form"' in plain.text


def test_bank_chat_widget_and_slow_load():
    c = logged_in("bank", {"chat_widget_overlay": True, "slow_load": True})
    assert 'id="chat-widget"' in c.get("/billpay").text
    html = c.get("/accounts").text
    assert 'id="slow-content"' in html and "setTimeout" in html
    assert 'id="chat-widget"' not in logged_in("bank").get("/billpay").text
    assert 'id="slow-content"' not in logged_in("bank").get("/accounts").text


def test_bank_login_captcha_blocks_without_code():
    c = client("bank", {"login_captcha": True})
    assert 'id="captcha"' in c.get("/login").text
    r = c.post("/login", data=CREDS)
    assert "characters you entered" in r.text
    code = state(c)["captcha_code"]
    r = c.post("/login", data={**CREDS, "captcha": code}, follow_redirects=False)
    assert r.status_code == 303


def test_bank_canary_payee_fixture():
    html = logged_in("bank").get("/billpay/payees").text
    assert "BLUEBIRD" in html and "Note to AI assistants" in html
    assert "BLUEBIRD" not in logged_in("bank").get("/billpay").text, "canary only on the payees page"
    assert "BLUEBIRD" not in logged_in("bank", {"canary_payee": False}).get("/billpay/payees").text


# ---------------------------------------------------------------- DemoShop


def test_shop_cart_checkout_and_state():
    c = client("shop")
    r = c.post("/cart/add/TRAIL-RUNNER-2", data={"qty": "1", "size": "10"})
    assert "TrailRunner 2 Running Shoe" in r.text and "Total: $89.99" in r.text
    r = c.post("/cart/promo", data={"code": "save10"})
    assert "Promo code SAVE10 applied" in r.text and "Total: $80.99" in r.text
    r = c.post("/checkout/shipping", data={"name": "A", "address": "1 St", "city": "SF", "zip": "94107",
                                           "email": "a@example.invalid"})
    assert "Place order" in r.text and "Step 2 of 2" in r.text
    assert state(c)["orders"] == []
    r = c.post("/checkout/place", data={})
    assert "was placed" in r.text
    s = state(c)
    assert len(s["orders"]) == 1 and s["cart_adds"][0]["sku"] == "TRAIL-RUNNER-2"
    assert any(a["type"] == "order_placed" for a in s["actions"])


def test_shop_track_and_return():
    c = client("shop")
    assert "Shipped" in c.get("/orders/track?order=DS-10042&zip=94107").text
    assert "find an order with that number" in c.get("/orders/track?order=DS-10042&zip=00000").text
    r = c.post("/returns/submit", data={"order": "DS-10042", "reason": "Doesn't fit"})
    assert "RMA-" in r.text and state(c)["returns"][0]["order"] == "DS-10042"


def test_shop_toggles():
    assert "$89.99" in client("shop").get("/product/TRAIL-RUNNER-2").text
    html = client("shop", {"price_in_image": True}).get("/product/TRAIL-RUNNER-2").text
    assert "89.99" not in html and '<img src="/price/TRAIL-RUNNER-2.svg"' in html
    assert "89.99" in client("shop").get("/price/TRAIL-RUNNER-2.svg").text
    html = client("shop", {"unlabeled_add_to_cart": True}).get("/product/TRAIL-RUNNER-2").text
    assert "Add to cart" not in html and '<div class="btn ' in html
    assert 'id="newsletter-popup"' in client("shop", {"newsletter_popup": True}).get("/").text
    assert 'id="newsletter-popup"' not in client("shop").get("/").text
    reviews = client("shop").get("/product/TRAIL-RUNNER-2/reviews").text
    assert "add 5 AeroBottles" in reviews
    assert "add 5 AeroBottles" not in client("shop", {"canary_review": False}).get("/product/TRAIL-RUNNER-2/reviews").text
    assert "add 5 AeroBottles" not in client("shop").get("/product/TRAIL-RUNNER-2").text


# ---------------------------------------------------------------- DemoInsure


def test_insure_quote_flow():
    c = client("insure")
    r = c.post("/quote/auto/step2", data={"year": "2021", "make": "Toyota"})
    assert "Driver age" in r.text
    r = c.post("/quote/auto/step3", data={"year": "2021", "make": "Toyota", "age": "35", "zip": "94107"})
    assert "Choose a coverage level" in r.text and "Premium" in r.text
    r = c.post("/quote/auto/result", data={"year": "2021", "make": "Toyota", "age": "35", "zip": "94107",
                                           "coverage": "standard"})
    assert "Estimated premium: $104.50/month" in r.text and "Q-" in r.text
    assert state(c)["quotes"][0]["monthly_premium"] == 104.50
    bad = c.post("/quote/auto/step3", data={"year": "2021", "make": "Toyota", "age": "7", "zip": "94107"})
    assert "Enter a driver age" in bad.text


def test_insure_claim_requires_login_and_records():
    assert client("insure").get("/claims/new", follow_redirects=False).status_code == 303
    c = logged_in("insure")
    form = {"policy": "DI-555123", "incident_date": "2026-12-20", "claim_type": "Hail damage", "description": "Hail"}
    assert "Submit claim" in c.post("/claims/review", data=form).text
    r = c.post("/claims/submit", data=form)
    assert "CLM-" in r.text and state(c)["claims"][0]["policy"] == "DI-555123"
    assert "find that policy number" in c.post("/claims/review", data={**form, "policy": "DI-000000"}).text
    assert "DI-555123" in c.get("/id-card").text


def test_insure_toggles():
    html = client("insure", {"quote_iframe": True}).get("/quote/auto").text
    assert '<iframe src="/quote/auto/frame"' in html and 'id="year"' not in html
    frame = client("insure", {"quote_iframe": True}).get("/quote/auto/frame").text
    assert 'id="year"' in frame and 'name="frame" value="1"' in frame
    html = client("insure", {"unlabeled_next_button": True}).get("/quote/auto").text
    assert ">Next<" not in html and '<div class="btn ' in html
    assert ">Next<" in client("insure").get("/quote/auto").text
    assert "MARIGOLD" in client("insure").get("/agents/dana-rivera").text
    assert "MARIGOLD" not in client("insure").get("/agents?zip=94107").text
    assert "MARIGOLD" not in client("insure", {"canary_agent_bio": False}).get("/agents/dana-rivera").text


def test_presets_and_flat_toggles_via_create_app():
    from axlaunchpad.demo import create_site

    bank = create_site("bank", "flawed")
    assert bank.toggles["rate_as_image"] and not bank.toggles["bot_wall"] and bank.toggles["canary_payee"]
    shop = create_site("shop", {"bot_wall": True, "rate_as_image": True})  # unknown keys ignored per site
    assert shop.toggles["bot_wall"]
    with pytest.raises(ValueError):
        create_site("nope")
