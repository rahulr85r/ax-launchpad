<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

## What and why

## How it was tested
- [ ] `uv run pytest` and `uv run ruff check src tests` pass
- [ ] Web UI changes: `npm run build` in `web/` and the rebuilt `src/axlaunchpad/web_dist` is committed
- [ ] Docs updated (README / docs/) if behaviour or config changed

## Scope check
- [ ] This keeps the tool to what a customer's agent would do (no stealth fingerprints, no impersonating other agents, no getting around a site's access rules). See CONTRIBUTING.md.
