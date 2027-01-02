<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# How AX Launchpad compares

Agent experience ("AX") tooling grew quickly in 2026. Pick by what you need to know:

| You want to know... | Use |
|---|---|
| Does my site publish the standards agents look for (robots rules, llms.txt, MCP cards, Web Bot Auth)? | A static scanner: Cloudflare's [isitagentready.com](https://isitagentready.com), Lighthouse's experimental [agentic-browsing category](https://developer.chrome.com/docs/lighthouse/agentic-browsing/scoring) (WebMCP, agent-relevant accessibility, llms.txt), or [Agentrail](https://github.com/agentrail-co/agentrail)'s `agentrail check`. `axl preflight` is a quick sanity check (robots rules per AI agent, content without JavaScript, structured data, llms.txt, and the agent-protocol documents Poppy, A2A, AI Catalog, UCP and Web Bot Auth), not a replacement for a scanner. |
| Can agents complete *my* regulated journeys, with *my* facts, customer-safety checks and sign-in handoff, open source and self-hosted? | **AX Launchpad** |
| Can agents complete my journeys, as a hosted service? | [Flightbox](https://flightbox.co) (hosted and metered; a self-host image, code not public) or [Ora](https://ora.ai/docs/journeys) journeys (hosted; public URLs, or localhost through a tunnel you open) |
| Can agents check out on my store? | AX Launchpad's retail pack, or a retail-focused tool such as [AgentryPoint](https://github.com/VisionAIx/agentrypoint) or Flightbox |
| Can personal agents sign in through the Personal Agent Protocol (Poppy) instead of my login form? | Sierra's [Poppy](https://sierra.ai/blog/releasing-poppy) validator, or Auth0's [Poppy test tools](https://auth0.com/docs/ai-agents-mcp/personal-agents/test-your-setup.md). AX Launchpad tests the browser path. |
| How do agents experience my API, CLI or MCP server (developer products)? | [Netlify AXIS](https://github.com/netlify/axis) |
| How capable is an agent in general? | Research benchmarks such as [BrowserGym](https://github.com/ServiceNow/BrowserGym) |
| How do agents behave on my production traffic? | Agent analytics from your CDN or traffic provider (Cloudflare, Akamai, DataDome, HUMAN), Microsoft Clarity's [agent activity](https://clarity.microsoft.com/blog/agentic-analytics-what-agents-do-on-websites/) view, or Agentrail's open-source SDKs. |

If a tool says it tests Muse or Dots, ask whether it drives the consumer product or the vendor's model
in its own browser. AX Launchpad does the second, and says so.
