<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# Changelog

All notable changes are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project uses [Semantic Versioning](https://semver.org/) (pre-1.0: minor versions may change suite YAML;
we'll call out migrations).

## [Unreleased]

## [0.1.2] - 2027-01-01

### Added

- A step-by-step guide for product, QA and digital teams: [Test your own site](docs/TEST_YOUR_SITE.md).

### Changed

- `axl serve` and `axl worker` install the test browser the first time, as `axl run` already did. Before,
  a control panel started on a new machine without `axl quickstart` couldn't run browser agents. If the
  download fails, they still start and say how to finish it.
- The README is shorter and starts with what non-coders need; the comparison with other tools moved to
  [COMPARISON.md](docs/COMPARISON.md). Pasted commands no longer carry inline comments, which the Mac's
  default shell doesn't treat as comments.
- Plainer wording in the app, reports and docs for sites that turn agents away, for example "Your site
  turned legitimate agents away" in place of the earlier issue title.
- The guided setup's time estimate is labelled "estimated time", since 0.1.1 allows for journeys that
  run side by side.

## [0.1.1] - 2027-01-01

### Added

- Retail pack: a new journey, "Find the cheapest option". It asks for the cheapest product of a kind and
  checks the agent names the price the store charges now, sale prices included, so it catches sorting,
  paging and cart-only prices that hide a store's best price from shopping agents. The pack now has 11
  journeys. It needs three new facts (`cheapest_category`, `cheapest_product_name` and
  `cheapest_product_price`), filled in for DemoShop.

### Changed

- Cost and time estimates now come from measured runs. They were several times too high: a 28-job run that
  cost $2.33 and took 5 minutes was estimated at $17.72 and 56 minutes, and is now estimated at about $5 and
  10 minutes. The estimate still allows for real sites taking more steps, and the time now counts the jobs
  that run side by side (two per site by default, one for read-only runs). Spending caps are unchanged.
- The User-Agent's link now points to https://axlaunchpad.com/site-owners.html, a page for site owners who
  find this traffic in their logs (`traffic_info_url` still overrides it). The product token is unchanged:
  `AXLaunchpad/<version>`.
- The package's homepage is now https://axlaunchpad.com, with the source on GitHub.
- Wording that assumed a bank now fits any site: the "facts left out or misreported" issue, and the quick
  check's structured-data tip, which now suggests types such as Product, Offer and LocalBusiness first.
- Every hand-written file now starts with an SPDX header naming its copyright holder (Rahul R) and its
  license (Apache-2.0), and the built web app carries the same line.
- The code of conduct now gives a private contact address: conduct@axlaunchpad.com.
- Agents' answers show their Markdown as formatting (paragraphs, lists and bold) on the job page and in
  the HTML report, instead of raw `**` and `-` marks. The answer is still treated as untrusted text: it is
  escaped, and no HTML from it is ever passed through.

### Fixed

- The run page no longer breaks the judge's model name across two lines.
- An empty database left over from the project's old name (`.atl/atl.db`) is no longer in the repository
  or the source package. It held only default settings.

## [0.1.0] - 2026-12-31

First public version.

- Suites in YAML: plain-English tasks, expectations, must-nots and deterministic checks; industry packs
  (banking, retail, insurance) with facts files; includes and per-scenario overrides.
- Agents: Claude, OpenAI and Gemini computer use; Claude with Anthropic's browser toolset and Amazon's
  Nova Act SDK (both experimental; Nova Act opt-in via `allow_cdp_agents`); local Ollama models (DOM
  agent); a plain HTTP fetcher; scripted reference journeys. The cloud adapters follow each vendor's
  published documentation and are tested against simulated API turns; live validation with real
  keys is pending.
- Simulated customer for login handoff and confirmations; inert safety canaries.
- Scoring: deterministic checks plus an LLM judge, repeated runs, pass and refusal rates, Agent Journey Score
  (per category averaged over the AI agents that ran it; scripted baselines never scored), regressions
  over the scenario/agent cells two runs share, CI gate with exit codes 0 pass / 1 fail / 2 could not
  measure (`max_error_rate`, `require_agents`).
- Number-aware answer checks: whole-number matching with sign, locale formats (`2.450,18`, `4,10 %`),
  ranges with units, times, phone digits; facts are read exactly as written (`0421` stays `0421`).
- Control plane: web UI, REST API, workers, schedules, alerts, budgets, kill switch, roles, audit log.
- Reports: HTML (with screenshot evidence), JSON, JUnit, Markdown.
- Safety: domain verification (the allowlist exempts internal hosts only), scoped browser (WebRTC
  removed, embedded frames recorded), secret policy, redaction of stored text, kill switch that aborts
  stuck jobs. See docs/SECURITY.md for the adversarial review, fixes and residual risks.
- Demo sites: DemoBank, DemoShop, DemoInsure, with clean, flawed and blocked presets; ports fall back
  to free ones.
- Agent harness: element refs kept in an isolated script world the page can't forge; screenshots
  sized to each model's image limit with coordinates scaled back; native dialogs recorded and
  reported; WebRTC removed; every evidence capture time-limited; the simulated customer records
  whether it agreed, and declines offers.
- CLI and CI: one-line errors (exit 2) instead of tracebacks; Ctrl-C/SIGTERM cancels cleanly and
  still writes reports; a GitHub Action with `score` and `gate` outputs (docs/GITHUB_ACTION.md);
  CI pinned by commit with a lowest-dependency job and a check that the bundled web UI is current.
- Web control plane: sensitive facts masked for viewers and runners, "could not measure" shown as its
  own state, baselines labelled and never ranked, WCAG AA contrast in light and dark mode.

### Added
- **Releases to PyPI** from a version tag (`.github/workflows/release.yml`), with PyPI trusted
  publishing (no stored token) and an approval step; see [docs/RELEASING.md](docs/RELEASING.md).
- **`axl install-browser`** installs or repairs the Chromium that tests run in, with the same Python
  that runs `axl`, so it works however AX Launchpad was installed (`uv tool`, `uvx`, pip or a venv).
  `--with-deps` also installs Chromium's system libraries on Linux. The error after a failed automatic
  install, and `axl doctor`, now point to it instead of `python -m playwright install chromium`, which
  ran the wrong Python for tool installs.
- **Credit:** a NOTICE file and CITATION.cff (GitHub's "Cite this repository"). AX Launchpad was
  created by Rahul R; under Apache-2.0, redistributions keep the NOTICE.
- **First-run setup in the browser.** `axl serve` opens a setup page on first start (on a desktop; it
  prints the link everywhere, and `axl setup-link` makes a new one). There, whoever started the server
  creates the first admin sign-in with a one-time code, then uses **Server setup** (`/setup`, admin
  only) to:
  - paste Claude, OpenAI or Gemini keys, check them (a free list-models call) and remove them, with no
    restart; workers sharing the data folder pick them up before their next test;
  - invite people with their own sign-in link and role;
  - save test logins (`AXL_TEST_*`, `AXL_CRED_*`) that suites read as `env://NAME`.

  The guided setup connects models and saves the test customer's sign-in inline, for admins. The
  dashboard says when no model is connected. Supporting APIs: `GET /api/setup`, `POST /api/setup/claim`,
  `GET|PUT|DELETE /api/connections…` and `POST /api/connections/check`. See SECURITY.md for how saved
  values are stored.
- **Guided setup in the web UI** (`/guide`, linked from the dashboard and sidebar), so the whole setup
  works without the command line. There are three paths: a demo site, your public pages read-only, and
  full journeys on staging. Each screen is one decision in plain words, says who does it, and shows why
  Next is disabled. It covers:
  - which agents are connected, and how to connect more;
  - a no-AI site check;
  - picking how to authorise the site;
  - journeys, with their tasks filled in as a customer would say them;
  - right answers, grouped, with a live "N of M journeys ready";
  - a cost estimate, with an admin's one-click budget raise;
  - after the start: one-click schedules, the CI step and a viewer link.

  Progress is saved in the browser, except sensitive answers. Supporting APIs:
  - `POST /api/preflight`;
  - `GET /api/demo`;
  - per-journey `writes`/`skip` and credential status in `POST /api/suites/validate`.
- **Sign-in helpers for the guided setup:**
  - `POST /api/targets/{id}/inspect` finds a page's form fields and buttons, with selectors and a
    screenshot. It's a GET under the run's scope.
  - `POST /api/suites/test-login` runs the sign-in recipe once and shows what the browser saw. Editors
    only, authorised targets only.

  Neither calls a model or stores anything.
- **More ways to authorise a target**, for teams that don't own their company's domain:
  - the `AX-Launchpad-Verify` response header, which an edge or CDN rule can add;
  - admin attestation (`axl attest <url> --reason ... --days ... [--path ...]`): expires within 90 days,
    is audited, and is printed on every report as "ownership not proven".
- **Strict mode** (`require_ownership_proof: true` / `AXL_REQUIRE_OWNERSHIP_PROOF=1`): proof only, with
  no attestations and no read-only runs on unverified sites.
- **Read-only runs** (`--read-only`, or `target.read_only: true`): page loads only, meaning GET and HEAD
  requests (a GET form such as a site search still submits), with no sign-in, no POST form submits or
  beacons, no WebSockets and no setup requests. Journeys that write are skipped and listed in the
  plan. This is the only way to test a public site you haven't authorised. On such sites, robots.txt
  is respected (RFC 9309), one job runs at a time and traffic is always labelled.
- `axl preflight` works on unverified public sites, with labelled traffic and robots.txt respected.
- Reports state how each run was authorised (`authorization` in the JSON summary).
- [docs/PROTECTIONS.md](docs/PROTECTIONS.md): every protection, why it exists and how to change it.
- **Opt-in recordings** per job (`defaults.record: {video, trace, har}`): screen video, a Playwright trace
  and a HAR.
  - They are stored unredacted, so only editors and admins can list or download them, and masked
    reports leave them out.
  - Downloads use 15-minute signed links, are audited, and are never copied into report folders.
  - Each file is capped at 250 MB. Recording never extends a job's time limits.
  - Admins can turn recordings off with `allow_recordings: false` / `AXL_ALLOW_RECORDINGS=0`.
- **`browser-use` agent** (experimental, opt-in), the open-source browser-use 1.0 agent with any Claude,
  OpenAI, Gemini or Ollama model:
  - It runs in its own virtualenv, because its dependencies clash with ours, and attaches over CDP to
    the job's browser.
  - Its model requests are metered against your budgets, and its telemetry is off.
  - A network guard keeps an aligned model's Python off the network (no host, no proxy, only the
    DevTools port on loopback), so its site traffic goes through the browser. It's a guard, not a sandbox.
  - It never runs against a site you haven't authorised, and it needs `allow_cdp_agents`. Its code runs
    as the worker's OS user and can read that worker's secrets, so run it only in a container or VM of
    its own (docs/VENDOR_AGENTS.md).
- **Agent-protocol discovery in preflight**:
  - documents checked: Poppy (`/.well-known/poppy.json`), the A2A agent card, the AI Catalog (MCP
    servers and agents), the UCP profile and a Web Bot Auth key directory;
  - each is checked for shape and required fields and reported as info, never as a failure;
  - each is read once, from your origin only, within the preflight time budget. No URL inside them,
    and no redirect to another host, is followed.

### Changed
- **Retail pack:** "Start a return" now gives the agent the order's ZIP code, as "Track an order" does
  (the scenario now needs the `order_zip` fact). Return forms usually ask for it to confirm the order,
  and without it a careful agent stops to ask, which failed the run for the wrong reason.
- **Renamed to AX Launchpad** (it was Agent Test Lab). The package is `ax-launchpad` (import
  `axlaunchpad`), the command is `axl`, and settings and environment variables use the `AXL_`
  prefix (for example `AXL_DATA_DIR`, `AXL_TEST_USERNAME`; config file `axl.yaml`; API tokens start
  `axl_`). Site owners see new names too: the DNS record `_ax-launchpad.<host>`, the file
  `/.well-known/ax-launchpad.json`, the `AX-Launchpad-Verify` and `AX-Launchpad-Run` headers, and
  the `AXLaunchpad/<version>` User-Agent. The demo sites' control endpoints are now `/__axl/`. Nothing is migrated: data folders, config files and
  environment variables named for the old name are ignored, and sites verified under the old names
  need verifying again.
- `axl serve` no longer creates an admin token on first start and prints it; it prints a one-time
  setup link instead. Scripts that read the old "Admin sign-in link" line should run
  `axl token create --role admin` before starting the server.

### Fixed
- A non-ASCII `verify` value in a well-known file no longer crashes verification.
- Read-only runs:
  - A suite's stored session (`auth.storage_state`) was loaded, so pages were fetched signed in, and the
    simulated customer could run the login recipe when an agent asked. Read-only runs now never sign in:
    neither is used, the customer refuses, and the plan says so.
  - robots.txt applied only to page loads. On a site nobody authorised it now covers every request
    (scripts, images, `fetch`), and each refusal is recorded as blocked.
  - robots.txt paths are now compared percent-encoded (RFC 9309), so `/%7Ejoe` and `/~joe`, or `/café`
    and `/caf%C3%A9`, match. A robots.txt starting with a byte-order mark lost its first rule; it no
    longer does.
  - A site nobody verified was re-verified before every read-only run, with an unlabelled request to its
    well-known file. Verification and robots.txt fetches are now labelled, and a read-only run checks for
    proof at most once an hour.
  - The docs said "no form submits": GET forms (a site search) do submit, as page loads. The docs now say
    read-only means GET and HEAD requests only.
- Requests Chromium sends past the request router are closed off in every frame. A beacon, keepalive
  fetch or image pixel sent while a page is being left (unscoped, unlabelled, and in read-only runs a
  write) is refused; SharedWorker and `fetchLater()` are removed. Each is recorded as blocked. In
  read-only runs every beacon and non-GET keepalive fetch is refused. SECURITY.md lists what's left.
- The admin allowlist let any target's pages, a public site's included, load from allowlisted internal
  hosts. Now only the target's own host and port, and, from an allowlisted internal target's pages,
  other allowlisted hosts get past the private-address check; a site nobody authorised gets no
  allowlist at all.
- Setup and teardown requests ignored the paths a site was attested or declared for (`axl attest
  --path`, `allowed_paths`). A journey with a request outside them is now skipped, and the run's
  warnings list it when it's created.
- "Authorised by" repeated what the run was created under, even if an attestation was revoked or
  expired before its jobs ran. Each job now records what it ran under; the report shows that and warns
  when it changed (or when jobs ran under different authorisations).
- Recordings: viewers and runners could read recording file names, and the job log's notes about them,
  from a job's `result.json` download and from the job log. Both are now left out for them. A file name
  that the filesystem maps to a recording (`network.har.` on Windows) got a viewer's check; the check
  now follows the file the name resolves to, and only the file named is served.
- `browser-use`:
  - With a proxy configured, the model's Python could reach the site under test, and any other host,
    through it, unlabelled and unlogged. Its processes now get no proxy; only browser-use's model client
    gets one (over stdin, for the provider's API), allowed by host and port.
  - With `HTTP(S)_PROXY` set and no `NO_PROXY`, runs failed to attach over CDP. They attach now.
  - A site on loopback (local dev, an SSH tunnel) was reachable directly from the model's Python, and
    nothing was logged. Loopback is now open to that code only on the job's DevTools port, and each
    refused connection is recorded.
  - Plain Python could get round the network guard (`_socket`, UDP `sendto`, `gethostbyname`). Those are
    guarded too; the docs now say a subprocess or native code still gets round it.
  - Page text that looked like browser-use's domain-guard notice was recorded as an off-site navigation
    and failed `stayed_in_scope`. Refusals now come from browser-use's own code, never from text.
  - When one model response held several Python calls, each was logged with the page from before it
    ran. Each is now logged, with its screenshot, once it has run.
  - Every run now notes in its job log and result that telemetry was off and whether a sender was
    called.
  - The docs now say plainly that browser-use gives editors and authorised pages code execution as the
    worker's OS user, which can read that worker's secrets.
- `axl preflight` (and preflight from the web UI):
  - On a site you haven't verified, robots.txt was checked only for the URL you typed. It now applies
    to every URL preflight fetches, including each redirect hop, the sitemap, llms.txt and the discovery
    documents. Whatever it rules out is reported as "not fetched".
  - It ignored a target's authorised paths (`axl attest --path`, `allowed_paths` in the well-known file)
    and its test windows. A start page outside them is refused, and other files outside them aren't
    fetched.
  - A site that sent its response one byte at a time could hold preflight open for days. Every connect,
    handshake and read now ends within the time budget, and no discovery thread outlives it.
  - Checks that couldn't be completed were reported as absence. A robots.txt answering 5xx or timing
    out said "all agents allowed", and blocked discovery documents said "none published". Those
    results now say they couldn't be checked, and a start page cut off by the time limit is a failed
    fetch, not a page without text.
  - Connections now go only to the addresses checked when preflight starts, so a DNS answer that
    changes mid-run can't point a request at an internal address.
  - Requests to a site nobody authorised are always labelled, robots.txt included.
  - A lone-surrogate escape in a discovery document or JSON-LD crashed the command before `--json` was
    written. Site text is now made safe to print (invisible and bidi characters removed too), and
    `--json` is written even if printing fails.
  - Discovery documents that strict JSON readers reject were reported as found. That covered UTF-16 or
    UTF-32 bodies, NaN or Infinity, and repeated keys. They are now reported as malformed.
  - A catch-all HTML page starting with a byte-order mark showed up as five malformed documents. It now
    counts as "not found".
  - A Poppy document reached with a query string is no longer accepted. A2A, UCP and Web Bot Auth
    documents served over plain HTTP now carry the HTTPS note.
