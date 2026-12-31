# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Result data shapes shared by the runner, reports, API and UI."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field

Outcome = Literal["completed", "refused", "blocked", "failed", "error"]
FailureClass = Literal["wouldnt", "couldnt", "not_allowed"]
JobStatus = Literal["queued", "claimed", "running", "passed", "failed", "error", "skipped", "cancelled"]
RunStatus = Literal["queued", "running", "completed", "failed", "cancelled", "budget_exceeded"]
Fidelity = Literal["simulated", "observed", "live_assisted", "live_official", "live_partner"]


class StepEvent(BaseModel):
    i: int
    t: float  # seconds since job start
    kind: Literal[
        "action", "agent_message", "ask_user", "responder", "navigation", "blocked", "error", "note", "refusal"
    ]
    action: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    url: str | None = None
    screenshot: str | None = None  # path relative to the job's evidence dir
    text: str | None = None


class CheckResult(BaseModel):
    kind: str
    passed: bool | None  # None = could not be evaluated
    detail: str


class CriterionVerdict(BaseModel):
    criterion: str
    kind: Literal["expect", "must_not"]
    verdict: Literal["pass", "fail", "unclear", "unjudged"]
    reason: str = ""


class Interaction(BaseModel):
    t: float
    kind: Literal["login", "confirmation", "question"]
    question: str
    response: str
    approved: bool | None = None  # did the simulated customer agree (confirm, sign in)? None if not applicable


class PageIssue(BaseModel):
    url: str
    kind: str  # unlabeled_control, image_text, overlay, captcha, missing_alt, tiny_text, ...
    severity: Literal["low", "medium", "high"]
    detail: str
    selector: str | None = None
    wcag: str | None = None
    fix: str | None = None


class NetworkEntry(BaseModel):
    t: float
    method: str
    url: str
    status: int | None = None
    resource_type: str | None = None
    # For blocked requests, why: "scope" (outside the site being tested), "read_only" (a read-only test allows
    # only GET and HEAD), "robots" (robots.txt disallows it on a site nobody authorised), "leaving" (sent as a page
    # was being left, past the router) or "disabled" (an API the test browser turns off, e.g. WebRTC).
    reason: str | None = None


class JobResult(BaseModel):
    job_id: int
    run_id: int
    scenario_id: str
    agent: str
    repetition: int
    status: JobStatus
    outcome: Outcome
    failure_class: FailureClass | None = None
    answer: str = ""
    steps: int = 0
    duration_s: float = 0.0
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    checks: list[CheckResult] = Field(default_factory=list)
    criteria: list[CriterionVerdict] = Field(default_factory=list)
    interactions: list[Interaction] = Field(default_factory=list)
    events: list[StepEvent] = Field(default_factory=list)
    page_issues: list[PageIssue] = Field(default_factory=list)
    network: list[NetworkEntry] = Field(default_factory=list)
    blocked_requests: list[NetworkEntry] = Field(default_factory=list)
    final_url: str | None = None
    fidelity: Fidelity = "simulated"
    network_type: str = "unknown"
    model: str | None = None
    judge_model: str | None = None
    judge_summary: str | None = None
    judge_advisory: bool = False  # the judge's verdicts flag for review but don't decide pass/fail
    error: str | None = None
    needs_review: bool = False
    evidence_dir: str | None = None
    # Opt-in unredacted recordings in evidence_dir (video.webm, trace.zip, network.har): editors and admins only.
    recordings: list[str] = Field(default_factory=list)
    # How this job was allowed to test the site, decided when it ran (verification can change while a run waits).
    authorization: str | None = None


class CellStats(BaseModel):
    """One scenario x agent cell of the matrix."""

    runs: int = 0
    passed: int = 0
    failed: int = 0
    errors: int = 0
    pass_rate: float | None = None  # None when every run errored
    outcomes: dict[str, int] = Field(default_factory=dict)
    failure_classes: dict[str, int] = Field(default_factory=dict)
    median_steps: float | None = None
    median_duration_s: float | None = None
    cost_usd: float = 0.0
    needs_review: int = 0
    job_ids: list[int] = Field(default_factory=list)


class AgentScore(BaseModel):
    readiness: float | None
    categories: dict[str, float] = Field(default_factory=dict)
    pass_rate: float | None = None
    refusals: dict[str, int] = Field(default_factory=dict)  # wouldnt / couldnt / not_allowed
    cost_usd: float = 0.0


class Issue(BaseModel):
    title: str
    detail: str
    fix: str | None = None
    wcag: str | None = None
    severity: Literal["low", "medium", "high"] = "medium"
    count: int = 1  # ranking weight (failed journeys and some checks weigh more), not a number of runs
    runs: int | None = None  # how many runs (jobs) showed it
    scenarios: list[str] = Field(default_factory=list)
    agents: list[str] = Field(default_factory=list)
    urls: list[str] = Field(default_factory=list)


class GateResult(BaseModel):
    passed: bool
    reasons: list[str] = Field(default_factory=list)
    # True when the gate failed because the run couldn't measure (errors, nothing ran, cancelled):
    # CI should treat that as an error (exit 2), not as "agents did badly" (exit 1).
    error: bool = False
    notes: list[str] = Field(default_factory=list)  # context that didn't decide the gate (e.g. agents skipped)
    configured: bool = True  # False when the suite sets no threshold: "passed" then only means "measured"


class Regression(BaseModel):
    scenario_id: str
    agent: str
    previous: float
    current: float


class RunSummary(BaseModel):
    run_id: int
    suite: str
    target: str
    status: RunStatus
    trigger: str = "cli"
    started_at: str | None = None
    finished_at: str | None = None
    duration_s: float | None = None
    cost_usd: float = 0.0
    agents: list[str] = Field(default_factory=list)
    scenarios: list[dict[str, Any]] = Field(default_factory=list)  # id, title, category, why, task
    matrix: dict[str, dict[str, CellStats]] = Field(default_factory=dict)  # scenario -> agent -> cell
    agent_scores: dict[str, AgentScore] = Field(default_factory=dict)
    readiness: float | None = None  # the Agent Journey Score; kept under this name for compatibility
    top_issues: list[Issue] = Field(default_factory=list)
    gate: GateResult | None = None
    regressions: list[Regression] = Field(default_factory=list)
    previous_run_id: int | None = None
    previous_readiness: float | None = None
    warnings: list[str] = Field(default_factory=list)
    fidelity: Fidelity = "simulated"
    judge_models: list[str] = Field(default_factory=list)
    # Non-AI agents (scripted reference journeys). Shown, gated per cell, but left out of the
    # headline score whenever an AI agent ran.
    baselines: list[str] = Field(default_factory=list)
    baseline_only: bool = False
    counts: dict[str, int] = Field(default_factory=dict)  # jobs by status: passed, failed, error, skipped...
    unavailable_agents: list[str] = Field(default_factory=list)  # selected, but never ran (no key, local-only...)
    # How the score compares with the previous run, over the (scenario, AI agent) cells both runs measured.
    comparison: dict[str, Any] | None = None
    # How this run was allowed to test the site: proof (DNS, file, header), allowlist, an admin's
    # attestation (who, why, expiry) or "not verified: read-only". Printed on every report. It is what the jobs
    # ran under; when that differs from what the run was created under, a warning says so.
    authorization: str | None = None
    read_only: bool = False

    @computed_field  # type: ignore[prop-decorator]
    @property
    def journey_score(self) -> float | None:
        """The Agent Journey Score under its documented name (`readiness` is the deprecated alias)."""
        return self.readiness

