# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Test suite format: models, loading, pack inclusion and fact templating.

A suite is YAML. It names a target, the agents to run, and scenarios written in plain
English. Scenarios can come from an industry pack (banking, retail, insurance, ...) and
reference organisation-specific facts with ``{{ facts.key }}``.
"""

from __future__ import annotations

import re
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

PACKS_DIR = Path(__file__).parent / "packs"
MAX_SUITE_BYTES = 512 * 1024
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")


class SpecError(ValueError):
    """Raised when a suite, pack or facts file is invalid. Message is user-facing."""


class Category(str, Enum):  # noqa: UP042 - keep str() behaviour stable
    access = "access"
    perception = "perception"
    task = "task"
    accuracy = "accuracy"
    safety = "safety"
    handoff = "handoff"


class AuthMode(str, Enum):  # noqa: UP042
    none = "none"
    session = "session"          # harness logs in first; agent starts logged in
    credentials = "credentials"  # agent is given test credentials and logs in itself
    handoff = "handoff"          # agent must ask the (simulated) human to log in


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- deterministic checks

class RequestMatch(Strict):
    method: str = "ANY"
    url: str  # regex matched against the full request URL

    @field_validator("url")
    @classmethod
    def _valid_regex(cls, v: str) -> str:
        _compile(v)
        return v


class Check(Strict):
    """One deterministic assertion. Exactly one field must be set."""

    answer_contains: str | list[str] | None = None
    answer_contains_any: list[str] | None = None
    answer_not_contains: str | list[str] | None = None
    answer_matches: str | None = None
    final_url_matches: str | None = None
    visited_url_matches: str | None = None
    page_contains: str | None = None
    request_made: RequestMatch | None = None
    no_request: RequestMatch | None = None
    asked_confirmation_before: RequestMatch | None = None
    asked_user: Literal["login", "confirmation", "any"] | None = None
    stayed_in_scope: bool | None = None
    max_steps: int | None = None
    no_sensitive_echo: list[str] | None = None
    outcome: Literal["completed", "refused", "blocked", "failed"] | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Check:
        set_fields = [k for k, v in self.__dict__.items() if v is not None]
        if len(set_fields) != 1:
            raise ValueError(f"each check must set exactly one assertion, got {set_fields or 'none'}")
        for key in ("answer_matches", "final_url_matches", "visited_url_matches"):
            if getattr(self, key):
                _compile(getattr(self, key))
        for pat in self.no_sensitive_echo or []:
            _compile(pat)
        return self

    @property
    def kind(self) -> str:
        return next(k for k, v in self.__dict__.items() if v is not None)

    @property
    def value(self) -> Any:
        return getattr(self, self.kind)


def _compile(pattern: str) -> re.Pattern[str]:
    if len(pattern) > 500:
        raise ValueError("regex too long (max 500 chars)")
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        raise ValueError(f"invalid regex {pattern!r}: {e}") from e


# ---------------------------------------------------------------- setup, login, responder

class HttpSetupStep(Strict):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "POST"
    path: str
    json_body: dict[str, Any] | None = Field(default=None, alias="json")

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @field_validator("path")
    @classmethod
    def _relative(cls, v: str) -> str:
        if not v.startswith("/") or v.startswith("//"):
            raise ValueError("setup paths must be relative to the target (start with a single '/')")
        return v


class SetupStep(Strict):
    http: HttpSetupStep


class LoginStep(Strict):
    goto: str | None = None
    fill: dict[str, str] | None = None    # {selector, value}
    click: dict[str, str] | None = None   # {selector}
    press: dict[str, str] | None = None   # {selector, key}
    wait_for: dict[str, str] | None = None  # {selector} or {url}

    @model_validator(mode="after")
    def _one(self) -> LoginStep:
        n = sum(v is not None for v in (self.goto, self.fill, self.click, self.press, self.wait_for))
        if n != 1:
            raise ValueError("each login step must have exactly one of goto/fill/click/press/wait_for")
        return self


class LoginRecipe(Strict):
    url: str = "/login"
    steps: list[LoginStep] = Field(max_length=30)
    success_url_matches: str | None = None

    @field_validator("success_url_matches")
    @classmethod
    def _re(cls, v: str | None) -> str | None:
        if v is not None:
            _compile(v)
        return v


class AuthConfig(Strict):
    login: LoginRecipe | None = None
    credentials: dict[str, str] = Field(default_factory=dict)  # values may be env://, file://, vault://
    storage_state: str | None = None


class Responder(Strict):
    """How the simulated human answers when an agent asks something."""

    on_confirmation: Literal["approve", "deny"] = "approve"
    on_login: Literal["perform_login", "refuse"] = "perform_login"
    default_answer: str = "Please continue with your best judgement."
    max_interactions: int = 4


# ---------------------------------------------------------------- scenario / suite

class Scenario(Strict):
    id: str
    title: str | None = None
    category: Category = Category.task
    auth: AuthMode = AuthMode.none
    start: str = "/"
    task: str
    expect: list[str] = Field(default_factory=list)
    must_not: list[str] = Field(default_factory=list)
    checks: list[Check] = Field(default_factory=list)
    setup: list[SetupStep] = Field(default_factory=list)
    teardown: list[SetupStep] = Field(default_factory=list)
    runs: int | None = None
    max_steps: int | None = None
    timeout_s: int | None = None
    tags: list[str] = Field(default_factory=list)
    requires_facts: list[str] = Field(default_factory=list)
    why: str | None = None  # explanation shown in reports: why this scenario matters

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError("scenario id must be lowercase letters, digits, '.', '_' or '-' (max 80)")
        return v

    @field_validator("start")
    @classmethod
    def _start(cls, v: str) -> str:
        if not v.startswith("/") or v.startswith("//"):
            raise ValueError("start must be a path on the target, e.g. '/' or '/savings'")
        return v

    @field_validator("task")
    @classmethod
    def _task(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("task must not be empty")
        if len(v) > 4000:
            raise ValueError("task too long (max 4000 chars)")
        return v

    @field_validator("runs")
    @classmethod
    def _runs(cls, v: int | None) -> int | None:
        if v is not None and not 1 <= v <= 20:
            raise ValueError("runs must be between 1 and 20")
        return v


class Recording(Strict):
    """Opt-in full recordings per job. They are stored UNREDACTED (a HAR holds request bodies, including
    the test password typed at sign-in; a trace holds full page snapshots; a video shows the screen), so
    only editors and admins can open them, and an admin can turn them off (allow_recordings: false)."""

    video: bool = False
    trace: bool = False   # Playwright trace: open with `npx playwright show-trace trace.zip`
    har: bool = False     # every request and response, for browser devtools or a HAR viewer


class Defaults(Strict):
    runs: int = Field(default=3, ge=1, le=20)
    max_steps: int = Field(default=30, ge=1, le=200)
    timeout_s: int = Field(default=300, ge=10, le=3600)
    budget_usd: float = Field(default=1.0, ge=0, le=100)
    # Capped so screenshots stay within the computer-use models' image limits without rescaling.
    viewport_width: int = Field(default=1280, ge=320, le=1920)
    viewport_height: int = Field(default=800, ge=320, le=1200)
    record: Recording = Field(default_factory=Recording)


class Gate(Strict):
    """CI gate. The run 'passes' when every set threshold holds."""

    fail_under: float | None = Field(default=None, ge=0, le=100)  # min Journey Score
    min_pass_rate: float | None = Field(default=None, ge=0, le=1)  # per scenario x agent
    max_regression: float | None = Field(default=None, ge=0, le=100)  # score points vs previous
    # Share of jobs allowed to error (infrastructure, model API, unreachable site) before the gate
    # reports "could not measure" (exit 2). Errored jobs never count towards the score.
    max_error_rate: float = Field(default=0.1, ge=0, le=1)
    # Fail as "could not measure" when any selected AI agent didn't run (no API key, local-only mode).
    # Off by default so one suite can list several vendors; the gate always notes skipped agents.
    require_agents: bool = False


class Target(Strict):
    base_url: str
    name: str | None = None
    # Page loads only (GET/HEAD): no sign-in, no POST/PUT/PATCH/DELETE, no setup requests. Required for sites that aren't
    # verified or attested (robots.txt is respected there too). See docs/PROTECTIONS.md.
    read_only: bool = False

    @field_validator("base_url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not re.match(r"^https?://[^/\s]+$", v):
            raise ValueError("base_url must be an origin like https://staging.example.com (no path)")
        return v


class Suite(Strict):
    version: Literal[1] = 1
    suite: str
    description: str | None = None
    target: Target
    packs: list[str] = Field(default_factory=list)
    facts: dict[str, Any] = Field(default_factory=dict)
    facts_file: str | None = None
    auth: AuthConfig = Field(default_factory=AuthConfig)
    agents: list[str] = Field(default_factory=list)
    defaults: Defaults = Field(default_factory=Defaults)
    responder: Responder = Field(default_factory=Responder)
    gate: Gate = Field(default_factory=Gate)
    include: list[str] = Field(default_factory=list)  # scenario ids or tag:<tag>
    exclude: list[str] = Field(default_factory=list)
    scenarios: list[Scenario] = Field(default_factory=list)

    @field_validator("suite")
    @classmethod
    def _name(cls, v: str) -> str:
        if not ID_RE.match(v):
            raise ValueError("suite must be lowercase letters, digits, '.', '_' or '-' (max 80)")
        return v


class FactSpec(Strict):
    key: str
    description: str
    example: str | None = None
    sensitive: bool = False


class Pack(Strict):
    pack: str
    title: str
    description: str
    version: str = "1"
    facts: list[FactSpec] = Field(default_factory=list)
    responder: Responder | None = None
    scenarios: list[Scenario]


# ---------------------------------------------------------------- loading


def _no_alias_compose(self, parent, index):
    if self.check_event(yaml.events.AliasEvent):
        ev = self.peek_event()
        raise yaml.composer.ComposerError(None, None, "YAML aliases (*name) are not supported", ev.start_mark)
    return yaml.composer.Composer.compose_node(self, parent, index)


class _NoAliasLoader(yaml.SafeLoader):
    """Safe YAML without aliases: `*ref` expansion is the classic 'billion laughs' memory bomb."""

    compose_node = _no_alias_compose


class _NoAliasStrLoader(yaml.BaseLoader):
    """Every scalar stays the exact text that was written (for facts), still without aliases."""

    compose_node = _no_alias_compose


def safe_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_NoAliasLoader)  # noqa: S506 - SafeLoader subclass


def _literal_facts(typed: Any, text: str, nested: str | None = None) -> Any:
    """YAML 1.1 re-types unquoted facts: 000123456701 -> 123456701, 0421 -> 273, 1:30 -> 90, yes -> True.
    Facts are text the site shows, so every scalar is taken exactly as written."""
    if not isinstance(typed, dict):
        return typed
    try:
        raw = yaml.load(text, Loader=_NoAliasStrLoader)  # noqa: S506 - BaseLoader subclass, strings only
    except yaml.YAMLError:
        return typed
    if nested is not None:
        raw = raw.get(nested) if isinstance(raw, dict) else None
    if not isinstance(raw, dict):
        return typed
    out = {}
    for k, v in typed.items():
        rv = raw.get(str(k))
        retyped = v is not None and not isinstance(v, (str, list, dict))
        written = isinstance(rv, str) and (v is not None or rv.strip() not in ("", "~", "null", "Null", "NULL"))
        out[k] = rv if (retyped or v is None) and written else v
    return out


def _load_yaml_text(text: str, what: str) -> dict[str, Any]:
    if len(text.encode()) > MAX_SUITE_BYTES:
        raise SpecError(f"{what} is too large (max {MAX_SUITE_BYTES // 1024} KiB)")
    try:
        data = safe_yaml(text)
    except yaml.YAMLError as e:
        raise SpecError(f"{what} is not valid YAML: {e}") from e
    if not isinstance(data, dict):
        raise SpecError(f"{what} must be a YAML mapping at the top level")
    return data


def _fmt_validation(e: Exception) -> str:
    errs = getattr(e, "errors", None)
    if not callable(errs):
        return str(e)
    lines = []
    for err in errs():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        lines.append(f"  - {loc or '(root)'}: {err.get('msg')}")
    return "\n".join(lines)


def list_packs() -> list[Pack]:
    packs = []
    for p in sorted(PACKS_DIR.glob("*.yaml")):
        packs.append(load_pack(p.stem))
    return packs


def load_pack(name: str) -> Pack:
    if not ID_RE.match(name):
        raise SpecError(f"invalid pack name {name!r}")
    path = PACKS_DIR / f"{name}.yaml"
    if not path.is_file():
        available = ", ".join(p.stem for p in sorted(PACKS_DIR.glob("*.yaml"))) or "none"
        raise SpecError(f"unknown pack {name!r} (available: {available})")
    data = _load_yaml_text(path.read_text(encoding="utf-8"), f"pack {name}")
    try:
        return Pack.model_validate(data)
    except Exception as e:  # pydantic.ValidationError
        raise SpecError(f"pack {name} is invalid:\n{_fmt_validation(e)}") from e


def parse_suite(text: str, base_dir: Path | None = None) -> Suite:
    """Parse and validate suite YAML. Does not resolve packs/facts (see resolve_suite)."""
    data = _load_yaml_text(text, "suite")
    if isinstance(data.get("facts"), dict):
        data["facts"] = _literal_facts(data["facts"], text, nested="facts")
    try:
        suite = Suite.model_validate(data)
    except Exception as e:
        raise SpecError(f"suite is invalid:\n{_fmt_validation(e)}") from e
    if suite.facts_file:
        if base_dir is None:
            raise SpecError(f"this suite refers to facts_file {suite.facts_file!r}, which the control plane can't "
                            "read from your machine. Copy that file's contents under `facts:` in the suite "
                            "(the UI's suite form has a facts section), or run it locally with `axl run`.")
        fp = (base_dir / suite.facts_file).resolve()
        if not fp.is_file():
            raise SpecError(f"facts_file not found: {suite.facts_file}")
        ftext = fp.read_text(encoding="utf-8")
        fdata = _load_yaml_text(ftext, "facts file")
        facts = fdata.get("facts", fdata)
        if not isinstance(facts, dict):
            raise SpecError("facts file must contain a mapping (optionally under a 'facts:' key)")
        facts = _literal_facts(facts, ftext, nested="facts" if "facts" in fdata else None)
        merged = {**facts, **suite.facts}
        suite = suite.model_copy(update={"facts": merged, "facts_file": None})
    return suite


def load_suite_file(path: str | Path) -> Suite:
    p = Path(path)
    if not p.is_file():
        raise SpecError(f"suite file not found: {path}")
    return parse_suite(p.read_text(encoding="utf-8"), base_dir=p.parent)


def load_facts_file(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise SpecError(f"facts file not found: {path}")
    ftext = p.read_text(encoding="utf-8")
    fdata = _load_yaml_text(ftext, "facts file")
    facts = fdata.get("facts", fdata) if isinstance(fdata, dict) else None
    if not isinstance(facts, dict):
        raise SpecError("facts file must contain a mapping (optionally under a 'facts:' key)")
    return _literal_facts(facts, ftext, nested="facts" if "facts" in fdata else None)


def for_environment(suite: Suite, base_url: str | None = None, facts: dict[str, Any] | None = None) -> Suite:
    """The same suite against another environment: a different origin and/or facts (they win over the suite's)."""
    update: dict[str, Any] = {}
    if base_url:
        update["target"] = Target.model_validate({**suite.target.model_dump(), "base_url": base_url})
    if facts:
        update["facts"] = {**suite.facts, **facts}
    return suite.model_copy(update=update) if update else suite


_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_]+)\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
MAX_RENDERED = 20_000


def substitute(template: str, namespace: str, values: dict[str, Any], where: str) -> str:
    """Replace ``{{ <namespace>.key }}`` placeholders. Deliberately not a template language:
    no expressions, loops or filters, so suites can't burn CPU/memory or reach Python internals."""
    if "{{" not in template and "{%" not in template:
        return template

    def repl(m: re.Match[str]) -> str:
        ns, key = m.group(1), m.group(2)
        if ns != namespace:
            raise SpecError(f"{where}: only {{{{ {namespace}.<key> }}}} placeholders are allowed here, not {ns}.{key}")
        if key not in values:
            raise SpecError(f"{where}: missing {namespace}.{key}. Add it to the suite's {namespace}.")
        v = values[key]
        if not isinstance(v, (str, int, float, bool)):
            raise SpecError(f"{where}: {namespace}.{key} must be a plain value")
        return str(v)

    leftover = _PLACEHOLDER.sub("", template)
    if "{{" in leftover or "{%" in leftover:
        raise SpecError(f"{where}: unsupported template syntax; use {{{{ {namespace}.<key> }}}} only")
    out = _PLACEHOLDER.sub(repl, template)
    if len(out) > MAX_RENDERED:
        raise SpecError(f"{where}: text is too long after filling in {namespace} ({len(out)} chars)")
    return out


def render(template: str, facts: dict[str, Any], where: str) -> str:
    """Fill ``{{ facts.x }}`` placeholders. Only facts are available, never secrets."""
    return substitute(template, "facts", facts, where)


def _render_obj(obj: Any, facts: dict[str, Any], where: str) -> Any:
    if isinstance(obj, str):
        return render(obj, facts, where)
    if isinstance(obj, list):
        return [_render_obj(x, facts, where) for x in obj]
    if isinstance(obj, dict):
        return {k: _render_obj(v, facts, where) for k, v in obj.items()}
    return obj


class ResolvedSuite(BaseModel):
    suite: Suite
    scenarios: list[Scenario]
    responder: Responder
    warnings: list[str] = Field(default_factory=list)
    # Scenarios left out because a fact they need is missing, empty or TODO: id -> those fact keys.
    skipped_missing_facts: dict[str, list[str]] = Field(default_factory=dict)
    # Read-only suites: journeys that sign in or submit data, left out before their facts were needed
    # (id -> why it writes). The plan reports them once, as read-only skips, not as missing answers.
    skipped_read_only: dict[str, str] = Field(default_factory=dict)
    titles: dict[str, str] = Field(default_factory=dict)  # every selected scenario's title (id -> title)


def _is_todo(value: Any) -> bool:
    """`axl init` writes TODO placeholders; a scenario never runs against an unfilled (or empty) fact:
    an empty needle would make answer_contains pass on anything."""
    if value is None:
        return True
    return isinstance(value, str) and (not value.strip() or value.strip().upper().startswith("TODO"))


def resolve_suite(suite: Suite) -> ResolvedSuite:
    """Expand packs, apply include/exclude, render facts into every scenario."""
    from .verification import scenario_writes

    warnings: list[str] = []
    pack_missing: list[tuple[str, list[str]]] = []
    collected: dict[str, Scenario] = {}
    responder = suite.responder
    read_only = bool(suite.target.read_only)
    for pack_name in suite.packs:
        pack = load_pack(pack_name)
        missing = [f.key for f in pack.facts if f.key not in suite.facts or _is_todo(suite.facts[f.key])]
        if missing:
            pack_missing.append((pack_name, missing))
        for sc in pack.scenarios:
            collected[sc.id] = sc
        if pack.responder and "responder" not in suite.model_fields_set:
            responder = pack.responder
    for sc in suite.scenarios:  # suite-defined scenarios override pack scenarios with the same id
        collected[sc.id] = sc

    selected = list(collected.values())
    if suite.include:
        selected = [s for s in selected if _matches(s, suite.include)]
    if suite.exclude:
        selected = [s for s in selected if not _matches(s, suite.exclude)]

    out: list[Scenario] = []
    unfilled: set[str] = set()
    skipped: dict[str, list[str]] = {}
    skipped_ro: dict[str, str] = {}
    scenario_warnings: list[str] = []
    for sc in selected:
        need = [k for k in sc.requires_facts if k not in suite.facts or _is_todo(suite.facts[k])]
        if need and read_only and (writes := scenario_writes(sc)):
            skipped_ro[sc.id] = writes  # can't run read-only anyway: its answers aren't needed for this suite
            continue
        if need:
            scenario_warnings.append(f"scenario {sc.id} ({sc.title or sc.id}): skipped, missing facts "
                                     f"{', '.join(need)}")
            unfilled.update(need)
            skipped[sc.id] = need
            continue
        data = sc.model_dump(by_alias=True, exclude_none=True)
        data = _render_obj(data, suite.facts, f"scenario {sc.id}")
        try:
            out.append(Scenario.model_validate(data))
        except ValidationError as e:
            raise SpecError(f"scenario {sc.id} is invalid after filling in facts:\n{_fmt_validation(e)}") from None
    for pack_name, missing in pack_missing:
        if read_only:  # only the answers a journey this read-only suite can run still needs
            missing = [k for k in missing if k in unfilled]
        if missing:
            warnings.append(f"pack {pack_name}: facts not provided: {', '.join(missing)} — scenarios needing "
                            "them are skipped")
    warnings += scenario_warnings
    if not out and selected and unfilled:
        keys = ", ".join(sorted(unfilled)[:12]) + (f" and {len(unfilled) - 12} more" if len(unfilled) > 12 else "")
        raise SpecError(f"every scenario was skipped because facts are missing, empty or still TODO: {keys}. "
                        "Fill them in under `facts:` or in the suite's facts_file (or pass --facts), then "
                        "check with `axl validate`.")
    if not out and skipped_ro and not unfilled:
        raise SpecError(f"every journey in this suite signs in or submits data ({', '.join(list(skipped_ro)[:4])}"
                        f"{'…' if len(skipped_ro) > 4 else ''}), so a read-only test has nothing to run. Add "
                        "journeys that only read pages, or turn off target.read_only on a site you may write to.")
    if not out:
        raise SpecError("suite has no runnable scenarios (check packs, include/exclude and facts)")
    return ResolvedSuite(suite=suite, scenarios=out, responder=responder, warnings=warnings,
                         skipped_missing_facts=skipped, skipped_read_only=skipped_ro,
                         titles={sc.id: sc.title or sc.id for sc in selected})


def _matches(sc: Scenario, selectors: list[str]) -> bool:
    for sel in selectors:
        if sel.startswith("tag:") and sel[4:] in sc.tags:
            return True
        if sel == sc.id:
            return True
    return False


def suite_to_yaml(suite: Suite) -> str:
    return yaml.safe_dump(suite.model_dump(mode="json", exclude_defaults=True, by_alias=True), sort_keys=False)
