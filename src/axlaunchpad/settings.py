# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Runtime settings: validation shared by the API and `axl settings`, and drift against axl.yaml.

axl.yaml seeds runtime settings when the database is created. After that the database is the
source of truth (admins change settings in the UI, API or CLI). `config_drift()` lists the keys
axl.yaml sets explicitly that now differ, and `sync_from_config()` applies them.

`axl serve --with-demo` allowlists the demo sites' loopback ports for as long as it runs. Those
entries are recorded separately, so they never count as drift and `axl settings sync` keeps them.
"""

from __future__ import annotations

import re
from typing import Any

from .config import get_config
from .db import RUNTIME_SETTINGS, all_settings, audit, get_setting, set_setting

JUDGE_OFF = "none"
# Allowlist entries added by `axl serve --with-demo` (keys starting with "_" are internal, not settings).
DEMO_ALLOWLIST_KEY = "_demo_allowlist"
DEMO_SITES_KEY = "_demo_sites"  # {site: base URL} while `axl serve --with-demo` runs


# Second-level labels registries sell under country codes (co.uk, com.au, ac.jp, ...). Not a full public
# suffix list: enough to refuse wildcards that would cover other people's domains.
_REGISTRY_LABELS = {"co", "com", "net", "org", "gov", "edu", "ac", "ltd", "plc", "or", "ne", "go", "gob", "mil",
                    "nhs", "sch", "nom", "biz", "info", "gen", "firm", "ind"}


# Top-level names used only inside private networks: a wildcard over one of them covers no public site.
_PRIVATE_TLDS = {"internal", "corp", "local", "lan", "home", "intranet", "private", "test", "localdomain"}


def _public_suffix_like(domain: str) -> bool:
    labels = [x for x in domain.split(".") if x]
    if len(labels) < 2:
        return not (labels and labels[0] in _PRIVATE_TLDS)  # *.com is out; *.corp (internal names) is fine
    return len(labels) == 2 and len(labels[1]) == 2 and labels[0] in _REGISTRY_LABELS  # *.co.uk


def validate_settings(changes: dict[str, Any]) -> dict[str, Any]:
    """Return cleaned changes, or raise ValueError with a message fit for the user."""
    out: dict[str, Any] = {}
    for k, v in changes.items():
        if v is None:
            continue
        if k not in RUNTIME_SETTINGS:
            raise ValueError(f"unknown setting {k!r}; settable: {', '.join(RUNTIME_SETTINGS)}")
        if k in ("daily_budget_usd", "per_run_budget_usd"):
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"{k} must be a number") from None
            if not 0 <= v <= 100_000:
                raise ValueError(f"{k} must be between 0 and 100000")
        elif k == "data_mode" and v not in ("standard", "local_only"):
            raise ValueError("data_mode must be standard or local_only")
        elif k == "judge_authority" and v not in ("auto", "decisive", "advisory"):
            raise ValueError("judge_authority must be auto, decisive or advisory")
        elif k == "judge_model" and v not in ("auto", JUDGE_OFF):
            from .gateway import GatewayError, split_ref

            if len(str(v)) > 120:
                raise ValueError("judge_model is too long")
            try:
                split_ref(str(v))
            except GatewayError as e:
                raise ValueError(f"{e} (or use 'auto', or 'none' for deterministic checks only)") from None
        elif k == "identify_traffic":
            if not isinstance(v, bool):
                raise ValueError("identify_traffic must be true or false")
        elif k == "allowlist":
            if not isinstance(v, list):
                raise ValueError("allowlist must be a list")
            clean = []
            for h in v:
                h = str(h).strip().lower()
                if not re.fullmatch(r"(\*\.)?[a-z0-9.-]{1,253}(:\d{1,5})?", h):
                    raise ValueError(f"invalid allowlist entry {h!r} (host, *.domain or host:port)")
                if h.startswith("*.") and _public_suffix_like(h[2:].split(":")[0]):
                    raise ValueError(f"allowlist entry {h!r} is too broad: a wildcard must name a domain you "
                                     "control, e.g. *.staging.yourcompany.example (not a public suffix like *.com)")
                clean.append(h)
            v = clean[:200]
        elif k == "default_agents":
            if not isinstance(v, list):
                raise ValueError("default_agents must be a list")
            known = set(get_config().agent_catalog())
            bad = [a for a in v if a not in known]
            if bad:
                raise ValueError(f"unknown agents: {', '.join(bad)}")
        out[k] = v
    return out


def runtime_problems() -> list[str]:
    """Active runtime settings that `axl settings set` would reject (e.g. seeded from a bad axl.yaml)."""
    problems = []
    current = all_settings()
    for key in RUNTIME_SETTINGS:
        if key not in current:
            continue
        try:
            validate_settings({key: current[key]})
        except ValueError as e:
            problems.append(f"{key}: {e}")
    return problems


def _demo_entries() -> list[str]:
    return [str(e) for e in (get_setting(DEMO_ALLOWLIST_KEY, []) or [])]


def config_drift() -> list[tuple[str, Any, Any]]:
    """(key, axl.yaml value, current value) for runtime keys axl.yaml sets that differ from the database."""
    cfg = get_config()
    current = all_settings()
    demo = set(_demo_entries())
    out = []
    for key in RUNTIME_SETTINGS:
        if key in cfg.model_fields_set:
            want = getattr(cfg, key)
            have = current.get(key)
            if key == "allowlist" and isinstance(have, list):
                have = [e for e in have if e not in demo]
            if have != want:
                out.append((key, want, have))
    return out


def sync_from_config(actor: str) -> list[str]:
    changes = validate_settings({k: want for k, want, _ in config_drift()})
    if "allowlist" in changes:  # keep the running demo's entries
        changes["allowlist"] = changes["allowlist"] + [e for e in _demo_entries() if e not in changes["allowlist"]]
    for k, v in changes.items():
        set_setting(k, v)
    if changes:
        audit(actor, "settings.sync_from_config", "settings", None, **changes)
    return sorted(changes)


def allowlist_demo(entries: list[str], actor: str, sites: dict[str, str] | None = None) -> list[str]:
    """Allowlist the demo sites' host:port entries for this `axl serve --with-demo` session.

    Entries a previous session left behind (it was killed before it could clean up) are dropped
    first, so ports that are no longer the demo's don't stay trusted. Returns the entries added.
    """
    stale = set(_demo_entries())
    allow = [e for e in (get_setting("allowlist", []) or []) if e not in stale]
    added = [e for e in dict.fromkeys(entries) if e not in allow]
    set_setting("allowlist", allow + added)
    set_setting(DEMO_ALLOWLIST_KEY, added)
    set_setting(DEMO_SITES_KEY, dict(sites or {}))
    if added or stale:
        audit(actor, "settings.allowlist_demo", "settings", None, added=added, removed=sorted(stale - set(added)))
    return added


def unallowlist_demo(actor: str) -> list[str]:
    """Remove the entries allowlist_demo() added (when `axl serve --with-demo` stops)."""
    ours = set(_demo_entries())
    set_setting(DEMO_SITES_KEY, {})
    if not ours:
        return []
    allow = list(get_setting("allowlist", []) or [])
    set_setting("allowlist", [e for e in allow if e not in ours])
    set_setting(DEMO_ALLOWLIST_KEY, [])
    audit(actor, "settings.allowlist_demo_removed", "settings", None, removed=sorted(ours))
    return sorted(ours)
