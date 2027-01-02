<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# Vendor agents: what can be tested, and how

Browsers have WebDriver (chromedriver, safaridriver): an official, documented way to automate them.
Consumer AI agents have no equivalent. As of December 2026 no vendor documents a way to drive its
consumer agent automatically against your own site, and their terms restrict automated use.
AX Launchpad only uses paths that vendors document and permit.

## What we integrate

| Agent in the catalog | What it is | Runs in | Fidelity |
|---|---|---|---|
| `claude` | Claude computer use (`computer_toolset_20260801`) | our sandboxed browser | simulated |
| `claude-browser` (experimental) | Claude with Anthropic's browser toolset (`browser_toolset_20260801`): accessibility tree, element refs, `find`, `form_input` | our sandboxed browser | simulated |
| `openai` | OpenAI Responses API `computer` tool | our sandboxed browser | simulated |
| `gemini` | Gemini computer use | our sandboxed browser | simulated |
| `nova-act` (experimental, opt-in) | Amazon's Nova Act SDK (`pip install 'ax-launchpad[nova]'`, `allow_cdp_agents: true`, `NOVA_ACT_API_KEY`) | our sandboxed browser, attached over CDP | simulated |
| `browser-use` (experimental, opt-in) | the open-source browser-use agent (1.0.x, MIT): the model writes Python that drives Chrome over CDP, with any Claude, OpenAI, Gemini or Ollama model (`allow_cdp_agents: true`, its own virtualenv) | our sandboxed browser, attached over CDP | simulated |
| `local-dom` | any open-weight model through Ollama | our sandboxed browser | simulated |

"Simulated" means the vendor's own models and toolsets run in AX Launchpad's browser, under its
scope rules. They show how well agents can understand and complete your journeys. They don't prove
how a vendor's consumer product, with its own network, IP ranges and signatures, is treated by
your site. No vendor states that these API agents are the same as their consumer agents,
and reports never claim it.

### How scope is kept for each

- **Computer use and the browser toolset:** every action runs in our Playwright session. The
  browser toolset API doesn't filter the URLs Claude opens, so our `navigate` handler checks scope
  and refuses non-http(s) schemes. The session's network rules re-check every request and redirect.
- **Nova Act:** the job gets a dedicated Chromium whose default context *is* the job's context,
  exposed on a DevTools endpoint on 127.0.0.1. Nova Act attaches there (`cdp_endpoint_url`, and
  `cdp_use_existing_page` from the SDK source), so our routing, identification header and recorders
  apply to all it does, including pages it opens itself. Its `state_guardrail` repeats the scope
  check inside the SDK, and stops the SDK when the run is cancelled or the kill switch is on.
- **browser-use:** like Nova Act, it attaches over CDP to the job's dedicated Chromium
  (`Browser(cdp_url=...)`), so our routing, redirect checks, identification header and recorders apply
  to every page it loads. Its `allowed_domains` repeats the scope inside browser-use, and each attempt
  it refuses is recorded as blocked (as browser-use's own code reports it, so page text that looks like
  a refusal is never counted). A network guard in every Python process browser-use starts (the one that
  runs the model's code included) keeps that code from connecting to the site, or anywhere else, directly:
  - no host is allowed, and on loopback only the job's DevTools port, so a site on this machine (local
    dev, an SSH tunnel to staging) isn't reachable either;
  - those processes get no proxy. If you configure one (`HTTPS_PROXY`), only browser-use's own model
    client uses it, for your provider's API, and its guard allows that proxy's host and port, not the
    rest of that host.

  Each attempt the guard refuses is recorded as blocked. An aligned model's site traffic (its
  `http_get` and `urllib` calls too) therefore goes through the browser. The guard isn't a sandbox,
  though: see below.
- **The DevTools port is not authenticated.** While a Nova Act or browser-use job runs, any process on the same
  machine can find the port and attach to that browser (cookies of the test customer, the signed-in
  page, downloads). That's why `nova-act` needs `allow_cdp_agents: true`, which you should set only
  on a machine no one else uses (not a shared CI runner or a multi-tenant VM). See SECURITY.md.

### Nova Act: read before enabling

- With API-key authentication, Amazon's terms let it collect interaction data, including
  in-browser screenshots, to improve its services. Use test data and test customers only. Nova Act
  is unavailable in `local_only` data mode.
- Usage is billed by Amazon. It is not counted in AX Launchpad's budgets or estimates (the plan
  warns about this); `max_steps` and `timeout_s` bound it, and an exhausted daily budget blocks runs
  that include it.
- Amazon asks custom browsing environments to keep `NovaAct` in the user agent. We do, next to our
  own `AXLaunchpad/…` token.
- Nova Act's own trace files aren't redacted by AX Launchpad, so they're written to a temporary
  folder and deleted after each job. Our own evidence (redacted) is kept as usual.

### browser-use: read before enabling

**Where the model's code runs**
- browser-use 1.0 has the model write Python, and **that Python runs on the worker host as the
  worker's OS user**. What it writes is steered by the suite's task text and by every page it reads.
  So **enabling browser-use gives every editor, and every page on a site you've authorised, code
  execution as the worker's OS user.**
- That code can read whatever that user can, including the AX Launchpad worker's own environment
  (`ps eww` on macOS, `/proc` on Linux): your model provider keys, the test credentials suites use
  (`env://`), the database URL and any vault token. AX Launchpad doesn't hand these to browser-use:
  - its processes get a minimal environment (no keys, tokens, `AXL_` settings, database URL or proxy),
    and the one provider key it needs arrives over stdin, never in an environment;
  - it gets a private temporary working folder;
  - it gets the network guard above.

  These keep secrets out of browser-use's environment and output, but code running as the same OS user
  can still read them.
- The guard is not a sandbox. Any subprocess that doesn't load it (`python -I`, `curl`), native code,
  or Python that digs out the unpatched socket type gets round it.
- **Run browser-use only where it's alone**: its own container or VM, holding only what those runs
  need (the one provider key, the test credentials of the suites that use it, a database of its own).
  Treat everything that machine can read or reach as available to your editors and to the pages they
  test. A container that also runs the server or your other workers doesn't help.
- Workers don't yet take jobs by agent: any worker can claim a browser-use job, and one without
  browser-use skips it. So keep browser-use out of your shared deployment. Run those suites with
  `axl run` (for example in a CI job), or with a separate server and worker, in that container or VM.
- It never runs against a site you haven't verified, allowlisted or attested, so it's skipped in
  read-only runs on other sites.

**Installing it**
- It can't be installed alongside AX Launchpad, because every release pins dependencies we can't
  share. So it runs in its own virtualenv: `uv venv .axl/browser-use && uv pip install --python
  .axl/browser-use 'browser-use==1.0.12'`.
- Only the admin chooses that interpreter (`AXL_BROWSER_USE_PYTHON`, or `python:` under the agent in
  axl.yaml), never a suite.

**What it never does**
- Telemetry is off. browser-use's and browser-harness's PostHog telemetry are disabled in the
  environment and replaced in code, and the update check, model preflight and Browser Use login are off.
- It never uses Browser Use's cloud browsers, its hosted `bu-` models, its judge or its web search.
- Each run's job log and result notes say that telemetry was off and whether a telemetry sender was
  called. None should be: if one is, it's blocked and the run says so. If browser-use exits before it
  can report, the note says that instead.

**Limits, budgets and the customer**
- Every model request waits for AX Launchpad first, so `max_steps`, `timeout_s`, cancel, the kill
  switch and budgets stop it.
- Its token usage is priced and counted in your budgets, not billed elsewhere.
- browser-use counts one step per model request and allows one final turn to deliver the answer.
- Mid-run questions to the customer go through an `ask_customer` tool.
- browser-use's own judge, highlighting and screenshots aren't used. AX Launchpad logs each Python
  cell once it has run, with a screenshot of the page it left. When one model response holds several
  cells, each one is logged with its own page.

## What exists for consumer agents (December 2026)

Live-assisted mode is **planned, not yet built** (v0.1 ships simulated runs only).

| Product | Automation for third parties | Signs its traffic? | How it could be tested (planned) |
|---|---|---|---|
| ChatGPT agent / Dots | none; the terms prohibit automatically or programmatically extracting Output | yes: Web Bot Auth (`Signature-Agent: "https://chatgpt.com"`) | live-assisted |
| Meta Muse | none (the Meta Model API is model access; a computer-use cookbook exists, no consumer-agent automation) | partly: some traffic carries `Signature-Agent: https://muse.ai` (reported by Arcjet and DataDome, not documented by Meta); plain Chrome UA; no IP list. Checks for the Personal Agent Protocol (Poppy) first | live-assisted |
| Instinct | none (invite-only, used over messaging) | none found | live-assisted |
| Perplexity Comet | none; terms ban bots and scripts | no | live-assisted (unverifiable) |
| Chrome auto browse / Gemini (incl. Gemini Spark) | enterprise policies only (allow/block URLs) | cloud agents: `Google-Agent` UA, published IPs, experimental Web Bot Auth | live-assisted |
| Copilot Cowork (Edge's agentic browsing moved here) | none | no; inherits the user's browser | live-assisted (unverifiable) |
| Claude in Chrome | interactive only | runs in the user's own Chrome; no published identifier found | live-assisted (unverifiable) |
| Claude Duet (Anthropic-hosted browser) | none | `Claude-Agent` user-agent token plus IPs at `claude.com/.well-known/sail`; Anthropic warns the token can be copied, so verify the IP | live-assisted |
| Opera Neon, Dia, Genspark, Brave Leo, Siri | none found | none found | live-assisted (unverifiable) |

Attaching Playwright or CDP to an AI browser's debugging port to drive its built-in assistant is
technically possible for some of these, but undocumented and against their terms. AX Launchpad
doesn't do it and won't accept contributions that do (see CONTRIBUTING.md).

**Live-assisted (planned)**: a person runs the real app against your staging site while Agent Test
Lab observes, then records the outcome with the same scoring. Where a vendor signs its requests
(Web Bot Auth) or publishes its IP ranges, the observer will confirm the traffic really came from
that agent; agents that look like ordinary browsers can't be verified. Until it ships, you can run
the real apps by hand against your staging site and compare with the simulated results.

**Commerce sandboxes** (ChatGPT developer mode with the Agentic Commerce Protocol sandbox, Google's
Universal Commerce Protocol sandbox) test your checkout API, not your website. They're worth using
alongside this tool if you sell through agents.

**Personal Agent Protocol (Poppy) and other protocol paths:**
- Personal agents such as Muse reportedly check for Poppy before using a site's login form. If your
  `/.well-known/poppy.json` is valid, they may sign in through Poppy delegation (OAuth) instead. In
  that case, the browser journey AX Launchpad runs isn't the path those agents take.
- Agents that speak A2A, MCP (found through an AI Catalog) or UCP may likewise call your services
  instead of loading your pages.
- `axl preflight` lists which of these discovery documents your site publishes and whether each is well
  formed. MCP has no well-known path of its own, and the AI Catalog is still a v0.9 release candidate.
  Preflight reads each document once, from your own site only, and never follows a URL inside it. It
  keeps to the paths you've authorised; on a site you haven't verified, it fetches only what robots.txt
  allows.
- AX Launchpad tests the browser path. To test Poppy itself, use Sierra's validator
  (<https://personalagentprotocol.org/kit/company>) or `auth0 poppy doctor <domain>`.

## Not integrated, and why

- **Perplexity Agent API browser:** Chromium runs in Perplexity's sandbox and no origin control is
  documented, so scope can't be enforced.
- **OpenAI Agents API hosted browser (beta):** runs in OpenAI's browser, so we'd lose our evidence
  and identification. It does offer per-origin approval events; a "vendor-hosted, origin-gated"
  adapter may follow once the API is out of beta.
- **Copilot Studio computer use:** enterprise setup; a candidate for partner mode.

## Sources (checked December 2026)

Vendor offerings change quickly; check each vendor's documentation before relying on a row.

- Anthropic browser toolset: <https://platform.claude.com/docs/en/agents-and-tools/tool-use/browser-use-tool>
- Anthropic computer toolset: <https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool>
- Amazon Nova Act SDK (README: CDP, guardrails, disclosures; `cdp_use_existing_page` in `src/nova_act/nova_act.py`): <https://github.com/aws/nova-act>
- OpenAI agent traffic signing: <https://developers.openai.com/commerce/agent-access>
- OpenAI computer use and Agents API: <https://developers.openai.com/api/docs/guides/tools-computer-use>
- Google user-triggered fetchers and IP ranges: <https://developers.google.com/crawling/docs/crawlers-fetchers/google-user-triggered-fetchers>
- Chrome Gemini act-on-web policies: <https://support.google.com/chrome/a/answer/16291696>
- Google UCP checkout sandbox: <https://developers.google.com/merchant/3p/guides/ucp/checkout/sandbox-testing>
- Perplexity terms of service: <https://www.perplexity.ai/hub/legal/terms-of-service>
- Perplexity Agent API browser: <https://www.perplexity.ai/hub/blog/introducing-the-browser-in-the-agent-api>
- Copilot Studio computer use: <https://learn.microsoft.com/en-us/microsoft-copilot-studio/configure-where-computer-use-runs>
- Copilot Cowork (Browse with Copilot moved): <https://support.microsoft.com/en-us/microsoft-copilot/browse-with-copilot>
- Anthropic hosted browsers (Claude-Agent token, IP list): <https://support.claude.com/en/articles/18234133>
- Meta Model API: <https://developer.meta.com/ai/products/meta-model-api/>
- Detecting Muse (Arcjet): <https://arcjet.com/learn/how-to-detect-metas-muse-ai-agent>
- OpenAI terms of use: <https://openai.com/policies/row-terms-of-use/>
- Personal Agent Protocol (Sierra): <https://sierra.ai/blog/releasing-poppy>
- Poppy test tools (Auth0): <https://auth0.com/docs/ai-agents-mcp/personal-agents/test-your-setup.md>
