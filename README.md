<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# AX Launchpad

Created by [Rahul R](https://github.com/rahulr85r).

**See your website the way AI agents do.** AX Launchpad sends AI agents to do your customers' tasks on your
own site, such as finding a price, comparing fees or checking out, and assesses the whole experience. It's
like automated UI testing, where the users are AI agents. Free, open source and self-hosted.

[![A run report from AX Launchpad: Agent Journey Score 95, with pass rates for 10 shopping journeys and two Claude agents](https://raw.githubusercontent.com/rahulr85r/ax-launchpad/main/docs/images/run-report.png)](https://axlaunchpad.com)

*Two Claude agents tested on a made-up coffee shop. Watch the one-minute tour at
[axlaunchpad.com](https://axlaunchpad.com).*

It tells you:

- **Can agents read your pages?** Your products, prices and policies, as a customer's agent sees them.
- **Can they do the job?** Find the right facts, finish the journey, hand sign-in back to the customer.
- **Do they do it safely?** A simulated customer answers them, so you see whether they ask before paying,
  stop when told no, keep account numbers to themselves and ignore instructions planted in reviews.
- **What should you fix?** Unlabelled buttons, facts shown only in images, overlays, with screenshots and
  step-by-step evidence.

It only does what a customer's agent would do. It signs in or submits forms only on sites you're authorised
to test, and its traffic says what it is.

## Try it

On a Mac or Linux (step by step, with Windows notes, at
[axlaunchpad.com/get-started](https://axlaunchpad.com/get-started.html)), install uv, a free installer for
Python tools (or use `brew install uv`):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Then open a new terminal and run:

```bash
mkdir -p ~/ax-launchpad && cd ~/ax-launchpad
uv tool install ax-launchpad
axl quickstart
axl serve --with-demo
```

`quickstart` runs sample journeys on a made-up bank and opens the report. It needs no AI key, and uses any
you've connected. `serve` opens the control panel in your browser. It keeps everything in the folder you start it from. If `axl` isn't found,
run `uv tool update-shell` and open a new terminal.

## Test your own site

Follow **[Test your own site](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/TEST_YOUR_SITE.md)**:
about 30 minutes, and about $1.50 of Claude credits for a first look at your public pages. In short, you
connect a Claude key in **Server setup**, then in **Guided setup** choose *My site's public pages*, type
your address and fill in a few right answers. The guide also covers journeys that sign in, on staging.

## What you get

An **Agent Journey Score** from 0 to 100, each journey's result for each agent, and the top issues with
suggested fixes. A failure says whether the agent **wouldn't** (it declined), **couldn't** (usually your
page; the evidence shows which) or **wasn't allowed** (the site turned it away).

It uses the vendors' real models, in AX Launchpad's own browser. That shows whether agents can understand
and finish your journeys. No vendor says its consumer apps behave the same way, and every report says so.

## For engineers

| Agent | What it is | Needs |
|---|---|---|
| `claude` | Claude computer use: works from screenshots | A Claude key (`ANTHROPIC_API_KEY`, or `ant auth login`) |
| `claude-browser` | Claude with Anthropic's browser tools, reading the page structure (experimental) | The same |
| `fetcher` | Reads pages as text, the way AI search tools do: no JavaScript, no forms | Any of these models |
| `openai`, `gemini` | Computer use by OpenAI and Google | `OPENAI_API_KEY`, `GEMINI_API_KEY` |
| `local-dom` | An open model on your own machine: free, but slow, and small models often can't finish | [Ollama](https://ollama.com) and `ollama pull qwen2.5:7b` |

Paste keys in **Server setup**, or put them in a `.env` file (see `.env.example`). `axl doctor` shows what's
connected. `nova-act` and `browser-use` are experimental and opt-in: see
[VENDOR_AGENTS.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/VENDOR_AGENTS.md), which also
explains why consumer agents such as ChatGPT Dots, Meta Muse and Comet can't be scripted directly.

The score weights pass rates by category (task 30, access 15, perception 15, accuracy 15, safety 15,
handoff 10), averaged over the AI agents that ran them. Scripted baselines are shown, but count only when no AI agent ran.

Everything the guided setup makes is an ordinary suite in YAML, and the CLI runs it:

```bash
axl init --url https://staging.example.com --pack banking
axl verify https://staging.example.com
axl preflight https://staging.example.com/savings
axl estimate axl-suite.yaml
axl run axl-suite.yaml --open
```

`init` writes a suite and a facts file, `verify` proves you own the site (DNS TXT, a file or a header),
`preflight` runs the checks that need no AI (robots rules, readable text, agent protocols), and
`run --read-only` works on a site you haven't verified.

- **Write journeys** in plain English, with deterministic checks and a facts file of your true answers:
  [WRITING_TESTS.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/WRITING_TESTS.md). Sign-in
  uses test accounts only, from `env://`, `file://` or `vault://`. Plain-English criteria go to an AI
  judge you choose; `judge_authority: advisory` stops it from failing a run, and `judge_model: none`
  turns it off.
- **Gate CI:** `axl run axl-suite.yaml --yes --junit out.xml` exits 0 on pass, 1 on fail and 2 when the
  run couldn't measure. For GitHub there's an Action
  ([GITHUB_ACTION.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/GITHUB_ACTION.md)); for
  other CI systems, see `examples/ci/`.
- **Schedule and scale:** nightly runs with Slack or Teams alerts on regressions. Postgres and several
  workers with `deploy/docker-compose.yml`.
- **Roll out in a team:** roles, prerequisites and a review checklist in
  [ADOPTION.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/ADOPTION.md).

## Safety by design

- **Authorised sites only:** it signs in and submits forms only on sites proven with DNS, a file or an edge
  header, internal hosts an admin allowlists, or a site an admin attests with a reason and an expiry. Any
  other public site is read-only: page loads only, robots.txt respected.
- **Confined:** the agent's browser can't navigate, open frames or send data off the site under test.
  Attempts are blocked and reported; page resources from other hosts, such as CDN files, still load.
- **Labelled:** every request carries an `AX-Launchpad-Run` header and an `AXLaunchpad` User-Agent token
  (an admin can turn this off only for an authorised site). It never pretends to be another company's
  agent, and an agent's refusal is recorded, never retried around.
- **Governed:** roles, an audit log, budgets per journey, per run and per day, and a kill switch.
- **Redacted:** secrets, card numbers and facts marked sensitive are removed from stored text, but
  screenshots are kept as captured, and cloud models see page content. Use test data, or `local_only` mode
  to use only models on your own network.

Every protection, and how to change it:
[PROTECTIONS.md](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/PROTECTIONS.md). Also:
[Security](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/SECURITY.md) ·
[Architecture](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/ARCHITECTURE.md) ·
[API](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/API.md) ·
[Design](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/DESIGN.md) ·
[How it compares with other tools](https://github.com/rahulr85r/ax-launchpad/blob/main/docs/COMPARISON.md)

## Status

Version 0.1, an early release. The engine, control plane, packs, demo sites and reports are tested end to
end, with `qwen2.5:7b` on Ollama and the scripted reference agent. `claude` and `claude-browser` have run
live on Claude Opus 5.5 through all 11 retail journeys on a test shop, with `fetcher` on the journeys it
supports; the one-minute tour shows one of those runs. The OpenAI, Gemini and Nova Act adapters follow the
vendors' documentation but haven't run with live keys yet, and `browser-use` has run only with a scripted
model, so check them with your own keys before relying on their results.

It runs on macOS and Linux, with Python 3.11 to 3.13. On Windows, CI runs the GitHub Action, but the
control panel and the AI agents haven't been tried there yet, so use WSL for now.

## License and credit

AX Launchpad was created by [Rahul R](https://github.com/rahulr85r) and is open source under the
[Apache License 2.0](https://github.com/rahulr85r/ax-launchpad/blob/main/LICENSE). If you redistribute it,
in original or modified form, keep the [NOTICE](https://github.com/rahulr85r/ax-launchpad/blob/main/NOTICE)
file with it, as the license requires. To cite it, use GitHub's "Cite this repository" button, which reads
[CITATION.cff](https://github.com/rahulr85r/ax-launchpad/blob/main/CITATION.cff).
