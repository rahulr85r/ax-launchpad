<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# The GitHub Action

The action runs one suite with `axl run`, writes the HTML, JSON, JUnit and Markdown reports, adds the
Markdown summary to the job summary, and fails the step when the gate fails. A complete workflow is in
[examples/ci/github-actions.yml](../examples/ci/github-actions.yml).

```yaml
- uses: rahulr85r/ax-launchpad@v0.1.2   # or pin the release's commit SHA
  id: axl
  with:
    suite: axl/suite.yaml
    runs: 2
  env:
    AXL_VERIFY_TOKEN: ${{ secrets.AXL_VERIFY_TOKEN }}
    ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
    AXL_TEST_USERNAME: ${{ secrets.AXL_TEST_USERNAME }}
    AXL_TEST_PASSWORD: ${{ secrets.AXL_TEST_PASSWORD }}
```

It runs on Linux, macOS and Windows runners (GitHub-hosted or self-hosted) and stops with an error on
any other OS. It installs its own Python environment and Chromium; nothing else is needed on the runner.

## Inputs

| Input | Default | What it does |
|---|---|---|
| `suite` | (required) | Path to the suite YAML file. |
| `agents` | the suite's list | Comma-separated agents, e.g. `claude,openai`. |
| `scenarios` | all | Comma-separated scenario ids. |
| `runs` | the suite's | Repetitions per scenario, 1-20. |
| `fail-under` | the suite's gate | Minimum Agent Journey Score, 0-100. Out of range is an input error (exit 2), checked before anything runs. |
| `base-url` | the suite's target | Run the same suite against another environment's origin. |
| `facts` | none | Facts file for that environment; its values win over the suite's. |
| `output-dir` | `axl-report` | Where the reports and evidence go. Earlier results in it are removed first. |
| `package` | empty | Empty: install the action's own checkout with exactly the versions in its `uv.lock`. Or a pip requirement such as `ax-launchpad==0.1.2`, installed with every dependency constrained to that lock (so match the action's version). |
| `python-version` | `3.13` | Python for the tool's environment (3.11-3.13). |
| `browser-sandbox` | `auto` | Chromium's OS sandbox for the pages under test; see [The browser sandbox](#the-browser-sandbox). |

Secrets and settings go in the step's `env:`. GitHub does not pass secrets on its own, so map each one:
`AXL_VERIFY_TOKEN`, the model keys for the agents you use (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
`GEMINI_API_KEY`), and test-account credentials the suite reads as `env://AXL_TEST_*`. Any other `AXL_*`
variable works too, e.g. `AXL_DATABASE_URL` or `AXL_DATA_DIR`. An `axl.yaml` in the working directory (or
`AXL_CONFIG`) is read as usual.

## Outputs

| Output | Values |
|---|---|
| `gate` | `passed`, `failed` or `could-not-measure` (from the exit code below) |
| `score` | The Agent Journey Score, 0-100; empty when none could be computed |
| `exit-code` | `0`, `1` or `2` |
| `report-dir` | The `output-dir` folder |

## Exit codes

| Code | `gate` | Meaning |
|---|---|---|
| 0 | `passed` | Every threshold in the gate held. |
| 1 | `failed` | The agents were measured and missed the gate: the score is below `fail_under`, a scenario is below `min_pass_rate`, or the score dropped more than `max_regression`. |
| 2 | `could-not-measure` | The run broke, so there is no verdict: jobs errored (more than `max_error_rate`), nothing ran, the budget ran out, the run was cancelled (including a job timeout: `axl` cancels cleanly on SIGINT/SIGTERM), the target is not verified, or the input or configuration is invalid (bad suite, facts file, option or `axl.yaml`). The log says which, on one line. |

Treat 1 as "the site or the agents got worse" and 2 as "fix the pipeline". To let a broken run not fail
the build but still flag it, use `continue-on-error: true` on the step and check `steps.axl.outputs.gate`.

## Verification and `AXL_VERIFY_TOKEN`

AX Launchpad only runs against sites you have shown you control. Each database makes its own
verification token per site, and every CI run starts with an empty database, so without an organisation
token every run would ask for a new record. Set one value for your organisation:

1. Pick a token: 16-128 letters, digits, `-` or `_` (e.g. `acme-agent-tests-7f3a9c2e`). It is not a secret
   (DNS is public), but keep it stable.
2. Publish it once per site, either as DNS TXT `_ax-launchpad.<host>  "axl-verify=<token>"` or in
   `https://<host>/.well-known/ax-launchpad.json` as `{"verify": "<token>"}`.
3. Save it as the repository (or organisation) secret `AXL_VERIFY_TOKEN` and map it into every step that
   runs `axl`, including a separate `axl preflight` step.

`axl verify https://<host>` on your machine, with the same `AXL_VERIFY_TOKEN` set, checks the record.
Hosts on a private network can't be verified this way; add them to the `allowlist` setting instead
(`axl` running on the same machine as a loopback demo site needs neither).

## Regression checks need run history

`gate.max_regression` and regression alerts compare a run with the previous measured run of the same
suite against the same site. A fresh database has none, so on a plain GitHub runner the regression check
is skipped and `axl` prints a note saying so. To keep history, either:

- point `AXL_DATABASE_URL` at a shared Postgres (`postgresql+psycopg://...`; install with
  `package: "ax-launchpad[postgres]==0.1.2"`), which also lets the control plane show CI runs; or
- cache the SQLite database file between runs:

  ```yaml
  - uses: actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0
    with:
      path: .axl/axl.db
      key: axl-db-${{ github.run_id }}
      restore-keys: axl-db-
  ```

  The database holds suite definitions (facts included, as written) and results, not screenshots.
  GitHub scopes caches to branches; pull requests can read the default branch's cache.

## The browser sandbox

Target pages are untrusted, so Chromium runs with its OS sandbox on by default. `browser-sandbox: auto`
keeps it on and, where the runner cannot start it, logs a warning and runs without it. GitHub-hosted
Ubuntu runners restrict the unprivileged user namespaces the sandbox needs, so there you will see that
warning; macOS and Windows runners, and most self-hosted Linux runners, keep the sandbox. Set `true` to
fail instead of falling back (recommended on self-hosted runners that reach internal staging sites), or
`false` to turn it off and silence the warning on runners you isolate another way.

## What the action installs

- `astral-sh/setup-uv`, pinned by commit, with a fixed uv version and its cache off. This step runs with
  your step's environment (model keys included), which is why it is pinned.
- AX Launchpad from the action's own checkout, with the exact dependency versions in its `uv.lock`
  (`uv sync --frozen`), into a virtual environment in `$RUNNER_TEMP`. With `package:` set, from PyPI,
  constrained to the same lock.
- Chromium via Playwright (`--with-deps` on Linux, which installs system libraries with `apt`).

Pin the action itself to a release tag or, better, its commit SHA. Dependabot (`github-actions`
ecosystem) keeps SHA pins and their version comments up to date.

## Time and cost

`axl run` prints its estimate (jobs, cost, minutes) before it starts; `--yes` is always passed in CI. Bound
the job with `timeout-minutes`: on timeout GitHub sends SIGINT/SIGTERM, `axl` cancels the run, writes the
reports for what finished, and exits 2. Model spend is capped by `budget_usd` per scenario and the daily
budget (see [ADOPTION.md](ADOPTION.md)).
