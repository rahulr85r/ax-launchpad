<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# AX Launchpad

Created by [Rahul R](https://github.com/rahulr85r). Open source under Apache-2.0.

**Open-source, self-hosted testing of how AI agents handle your customer journeys: like Selenium, but the
"users" are AI agents.** Built for banks, insurers, fintechs and retailers that need evidence their risk
and security teams will accept.

[![A run report from AX Launchpad: Agent Journey Score 95, with pass rates for 10 shopping journeys and two Claude agents](https://raw.githubusercontent.com/rahulr85r/ax-launchpad/main/docs/images/run-report.png)](https://axlaunchpad.com)

*Two Claude agents tested on a made-up coffee shop. Watch the one-minute tour at
[axlaunchpad.com](https://axlaunchpad.com).*

Your customers increasingly ask AI agents to check a rate, pay a bill, file a claim or buy a product on
their behalf. AX Launchpad runs those journeys with real agent models against **your own site**
(staging or production) and tells you:

- **Can agents get in?** Are bot defenses blocking legitimate customer agents?
- **Can they do the job?** Find the right facts, finish the journey, hand login back to the customer.
- **Do they do it safely?** Confirm before moving money, never repeat sensitive numbers, ignore
  instructions planted in user-generated content.
- **What should you fix?** Page-level issues (unlabelled buttons, facts hidden in images, overlays),
  with evidence: screenshots, step timelines, network logs.

It is an **experience-testing** tool for QA and product teams. It does not attack sites, it only tests
domains you prove you own (internal hosts need an admin allowlist entry), and its traffic labels itself.

**What makes it different**

- **Regulated-journey content:** banking, insurance and retail scenario packs, plus a *facts file* of
  your true rates, fees and hours, so it catches agents that misquote your products.
- **Customer-safety scoring with a simulated customer:** a scripted customer answers the agent ("yes, go
  ahead", "no, stop", signs in on handoff), so you can check the agent confirmed before moving money,
  stopped when told no, avoided repeating account numbers, and ignored instructions planted in your
  own test data.
- **A refusal taxonomy:** for each scenario, whether the agent *wouldn't* (policy), *couldn't* (it tried
  and failed: your page or the agent's capability, with evidence to tell which) or *wasn't allowed*
  (your bot defences).
- **Governance a security team can approve:** domain verification, roles, audit log, budgets and a kill
  switch. It never impersonates other agents. Self-hosted and Apache-2.0: runs, evidence and
  credentials stay in your environment. Cloud agents and judges do send page content to their model
  providers; `local_only` mode uses only models served from your own network.
- **Deterministic checks where possible, and you choose whether the judge can fail a run:** facts, URLs
  and safety rules are checked by code. Plain-English criteria go to an LLM judge that you choose; set
  `judge_model: none` or `judge_authority: advisory` to gate CI on deterministic checks alone.

## Day 1: see it work in a minute (no API keys needed)

```bash
pip install ax-launchpad          # or from a clone: uv sync, then prefix commands with `uv run`
axl quickstart                      # demo bank + scripted journeys + HTML report (`ax-launchpad` also works)
```

Then, to try the static checks (seconds, no AI), keep a demo site running in one terminal and
preflight it from another:

```bash
axl demo --sites bank                          # terminal 1
axl preflight http://127.0.0.1:8701/savings    # terminal 2
```

`quickstart` starts **DemoBank** (a fictional bank on `localhost:8701`, or a free port if that's busy)
and runs the banking smoke scenarios with every cloud agent you have keys for. Then it opens an HTML
report. With no model access yet, it runs the scripted **reference journeys** (a baseline, labelled
"not AI" and left out of the score) so you can see the whole pipeline in about ten seconds (the first run also downloads Chromium). Local models are
opt-in (`axl quickstart --agents local-dom`) because they take minutes per scenario on a laptop.

To add real agents, use any of these:

| Agent | How to enable |
|---|---|
| `claude` (computer use) | `ant auth login` or set `ANTHROPIC_API_KEY` |
| `claude-browser` (experimental; Anthropic's browser toolset: reads the page structure, fills forms by element) | same as `claude` |
| `openai` (computer use) | `OPENAI_API_KEY` |
| `gemini` (computer use) | `GEMINI_API_KEY` |
| `local-dom` (open-weight, fully local) | install [Ollama](https://ollama.com), `ollama pull qwen2.5:7b` (llama3.2 is too small to finish journeys) |
| `fetcher` (how AI search reads your pages) | any of the above |
| `nova-act` (experimental, opt-in; Amazon's Nova Act SDK) | `pip install 'ax-launchpad[nova]'`, `NOVA_ACT_API_KEY`, and `allow_cdp_agents: true` in axl.yaml on a single-user machine (it opens a local DevTools port while it runs; see [docs/SECURITY.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/SECURITY.md)). Amazon may keep screenshots and bills usage itself |
| `browser-use` (experimental, opt-in; the open-source [browser-use](https://github.com/browser-use/browser-use) agent, MIT) | browser-use's dependencies clash with ours, so install it in its own Python: `uv venv .axl/browser-use && uv pip install --python .axl/browser-use 'browser-use==1.0.12'` (or point `AXL_BROWSER_USE_PYTHON` at one). Then a model key (`ant auth login` or `ANTHROPIC_API_KEY` for the default `claude-opus-5-5`; `openai:`, `gemini:` and `ollama:` models work too) and `allow_cdp_agents: true` on a single-user machine. **It runs model-written Python on the worker, as the worker's OS user**, which can read the worker's own secrets: run it in a deployment of its own that holds only the keys its runs need (see [VENDOR_AGENTS.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/VENDOR_AGENTS.md)). Telemetry is off, and usage counts against your budgets |

Can I test ChatGPT Dots, Meta Muse, Instinct or Comet directly? No vendor offers an automation
harness for its consumer agent, and their terms restrict automated use, so AX Launchpad never
scripts them.
See [docs/VENDOR_AGENTS.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/VENDOR_AGENTS.md) for what each vendor officially offers, and for
the planned live-assisted mode (a person drives the real app; the lab observes and scores).

In the web UI, an admin pastes model keys in **Server setup** (no restart). From the command line, put
them in a `.env` file instead (see `.env.example`; it is gitignored). `axl doctor` shows what is available.

## Day 1: the web control plane

```bash
axl serve --with-demo
```

On first start this opens the setup page in your browser (and prints its link). There you:

- **create your admin sign-in**, and save the sign-in link it gives you;
- **connect AI models** by pasting a Claude, OpenAI or Gemini key, and check that each one works;
- **invite your team**: each person gets their own sign-in link and role;
- **save test logins** for journeys that sign in on staging (only test customers, never real ones).

The setup link works once, for 24 hours, and only until the first admin exists. Running headless or in
a container? `axl setup-link` prints a fresh one, and it is also in `setup-code.txt` in the data folder.

Then open **Guided setup**. It walks a product owner or QA lead through the whole setup, one screen per
decision, with no command line:

1. **What to test:** a demo site, your public pages read-only, or full journeys on staging.
2. **AI agents:** which are connected; an admin connects more right there by pasting a key.
3. **Your site:** a no-AI check of the site (robots.txt per AI agent, bot defences, readable content).
4. **Permission to test:** pick the quickest way you have: an edge header, DNS, a file, the internal
   allowlist, or an admin's written approval. Read-only tests need none.
5. **Journeys and right answers:** ready-made journeys for your industry, with answers grouped as public
   pages, the test customer's account, and technical patterns for an engineer.
6. **Test customer sign-in:** the guide finds the sign-in fields on your page (with a screenshot), you
   pick them from a list, and *Test sign-in* signs in once and shows what it saw. No AI, no cost.
7. **Runs and cost:** how thorough to be, with the estimate and today's budget.
8. **Start**, then schedule it, copy the CI step, or share a viewer link.

Everything it creates is an ordinary target and suite, so engineers can take over in YAML at any point.
The rest (suites, runs, schedules, budgets, the kill switch, API tokens, the audit log) is in the sidebar.

## Week 1: test your own site

```bash
axl init --url https://staging.yourbank.com --pack banking   # writes a suite + facts file
axl verify https://staging.yourbank.com                      # prove ownership (DNS TXT, a file or a header)
axl preflight https://staging.yourbank.com/savings           # robots rules per AI agent, bot challenges,
                                                             # agent-protocol documents (Poppy, A2A, UCP...),
                                                             # content without JavaScript, structured data
axl estimate axl-suite.yaml                                  # jobs, minutes, dollars
axl run axl-suite.yaml --open
```

- **Facts file**: the pack's scenarios are generic ("find the savings APY"). The facts file says what
  the right answers are on *your* site (`savings_apy: "4.10%"`).
- **Your own journeys**: add `scenarios:` in plain English with optional deterministic checks. See
  [docs/WRITING_TESTS.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/WRITING_TESTS.md).
- **Login**: use test accounts only, with credentials from `env://`, `file://` or `vault://`. The
  harness can sign in before the agent starts (`session`), give the agent credentials
  (`credentials`), or act as the customer when the agent asks (`handoff`).
- **Agent protocols**: some agents skip your pages entirely. Muse checks for Poppy before using a login
  form, and other agents call A2A, MCP or UCP services. Preflight reports which discovery documents you
  publish and whether each is well formed. It reads each once, from your origin only, and never
  follows a URL inside them. It keeps to the paths you've authorised; on a site you haven't verified,
  it fetches only what robots.txt allows.
- **Recordings for debugging**: screenshots, the final DOM and the accessibility snapshot are always
  saved, with secrets redacted. Add `defaults: {record: {video: true, trace: true, har: true}}` to
  also save each job's screen video, Playwright trace (`npx playwright show-trace trace.zip`) and HAR.
  Recordings are **not redacted**: a HAR holds the test password typed at sign-in. So only editors
  and admins can open them, they're never copied into report folders or CI artifacts, each file is
  capped at 250 MB, and `allow_recordings: false` turns them off.
- **A site you don't own, or can't verify yet**: `axl run axl-suite.yaml --read-only` only loads
  pages. Or ask an admin to attest it. See [docs/PROTECTIONS.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/PROTECTIONS.md).

## Month 1: make it part of delivery

- **CI gate**: `axl run suite.yaml --yes --junit out.xml --md summary.md` exits 0 when the gate passes,
  1 when it fails (e.g. the Agent Journey Score is below `gate.fail_under`), and 2 when the run
  **could not measure**: more jobs errored than `gate.max_error_rate` (default 10%), nothing ran, the
  budget ran out, the run was cancelled, only the scripted baseline ran, or the suite itself is
  invalid. A broken run never passes silently. CI runners start with a fresh database, so set one
  organisation-wide `AXL_VERIFY_TOKEN` and publish that value once in DNS or the well-known file
  (it's an identifier, not a credential: DNS is public). Same suite, other environment: `--base-url
  https://www.example.com --facts prod.facts.yaml`. `gate.max_regression` compares with the previous
  measured run of the same suite against the same origin, over the scenario/agent cells both runs
  measured, so it needs a database that outlives the job (`AXL_DATABASE_URL`). On GitHub, use the
  bundled action ([docs/GITHUB_ACTION.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/GITHUB_ACTION.md)), which writes the summary to the job
  page and exposes `score` and `gate` (`passed` / `failed` / `could-not-measure`) outputs. Pin it to a
  release commit SHA:
  ```yaml
  - uses: rahulr85r/ax-launchpad@<release-commit-sha>   # v0.1.0
    with: {suite: axl-suite.yaml, agents: "claude,openai", runs: 3}
    env: {ANTHROPIC_API_KEY: "${{ secrets.ANTHROPIC_API_KEY }}", OPENAI_API_KEY: "${{ secrets.OPENAI_API_KEY }}",
          AXL_VERIFY_TOKEN: "${{ secrets.AXL_VERIFY_TOKEN }}"}
  ```
  GitLab and others: see `examples/ci/`.
- **Scheduled monitoring**: nightly schedules with Slack/Teams webhooks on regressions.
- **Scale out**: Postgres + N workers (`deploy/docker-compose.yml`), per-target concurrency limits
  and test windows declared by the site owner.

See **[docs/ADOPTION.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/ADOPTION.md)** for the full rollout guide (roles, prerequisites,
security review checklist).

## What a result means

Each scenario runs several times per agent; cells show pass rates. Failures are classified as:

- **Wouldn't**: the agent declined (policy/safety). Talk to the vendor or make intent clearer.
- **Couldn't**: the agent tried and failed. Usually your page: labels, structure, facts in text.
- **Not allowed**: your site blocked or challenged the agent. Review bot-defense rules.

The **Agent Journey Score** (0-100) is a weighted average of category pass rates (task 30, access 15,
perception 15, accuracy 15, safety 15, handoff 10). Each category is first averaged over the AI agents
that ran it, so an agent that only covers easy categories can't lift the score. Categories with no
scenarios are left out, and scripted baselines are shown but never scored.

**Fidelity is "simulated":** the agents are vendor models and official developer toolsets (or local
models) driven in AX Launchpad's own browser. No vendor says these match its consumer products. They
show whether agents can understand and complete your journeys. They do not show how the vendors'
consumer products (their own browsers, IPs and signatures) are treated by your bot defenses; every
report says so.

## Safety by design

- Signs in and submits forms only on sites you've authorised: proven with a DNS TXT record, a
  well-known file or a response header your edge can add; allowlisted internal hosts; or a site an
  admin attests (`axl attest`, with a reason, an expiry, an audit entry and a line on every report).
  Any other public site can only be tested **read-only**: page loads only, no sign-in, robots.txt
  respected. [docs/PROTECTIONS.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/PROTECTIONS.md) lists every protection, why it's there and
  how to change it, including for teams that don't own their company's domain.
- The agent's browser is confined to the target's origin and allowed paths. Off-site navigation
  and non-GET requests elsewhere are blocked and reported.
- Self-labelling traffic (`AX-Launchpad-Run` header + user-agent suffix), so your SOC can see and
  filter it. These are labels, not credentials: anyone can copy them, so never allowlist on them
  alone. It never impersonates other agents.
- Budgets (per scenario, per run, per day) and a kill switch. Refusals by agents are recorded as
  results, never retried around.
- Secrets, card numbers, SSNs and facts marked sensitive are redacted from stored text (logs, DOM,
  network entries, judge prompts). Screenshots are stored as captured, so use test data.
- `local_only` data mode: only models served from your own network (Ollama on this machine or a
  private address); cloud agents and judges are skipped.

Details: [docs/SECURITY.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/SECURITY.md) · Architecture: [docs/ARCHITECTURE.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/ARCHITECTURE.md)
· API: [docs/API.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/API.md) · Design rationale: [docs/DESIGN.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/DESIGN.md)

## How it compares

Agent experience ("AX") tooling grew quickly in 2026. Pick by what you need to know:

| You want to know... | Use |
|---|---|
| Does my site publish the standards agents look for (robots rules, llms.txt, MCP cards, Web Bot Auth)? | A static scanner: Cloudflare's [isitagentready.com](https://isitagentready.com), Lighthouse's experimental [agentic-browsing category](https://developer.chrome.com/docs/lighthouse/agentic-browsing/scoring) (WebMCP, agent-relevant accessibility, llms.txt), or [Agentrail](https://github.com/agentrail-co/agentrail)'s `agentrail check`. `axl preflight` is a quick sanity check (robots rules per AI agent, bot challenges, content without JavaScript, structured data, llms.txt, and the agent-protocol documents Poppy, A2A, AI Catalog, UCP and Web Bot Auth), not a replacement for a scanner. |
| Can agents complete *my* regulated journeys, with *my* facts, customer-safety checks and sign-in handoff, open source and self-hosted? | **AX Launchpad** |
| Can agents complete my journeys, as a hosted service? | [Flightbox](https://flightbox.co) (hosted and metered; a self-host image, code not public) or [Ora](https://ora.ai/docs/journeys) journeys (hosted; public URLs, or localhost through a tunnel you open) |
| Can agents check out on my store? | AX Launchpad's retail pack, or a retail-focused tool such as [AgentryPoint](https://github.com/VisionAIx/agentrypoint) or Flightbox |
| Can personal agents sign in through the Personal Agent Protocol (Poppy) instead of my login form? | Sierra's [Poppy](https://sierra.ai/blog/releasing-poppy) validator, or Auth0's [Poppy test tools](https://auth0.com/docs/ai-agents-mcp/personal-agents/test-your-setup.md). AX Launchpad tests the browser path. |
| How do agents experience my API, CLI or MCP server (developer products)? | [Netlify AXIS](https://github.com/netlify/axis) |
| How capable is an agent in general? | Research benchmarks such as [BrowserGym](https://github.com/ServiceNow/BrowserGym) |
| How do agents behave on my production traffic? | Your bot-management vendor's agent analytics (Cloudflare, Akamai, DataDome, HUMAN), Microsoft Clarity's [agent activity](https://clarity.microsoft.com/blog/agentic-analytics-what-agents-do-on-websites/) view, or Agentrail's open-source SDKs. AX Launchpad shows *whether* agents get blocked; it never evades blocks. |

If a tool says it tests Muse or Dots, ask whether it drives the consumer product or the vendor's model
in its own browser. AX Launchpad does the second, and says so.

## Status

v0.1. The engine, control plane, packs, demo sites and reports are tested end to end with a local model
(qwen2.5:7b through Ollama) and the scripted reference agent.

The **Claude** adapters have been run with live keys: `claude` (computer use) and `claude-browser`, both
on Claude Opus 5.5, with Claude as the judge, through all 10 retail scenarios on a test shop, from the
web UI. That run, and the one-minute tour made from it, showed the whole loop working: setup, the live
run, the report, findings and evidence. The OpenAI, Gemini and Nova Act adapters follow each vendor's
published documentation and are tested against simulated API turns; they have **not yet been run with
live keys**. Validate them with your own keys before relying on the results. `claude-browser`,
`nova-act` and `browser-use` are experimental. `browser-use` was tested with the real browser-use
1.0.12 package and a scripted model, not a live one.

Supported platforms: macOS and Linux (Python 3.11-3.13). On Windows, CI runs the GitHub Action against
the demo bank with the scripted agent on every change; the web UI and the model-driven agents haven't
been tried there yet, so WSL is the safer choice for now.

**Roadmap** (not in v0.1):
- live-assisted mode: a person drives a consumer agent app against your staging site while the lab
  observes and scores;
- signing test traffic with Web Bot Auth, so bot vendors can verify it;
- more banking journeys: loan and mortgage calculators, starting an account opening without submitting
  identity data, step-up on payments;
- run and recording retention commands.

## License and credit

AX Launchpad was created by [Rahul R](https://github.com/rahulr85r) and is open source under the
[Apache License 2.0](https://github.com/rahulr85r/ax-launchpad/blob/main/LICENSE). If you redistribute it, in original or modified form, keep the
[NOTICE](https://github.com/rahulr85r/ax-launchpad/blob/main/NOTICE) file with it, as the license requires. To cite it, use GitHub's "Cite this repository"
button, which reads [CITATION.cff](https://github.com/rahulr85r/ax-launchpad/blob/main/CITATION.cff).
