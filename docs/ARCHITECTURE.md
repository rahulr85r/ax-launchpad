<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# Architecture

```
            ┌──────────────── control plane (axl serve) ────────────────┐
 Web UI ──► │ FastAPI REST API · token auth + roles · audit log          │
 CLI   ──►  │ suites · targets/verification · schedules (cron, lease)    │
 CI    ──►  │ budgets · kill switch · reports (HTML/JSON/JUnit/MD)       │
            └──────────────┬─────────────────────────────────────────────┘
                           │ runs → jobs (scenario × agent × repetition)
                    ┌──────▼──────┐   SQLite (single node) or Postgres (scale out)
                    │  database   │   optimistic job claims, heartbeats, stale-job requeue
                    └──────▲──────┘
                           │ claim
     ┌─────────────────────┴─────────────────────┐
     │ workers (embedded in serve, or axl worker)  │  per-target concurrency, test windows
     │  runner: verify → scope → browser session   │
     │   ├─ agent adapter (Claude / OpenAI /       │──► model APIs (or Ollama)
     │   │   Gemini computer use, DOM, fetcher)    │
     │   ├─ simulated customer (login, confirm)    │
     │   ├─ evidence: screenshots, DOM, ARIA,      │──► target site (verified origin only)
     │   │   network log, page audit               │
     │   ├─ deterministic checks                   │
     │   └─ LLM judge (different model family)     │
     └─────────────────────────────────────────────┘
```

## Lifecycle of a run

1. **Plan** (`orchestrator.plan`): parse the suite, expand packs with facts, apply include/exclude,
   check agent availability and support (e.g. the fetcher can't log in), estimate jobs, time and cost.
2. **Authorise** (`create_run`): kill switch off, target authorised (DNS TXT / well-known file /
   header / loopback / allowlist / attestation, or a read-only run), daily budget left. Creates a `Run` with a frozen copy of the suite YAML,
   plus one `Job` per scenario × agent × repetition.
3. **Execute** (`worker` → `runner.run_job`): a worker claims a job (respecting the target's
   `max_concurrency`). It re-checks verification and DNS (rebinding guard) and the test window, then
   opens an isolated browser context confined to the target's scope, signs in if needed, and hands
   the task to the agent adapter. The adapter loops: observe (screenshot or accessibility tree) →
   model → actions, until the agent answers, asks the customer, refuses, or hits the step, time or
   budget limit.
4. **Evaluate**: deterministic checks over the trace, then the LLM judge for plain-English
   criteria and outcome classification. Outcome: completed / refused / blocked / failed / error.
   Failure class: wouldn't / couldn't / not allowed.
5. **Finalise** (`maybe_finalize`): the last job to finish computes the summary: matrix, category
   scores, Agent Journey Score, top issues, regressions vs the previous run of the suite, and the
   gate. It writes reports and sends alerts.

## Modules

| Module | Responsibility |
|---|---|
| `spec.py` | Suite/pack format (pydantic), sandboxed fact templating, resolution |
| `verification.py` | Ownership verification, `Scope` (what the browser may load), SSRF guards |
| `browser.py` | Playwright session: routing/blocking, evidence capture, page audit, popups/dialogs |
| `agents/` | Adapters: `claude_cu`, `openai_cu`, `gemini_cu` (computer use), `dom_agent` (any LLM over the accessibility tree), `fetcher`, `scripted` |
| `responder.py` | Simulated customer: login recipe, confirmations, answers |
| `checks.py` / `judge.py` | Deterministic checks / LLM judge with injection hardening |
| `scoring.py` | Matrix, Agent Journey Score (`readiness` field), issues, regressions, gate |
| `budget.py` / `gateway.py` | Pricing, spend ledger, guards / thin model-call layer |
| `db.py` | SQLAlchemy models, queue claims, settings, tokens, audit |
| `api/app.py` | REST API + static UI + embedded workers/scheduler |
| `reports/` | HTML (self-contained), JSON, JUnit XML, Markdown |
| `demo/` | DemoBank, DemoShop, DemoInsure with flaw toggles and presets |

## Extending

- **New agent vendor**: implement the `AgentAdapter` protocol in `agents/base.py` (`available`,
  `supports`, `run(ctx)`) and register it in `agents/__init__.py:ADAPTERS`. Use `ComputerExecutor`
  to execute mouse/keyboard actions with logging, scope enforcement and auditing for free.
- **New model for the DOM agent**: config only. Add `agents: {my-model: {adapter: dom, model: "ollama:qwen2.5:14b"}}` to `axl.yaml`.
- **New check**: add a field to `spec.Check` and a branch in `checks.evaluate`.
- **New pack**: a YAML file in `packs/` (scenarios + facts schema).

## Scaling

- One server process with embedded workers handles a team (SQLite, WAL mode).
- For more throughput: Postgres plus `embedded_workers: 0` on the server, and N `axl worker`
  processes. Claims are optimistic (`UPDATE … WHERE status='queued'`), so any number of workers is
  safe. Stale jobs (no heartbeat for 5 min) are requeued up to `max_job_attempts`.
- Schedules use a DB lease, so running several servers doesn't double-fire.
- Each worker runs one Chromium with an isolated context per job. Budget around 300-500 MB RAM per
  concurrent job.
