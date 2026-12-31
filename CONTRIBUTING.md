<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# Contributing to AX Launchpad

Thanks for helping. The most valuable contributions are usually:

- **scenarios and industry packs** from people who know a domain (banking, retail, insurance, travel, telecom, healthcare)
- **agent adapters** for new computer-use and browser agents
- **deterministic checks** that replace a judge call with code
- **bug reports with a reproducible suite**, ideally against the bundled demo sites

## Scope: experience, not attack

AX Launchpad tests how agents *experience* a site you own. To keep it safe for banks and other
regulated organisations to run, we don't accept features whose purpose is to defeat defences. That
includes:

- stealth or fingerprint spoofing
- impersonating another vendor's agent
- CAPTCHA solving
- proxy rotation
- bypassing bot management
- testing sites without verification

Detecting *that* an agent was blocked, and reporting it, is in scope. Evading the block is not. If
you're unsure, open an issue first.

## Development setup

```bash
git clone https://github.com/rahulr85r/ax-launchpad && cd ax-launchpad
uv sync --extra dev
uv run playwright install chromium
uv run pytest -q                 # about 20 s; integration tests drive a real browser against the demo sites
uv run ruff check src tests
```

Web UI (React + Vite, served by FastAPI from `src/axlaunchpad/web_dist`):

```bash
cd web && npm ci
npm run dev        # proxies /api to http://127.0.0.1:8700 (run `uv run axl serve` alongside)
npm run build      # writes ../src/axlaunchpad/web_dist. Commit the result: the Python package ships it.
```

## Where things live

| Path | What |
|---|---|
| `src/axlaunchpad/spec.py` | Suite YAML schema, packs, includes, `{{ facts.x }}` substitution |
| `src/axlaunchpad/agents/` | Agent adapters (`base.py` has the protocol) |
| `src/axlaunchpad/checks.py` | Deterministic checks |
| `src/axlaunchpad/judge.py` | LLM judge (criteria verdicts plus outcome) |
| `src/axlaunchpad/runner.py` | One job: browser session, agent, evidence, checks, judge |
| `src/axlaunchpad/orchestrator.py`, `worker.py`, `scheduler.py` | Runs, queue, schedules |
| `src/axlaunchpad/scoring.py`, `reports/` | Pass rates, Journey Score, issues, reports |
| `src/axlaunchpad/api/app.py`, `web/` | Control plane API and UI |
| `src/axlaunchpad/packs/*.yaml` | Industry packs |
| `src/axlaunchpad/demo/` | Fictional demo sites and reference scripts |

## Adding an agent adapter

1. Implement the `AgentAdapter` protocol from `agents/base.py`:
   - `available()`: are credentials or a runtime present?
   - `supports(scenario)`
   - `async run(ctx)`, which returns an `AgentResult` (`completed | refused | failed | ...`)
2. Drive the page only through `ctx.session` (a scoped `BrowserSession`), never your own browser, so
   scope rules, evidence and identification headers apply.
3. Ask the customer through `ctx.ask_human()`; the simulated customer answers logins and confirmations.
4. Record a refusal as `AgentResult("refused", ...)`. Never retry with a different model: a refusal is
   a measurement.
5. Register it in `ADAPTERS` in `agents/__init__.py`, add a catalog entry in `config.py`
   (`DEFAULT_AGENTS`), and add tests. Organisations can also load private adapters without forking:
   see "Custom adapters" in docs/WRITING_TESTS.md.

## Adding scenarios or a pack

Packs are YAML in `src/axlaunchpad/packs/`. Every scenario needs:

- a `why` (the business reason, shown in reports)
- a category and tags
- expectations that are checkable with facts (`{{ facts.savings_apy }}`) rather than hard-coded values

Prefer deterministic `checks` over judge-only `expect`. Add facts to the matching
`demo/facts/*.facts.yaml` and, if you can, a reference journey in `demo/reference/` so CI proves
the scenario is passable. `tests/test_packs.py` validates every pack.

## Pull requests

- Keep PRs focused; include tests for behaviour changes.
- Update docs when you change behaviour or configuration.
- By contributing you agree your contribution is licensed under Apache-2.0 (the project licence).
- Never commit real credentials, customer data or screenshots of real accounts. Use the demo sites.

## Reporting security issues

Please use GitHub's private vulnerability reporting ("Report a vulnerability" on the Security tab),
not public issues. See [docs/SECURITY.md](docs/SECURITY.md).
