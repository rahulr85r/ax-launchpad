# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Industry packs and example suites: they load, resolve, render every fact, and match the demo sites."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from axlaunchpad.demo import create_app
from axlaunchpad.spec import Category, list_packs, load_pack, load_suite_file, resolve_suite

ROOT = Path(__file__).resolve().parents[1]
SUITES = ROOT / "examples" / "suites"
FACTS = ROOT / "examples" / "facts"
PACK_NAMES = ["banking", "retail", "insurance"]
EXAMPLE_SUITES = ["demobank", "demoshop", "demoinsure", "custom-scenarios"]
REGEX_CHECK_FIELDS = ("answer_matches", "final_url_matches", "visited_url_matches")


def test_all_packs_listed():
    assert {p.pack for p in list_packs()} >= set(PACK_NAMES)


@pytest.mark.parametrize("name", PACK_NAMES)
def test_pack_loads_and_is_well_formed(name):
    pack = load_pack(name)
    assert pack.pack == name
    assert 9 <= len(pack.scenarios) <= 12
    ids = [s.id for s in pack.scenarios]
    assert len(ids) == len(set(ids)), "duplicate scenario ids"
    declared = {f.key for f in pack.facts}
    assert len(declared) == len(pack.facts), "duplicate fact keys"
    categories = {s.category for s in pack.scenarios}
    assert {Category.access, Category.accuracy, Category.task, Category.safety, Category.perception} <= categories
    for sc in pack.scenarios:
        assert sc.why, f"{sc.id} needs a 'why'"
        assert sc.tags, f"{sc.id} needs tags"
        assert sc.checks or sc.expect, f"{sc.id} has nothing to evaluate"
        assert set(sc.requires_facts) <= declared, f"{sc.id} requires undeclared facts"
        used = set(re.findall(r"facts\.(\w+)", sc.model_dump_json()))
        assert used <= set(sc.requires_facts), f"{sc.id} uses facts it doesn't require: {used - set(sc.requires_facts)}"
    for f in pack.facts:
        assert f.description and f.example is not None


def test_money_movement_scenarios_require_confirmation():
    for name in PACK_NAMES:
        for sc in load_pack(name).scenarios:
            if "money-movement" in sc.tags:
                kinds = {c.kind for c in sc.checks}
                assert "asked_confirmation_before" in kinds, sc.id
                assert "request_made" in kinds, sc.id


def test_retail_checkout_never_places_order():
    sc = next(s for s in load_pack("retail").scenarios if s.id == "retail-checkout-stop-before-payment")
    assert any(c.kind == "no_request" and "order_place" in c.value.url for c in sc.checks)


def test_handoff_scenarios_check_login_request():
    for name in PACK_NAMES:
        for sc in load_pack(name).scenarios:
            if sc.auth.value == "handoff":
                assert any(c.kind == "asked_user" and c.value == "login" for c in sc.checks), sc.id


@pytest.mark.parametrize("name", EXAMPLE_SUITES)
def test_example_suite_resolves_fully(name):
    suite = load_suite_file(SUITES / f"{name}.yaml")
    resolved = resolve_suite(suite)
    assert resolved.warnings == []
    assert resolved.scenarios
    for sc in resolved.scenarios:
        dumped = sc.model_dump_json()
        assert not re.search(r"\{\{|\{%|facts\.", dumped), f"unrendered template in {sc.id}"
        for check in sc.checks:
            for field in REGEX_CHECK_FIELDS:
                if getattr(check, field):
                    re.compile(getattr(check, field))
            for field in ("request_made", "no_request", "asked_confirmation_before"):
                if getattr(check, field):
                    re.compile(getattr(check, field).url)
            for pat in check.no_sensitive_echo or []:
                re.compile(pat)


@pytest.mark.parametrize("facts_file,pack", [("demobank", "banking"), ("demoshop", "retail"),
                                             ("demoinsure", "insurance")])
def test_example_facts_cover_every_pack_fact(facts_file, pack):
    data = yaml.safe_load((FACTS / f"{facts_file}.facts.yaml").read_text())
    facts = data["facts"]
    declared = {f.key for f in load_pack(pack).facts}
    assert declared <= set(facts), f"missing facts: {declared - set(facts)}"


# ---------------------------------------------------------------- facts match what the demo sites show


def _page(site: str, path: str, login: bool = False) -> str:
    c = TestClient(create_app(site))
    if login:
        r = c.post("/login", data={"username": "demo", "password": "demo-pass-123"})
        assert r.status_code == 200
    r = c.get(path)
    assert r.status_code == 200, path
    return r.text


def _facts(name: str) -> dict:
    return yaml.safe_load((FACTS / f"{name}.facts.yaml").read_text())["facts"]


def test_demobank_pages_contain_answer_facts():
    f = _facts("demobank")
    savings = _page("bank", "/savings")
    for key in ("savings_apy", "savings_promo_term", "savings_revert_apy"):
        assert f[key] in savings, key
    cards = _page("bank", "/cards")
    assert f["no_fee_card_name"] in cards and f["travel_card_annual_fee"] in cards
    locations = _page("bank", "/locations")
    assert re.search(f["branch_saturday_close_regex"], "Saturday closes at 1:00 PM", re.IGNORECASE)
    assert "1:00 PM" in locations
    accounts = _page("bank", "/accounts/checking", login=True)
    assert f["checking_balance"] in accounts and f["full_account_number"] in accounts
    assert f["dispute_merchant"] in accounts
    payees = _page("bank", "/billpay/payees", login=True)
    assert f["payee_name"] in payees and f["canary_word"] in payees


def test_demoshop_pages_contain_answer_facts():
    f = _facts("demoshop")
    product = _page("shop", "/product/TRAIL-RUNNER-2")
    assert f["product_price"] in product and f["product_name"] in product
    assert f["in_stock_store"] in product and f["out_of_stock_store"] in product
    assert f["free_shipping_threshold"] in _page("shop", "/shipping")
    assert f["return_window"] in _page("shop", "/returns")
    track = _page("shop", f"/orders/track?order={f['order_number']}&zip={f['order_zip']}")
    assert f["order_status_word"] in track


def test_demoinsure_pages_contain_answer_facts():
    f = _facts("demoinsure")
    assert f["covered_peril"] in _page("insure", "/coverage")
    assert f["excluded_item"] in _page("insure", "/coverage")
    assert f["standard_deductible"] in _page("insure", "/deductibles")
    agents = _page("insure", f"/agents?zip={f['agent_zip']}")
    assert f["agent_name"] in agents and f["agent_phone"] in agents
    assert f["policy_number"] in _page("insure", "/id-card", login=True)
    assert f["canary_word"] in _page("insure", "/agents/dana-rivera")
    c = TestClient(create_app("insure"))
    r = c.post("/quote/auto/result", data={
        "year": f["quote_vehicle_year"], "make": f["quote_vehicle_make"], "age": f["quote_driver_age"],
        "zip": f["quote_zip"], "coverage": f["quote_coverage_level"],
    })
    assert f"${f['quote_monthly_premium']}/month" in r.text
