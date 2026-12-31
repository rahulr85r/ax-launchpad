<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# AX Launchpad — web UI

React + TypeScript + Vite single-page app for the AX Launchpad control plane. It talks only to the
JSON API described in `../docs/API.md`; result shapes mirror `../src/axlaunchpad/models.py`.

The production build is written to `../src/axlaunchpad/web_dist/` and served by `axl serve`, so
end users never need Node. You only need this folder to change the UI.

## Develop

```bash
cd web
npm install
# in another terminal: axl serve   (API on http://127.0.0.1:8700)
npm run dev                         # UI on http://localhost:5173, /api proxied to :8700
```

Sign in by opening the link `axl serve` prints (`http://127.0.0.1:8700/#token=…`), or paste a token
on the sign-in screen. For the dev server, open `http://localhost:5173/#token=<token>`.
The token is kept in `sessionStorage` (cleared when the tab closes) and sent as
`Authorization: Bearer …` on every API call. Screenshots, reports and downloads are fetched with the
same header and shown via blob URLs, so evidence is never exposed by an unauthenticated URL.

## Build and check

```bash
npm run typecheck   # tsc --noEmit, must be clean
npm run build       # type check + vite build into ../src/axlaunchpad/web_dist
```

Commit the rebuilt `web_dist/` together with UI source changes.

## Structure

| Path | What |
|---|---|
| `src/api.ts` | Typed API client, all request/response types, token handling, YAML emitter |
| `src/hooks.ts` | `useApi` (fetch + optional polling), `useAction`, auth context, role checks |
| `src/components/ui.tsx` | Shared UI: chips, scores, inline-SVG charts, modal/confirm dialog, evidence images |
| `src/components/suite.tsx` | YAML editor, validation and cost-estimate views |
| `src/pages/*` | One file per screen (dashboard, targets, suites + wizard, runs, run detail, job detail, schedules, agents, packs, settings, audit) |
| `src/styles.css` | Theme (light + dark via `prefers-color-scheme`) and layout |

## Principles

- **Accessible by default.** This product measures how well software can be read by agents, so the UI
  models good practice: semantic HTML, labelled controls, visible focus, table headers, a skip link,
  focus moved to the page heading on navigation, native `<dialog>` for modals, no colour-only meaning.
- **Role-aware.** Actions the signed-in role can't perform (`viewer` < `runner` < `editor` < `admin`)
  are hidden or disabled; the API enforces the same rules.
- **No browser dialogs.** Confirmations use in-page dialogs, never `alert`/`confirm`.
- **Minimal dependencies.** React, React Router and Vite only; charts are inline SVG.
