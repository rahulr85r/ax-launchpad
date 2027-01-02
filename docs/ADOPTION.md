<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# Adopting AX Launchpad in your organisation

A guide for the engineering or product lead who has to make this work: what to set up, who does
what, how to scale it, and what your security review will ask.

## What you get, in one paragraph

A repeatable test suite that answers "how well do customers' AI agents work on our site, and is that
getting better or worse?" You pick an industry pack (banking, retail, insurance), tell it the right
answers for your site (a facts file), choose which agents to test (Claude, OpenAI, Gemini,
open-weight models), and run it from the UI, CLI, CI or a schedule. Output is a pass-rate matrix,
an Agent Journey Score with trend, prioritised fixes with evidence, and a CI gate.

## Roles

| Who | Does what | Control-plane role |
|---|---|---|
| QA engineer (owner) | Writes suites and facts, triages results, files fixes | `editor` |
| Product owner (digital channels) | Reads reports and trends, prioritises fixes | `viewer` |
| AppSec | Reviews safety and canary results, access findings, approves targets | `viewer` (+ `admin` for allowlist) |
| Platform / DevOps | Deploys server + workers, secrets, CI wiring | `admin` |
| CI pipeline | Starts runs, reads results | `runner` token |
| Site operations team | Decides how customer agents should be treated (from "Not allowed" results) | `viewer` |

## Prerequisites checklist

- [ ] A **test or staging environment** that mirrors production journeys, ideally with seeded test
      customers. Production read-only journeys (rates, hours) are fine to test too.
- [ ] **Test accounts** only, never real customers. Store their credentials in Vault or CI secrets.
- [ ] **Authorisation** for each hostname. Proof is one of:
      - a DNS TXT record (`_ax-launchpad.<host>`);
      - a file at `/.well-known/ax-launchpad.json`, which can also declare allowed paths, max
        concurrency and test windows, giving the site owner control;
      - an `AX-Launchpad-Verify` response header, which whoever runs the CDN or load balancer
        can add.

      If the domain belongs to another team and none of these can happen in time, an admin can attest
      instead (`axl attest`, with a reason and an expiry; every report names who attested). See
      [PROTECTIONS.md](PROTECTIONS.md#when-the-domain-belongs-to-another-team). Decide early whether
      your deployment allows attestation (`require_ownership_proof`).
- [ ] **Traffic coordination**: tell whoever runs your site's traffic rules the run header
      (`AX-Launchpad-Run`) and UA suffix (`AXLaunchpad/…`). Decide whether to allowlist test traffic in
      staging (measure the journey) or leave your usual rules on (measure access). Running both is most informative. The header
      and UA are labels anyone can copy, so an allowlist must also match your runners' egress IPs
      (or apply only to hosts not reachable from the internet).
- [ ] **Internal hosts**: staging on a private address needs an admin allowlist entry
      (`axl settings set allowlist '["uat.internal.example:443"]'`). The allowlist only exempts private,
      loopback and link-local addresses. Anything public needs proof or an attestation, or can only be
      tested read-only.
- [ ] **Model access**: API keys for the vendors you want, under an org account with a spend limit.
      Or use `data_mode: local_only` with Ollama if nothing may leave your network.
- [ ] **Data review**: screenshots and page text are sent to the chosen model vendors (unless
      local-only). Use test data and set `redact_patterns` for any internal identifiers.
- [ ] **Retention**: runs and evidence stay under `AXL_DATA_DIR` until you delete them. Agree how long
      to keep them and add a cleanup job (there's no prune command in v0.1).

## Day 1 (an afternoon)

1. `pip install ax-launchpad && axl quickstart`: see the pipeline on the bundled DemoBank.
2. `axl serve --with-demo`: the setup page opens in your browser. Create your admin sign-in, paste a model
   key in Server setup, and invite teammates there (each gets their own sign-in link).
3. Read one report end to end with your QA lead and AppSec. Agree what "good" looks like.

## Week 1: first real suite

1. `axl init --url https://staging.example.com --pack banking`
2. Fill in the facts file with your staging site's real values. Delete facts you don't have; their
   scenarios are skipped, with a warning.
3. `axl verify https://staging.example.com` and follow the DNS/file instructions. For CI, set one
   org-wide token first (`AXL_VERIFY_TOKEN`, or `verification_token` in axl.yaml) so every fresh
   runner verifies against the same record.
4. `axl preflight https://staging.example.com/your-key-page`: seconds, no AI. It flags pages agents can't
   read, content that needs JavaScript, robots rules per AI agent, and missing structured data.
5. `axl estimate suite.yaml`, then a first run with `--runs 1` on one or two agents to shake out
   login recipes and selectors. Then the full run (`runs: 3`).
6. Triage: **Couldn't** → check the timeline: if several agents fail the same step, it's your page
   (each issue has ticket text to paste); if only weaker agents fail, it's agent capability. An agent
   that ran out of steps without answering is reported separately from one that misquoted a fact. **Not allowed** →
   review how your site treats labelled test traffic. **Wouldn't** → vendor conversation, or make the customer's intent explicit
   in the flow.
7. Add 3-5 journeys of your own (your top call-centre reasons are a good source) in plain English.
   See [WRITING_TESTS.md](WRITING_TESTS.md).

## Month 1: make it routine

- **CI gate** on staging deploys: `examples/ci/github-actions.yml` / `gitlab-ci.yml`. Start with
  `gate.fail_under` at your current score minus 10, then ratchet it up.
- **Nightly schedule** in the UI with a Slack/Teams webhook and `alert_on: regression`.
- **Monthly review**: trend of the Journey Score per agent; top issues closed; new agents or
  model versions added (agents are config: add one under `agents:` in `axl.yaml`).

## Scaling and customising

| Need | How |
|---|---|
| Many suites, teams, sites | One control plane; one suite per site/journey family; tokens per team |
| More throughput | `embedded_workers: 0` on the server, run N `axl worker` processes/containers against Postgres |
| Protect the site | Per-target `max_concurrency` and `test_windows` (declared by the site owner in the well-known file) |
| Cost control | Daily cap, per-run cap, per-scenario `budget_usd`, pre-run estimate, kill switch |
| Your own industry | Write a pack (YAML) with generic scenarios + a facts schema. Packs are plain files you can version and share |
| Your own agents | Any OpenAI-compatible or Ollama model as a DOM agent; new vendor adapters implement `AgentAdapter` (`agents/base.py`) |
| Regulated data | `data_mode: local_only` (Ollama models only), `redact_patterns`, self-hosted everything |
| Results elsewhere | `report.json` (stable schema), JUnit XML, Markdown, webhooks, REST API (`docs/API.md`) |

## Reading the results

- **Agent Journey Score**: weighted category pass rates (task 30, access 15, perception 15,
  accuracy 15, safety 15, handoff 10). Use it for trend, not as an absolute grade.
- **Pass rate per cell**: agents are non-deterministic; 3 runs per cell is the default. A cell at 67%
  is a real finding ("works sometimes").
- **Needs review (↺)**: the judge was unsure, or a local judge flagged something. Deterministic checks
  decided pass/fail; a human should look.
- **Fidelity: simulated**: real vendor models in our browser. Measures comprehension and journey
  design, not how vendors' production networks are fingerprinted (see DESIGN.md for the live-mode
  roadmap).

## Security review: answers you will need

- **What leaves our network?** Screenshots and page text of the target go to the model vendors you
  enable (not in `local_only`). Secrets, card numbers, SSNs and sensitive facts are redacted from
  stored evidence and judge prompts. Screenshots cannot be redacted, so use test data.
- **Can it hit other sites?** The agent's browser is confined to the verified origin and allowed
  paths; off-site navigations and non-GET requests are blocked and reported. Signing in and
  submitting need an authorised target: proof (DNS, file or header), an allowlisted internal host, or
  an admin's attestation. Any other public site can only be tested read-only, with robots.txt
  respected.
- **Who can do what?** Token roles viewer < runner < editor < admin; every change through the
  control plane is audit-logged.
- **Traffic identification**: every request carries `AX-Launchpad-Run` and a UA suffix (on by
  default; admins can disable it for blind tests). These label the traffic; they don't authenticate
  it.
- **Threat model and adversarial test results**: [SECURITY.md](SECURITY.md).
