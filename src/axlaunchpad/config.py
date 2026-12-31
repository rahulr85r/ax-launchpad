# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Installation config (axl.yaml + environment).

Bootstrap settings live in ``axl.yaml`` (or the file named by ``AXL_CONFIG``). Runtime
settings an admin changes from the UI (budget, data mode, kill switch, allowlist, judge)
live in the database and are seeded from this file on first start.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

DEFAULT_AGENTS: dict[str, dict[str, Any]] = {
    "claude": {
        "adapter": "claude_cu",
        "model": "claude-opus-5-5",
        "effort": "medium",
        "description": "Claude computer use (Anthropic API): screenshots + mouse/keyboard.",
    },
    "claude-browser": {
        "adapter": "claude_browser",
        "model": "claude-opus-5-5",
        "effort": "medium",
        "experimental": True,
        "description": "Experimental. Claude browser use (Anthropic API browser toolset): reads the page "
                       "structure, fills forms by element. Anthropic's browser-agent toolset, run in our browser.",
    },
    "openai": {
        "adapter": "openai_cu",
        "model": "gpt-6.2-sol",
        "description": "OpenAI computer use (Responses API 'computer' tool).",
    },
    "gemini": {
        "adapter": "gemini_cu",
        "model": "gemini-helium",
        "description": "Gemini computer use (Interactions API, browser environment).",
    },
    "nova-act": {
        "adapter": "nova_act",
        "experimental": True,
        "description": "Experimental, opt-in. Amazon Nova Act SDK driving our browser over CDP (needs "
                       "allow_cdp_agents: true, single-user machines only). Amazon may keep screenshots "
                       "(API-key terms) and bills usage outside AX Launchpad budgets.",
    },
    "browser-use": {
        "adapter": "browser_use",
        "model": "anthropic:claude-opus-5-5",
        "experimental": True,
        "description": "Experimental, opt-in. The open-source browser-use agent (it writes Python against CDP) driving "
                       "our browser over CDP (needs allow_cdp_agents: true, single-user machines only). Runs in its own "
                       "Python environment; its model-written Python runs on the worker host. Telemetry off.",
    },
    "local-dom": {
        "adapter": "dom",
        "model": "ollama:qwen2.5:7b",  # llama3.2 (3B) is too weak to finish journeys
        "vision": False,
        "description": "Open-weight model via Ollama reading the page's accessibility tree. Fully local.",
    },
    "fetcher": {
        "adapter": "fetcher",
        "model": "auto",
        "description": "Text-only fetcher (no JavaScript, no forms): how AI search crawlers read your pages.",
    },
    "demobank-reference": {
        "adapter": "scripted",
        "script": "demo/reference/demobank.yaml",
        "description": "NOT AI. Scripted reference journeys for the bundled DemoBank only: proves the harness "
                       "and checks work with zero model access.",
    },
}

DEFAULT_JUDGE_MODELS = {
    "anthropic": "anthropic:claude-opus-5-5",
    "openai": "openai:gpt-6.2-sol",
    "gemini": "gemini:gemini-helium",
    "ollama": "ollama:qwen2.5:7b",
}


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host: str = "127.0.0.1"
    port: int = 8700
    embedded_workers: int = Field(default=2, ge=0, le=64)
    public_url: str | None = None  # used in alert links


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data_dir: str = ".axl"
    database_url: str | None = None  # default: sqlite:///<data_dir>/axl.db
    # Seeds for runtime settings (editable later in the UI / API):
    daily_budget_usd: float = Field(default=10.0, ge=0)
    per_run_budget_usd: float = Field(default=5.0, ge=0)
    data_mode: Literal["standard", "local_only"] = "standard"
    identify_traffic: bool = True
    judge_model: str = "auto"
    # auto: cloud judges decide, local (Ollama) judges are advisory (flag for review, never fail a run alone)
    judge_authority: Literal["auto", "decisive", "advisory"] = "auto"
    allowlist: list[str] = Field(default_factory=list)
    default_agents: list[str] = Field(default_factory=lambda: ["claude"])
    # Static config:
    server: ServerConfig = Field(default_factory=ServerConfig)
    agents: dict[str, dict[str, Any]] = Field(default_factory=dict)  # merged over DEFAULT_AGENTS
    judge_models: dict[str, str] = Field(default_factory=dict)       # merged over DEFAULT_JUDGE_MODELS
    pricing: dict[str, dict[str, float]] = Field(default_factory=dict)
    ollama_base_url: str = "http://127.0.0.1:11434/v1"
    redact_patterns: list[str] = Field(default_factory=list)
    # What suites may read as credentials (suite authors must not be able to read the server's own secrets)
    secret_env_allowlist: list[str] = Field(default_factory=lambda: ["AXL_TEST_*", "AXL_CRED_*"])
    secrets_dir: str | None = None              # file:// and storage_state must live here (default <data_dir>/secrets)
    vault_allowed_prefixes: list[str] = Field(default_factory=list)  # e.g. ["secret/axl"]
    max_job_attempts: int = Field(default=2, ge=1, le=5)
    browser_sandbox: bool = True  # Chromium OS sandbox for untrusted target pages
    traffic_info_url: str | None = Field(default=None, pattern=r"^https?://[^\s()]{1,200}$")
    # Organisation-wide verification token (also AXL_VERIFY_TOKEN), so CI runners with a fresh database
    # verify against the same DNS TXT / well-known value every time.
    verification_token: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{16,128}$")
    network_type: str = "unknown"  # e.g. "cloud-vm", "corporate", "residential" — shown on every result
    # Agents whose vendor SDK attaches to the browser over the Chrome DevTools Protocol (Nova Act) expose a
    # DevTools port on 127.0.0.1 while a job runs: any local process could attach. Single-user machines only.
    allow_cdp_agents: bool = False
    # Strict mode: only DNS, the well-known file or the verification header prove ownership; admins can't
    # attest a target instead (see docs/PROTECTIONS.md).
    require_ownership_proof: bool = False
    # Suites may ask for unredacted recordings (video, Playwright trace, HAR). Off here = never recorded.
    allow_recordings: bool = True

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).expanduser().resolve()

    @property
    def db_url(self) -> str:
        return self.database_url or f"sqlite:///{self.data_path / 'axl.db'}"

    @property
    def evidence_path(self) -> Path:
        return self.data_path / "evidence"

    @property
    def reports_path(self) -> Path:
        return self.data_path / "reports"

    def agent_catalog(self) -> dict[str, dict[str, Any]]:
        merged = {k: dict(v) for k, v in DEFAULT_AGENTS.items()}
        for name, cfg in self.agents.items():
            merged[name] = {**merged.get(name, {}), **cfg}
        return merged

    def judge_model_for(self, provider: str) -> str | None:
        return {**DEFAULT_JUDGE_MODELS, **self.judge_models}.get(provider)


_EXAMPLE_TOKENS = {"acme-agent-tests-7f3a9c"}  # the value shown in axl.example.yaml


def _load_env_file(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines; never overrides variables already set."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@lru_cache(maxsize=1)
def get_config() -> Config:
    _load_env_file(Path.cwd() / ".env")
    path = Path(os.environ.get("AXL_CONFIG", "axl.yaml"))
    data: dict[str, Any] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"{path} must be a YAML mapping")
        data = loaded
    if os.environ.get("AXL_DATA_DIR"):
        data["data_dir"] = os.environ["AXL_DATA_DIR"]
    if os.environ.get("AXL_DATABASE_URL"):
        data["database_url"] = os.environ["AXL_DATABASE_URL"]
    if os.environ.get("AXL_VERIFY_TOKEN"):
        data["verification_token"] = os.environ["AXL_VERIFY_TOKEN"].strip()
    if (data.get("verification_token") or "").strip() in _EXAMPLE_TOKENS:
        raise ValueError("verification_token is the example value from the docs; choose your own "
                         "(e.g. python -c 'import secrets; print(secrets.token_urlsafe(18))')")
    if os.environ.get("AXL_BROWSER_SANDBOX"):
        data["browser_sandbox"] = os.environ["AXL_BROWSER_SANDBOX"].strip().lower() not in ("0", "false", "no", "off")
    if os.environ.get("AXL_ALLOW_RECORDINGS"):
        data["allow_recordings"] = os.environ["AXL_ALLOW_RECORDINGS"].strip().lower() in ("1", "true", "yes", "on")
    if os.environ.get("AXL_REQUIRE_OWNERSHIP_PROOF"):
        data["require_ownership_proof"] = os.environ["AXL_REQUIRE_OWNERSHIP_PROOF"].strip().lower() in (
            "1", "true", "yes", "on")
    if os.environ.get("AXL_ALLOW_CDP_AGENTS"):  # e.g. a single-use CI runner; see docs/SECURITY.md first
        data["allow_cdp_agents"] = os.environ["AXL_ALLOW_CDP_AGENTS"].strip().lower() in ("1", "true", "yes", "on")
    cfg = Config.model_validate(data)
    if cfg.redact_patterns:
        import re

        from .redact import add_patterns

        for p in cfg.redact_patterns:
            try:
                re.compile(p)
            except re.error as e:
                raise ValueError(f"invalid redact_patterns entry {p!r}: {e}") from None
        add_patterns(cfg.redact_patterns)
    cfg.data_path.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg.data_path, 0o700)
    cfg.evidence_path.mkdir(parents=True, exist_ok=True)
    cfg.reports_path.mkdir(parents=True, exist_ok=True)
    return cfg


def reset_config_cache() -> None:
    get_config.cache_clear()
