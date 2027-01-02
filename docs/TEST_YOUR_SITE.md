<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# Test your own site

For product, QA and digital teams: no coding, a few commands in a terminal. Allow about 30 minutes the
first time.

## What you need

- **A Mac or a Linux computer.** On Windows, use WSL (see [Get started](https://axlaunchpad.com/get-started.html)).
- **Your site's address.** Its public pages are enough to start, and nothing on your site needs changing.
- **A Claude API key with credits.** At [platform.claude.com](https://platform.claude.com) (the Claude
  Console, which is separate from a claude.ai subscription), add credits under Billing, then create a key
  under API keys.
- **A few right answers from your site**, such as a product's price or the return window, so the test can
  tell a right answer from a wrong one.
- **A word with your security team** if you test your live site. The test's traffic says what it is; send
  them [this page](https://axlaunchpad.com/site-owners.html).

**Cost:** about $0.10 per try, where a try is one agent doing one journey once. A first look at a shop's
8 public journeys with two agents is 14 tries (the text-only agent skips two), about $1.40. The estimate
on screen is a ceiling, so it shows more. Budgets cap spending: $10 a day and $5 per run, unless an admin
changes them.

## 1. Install it and open the control panel

Already did *Try it* in the README? The control panel is running: skip to step 2.

In a terminal, install uv, a free installer for Python tools (or use `brew install uv`):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Close the terminal, open a new one, and run:

```bash
mkdir -p ~/ax-launchpad && cd ~/ax-launchpad
uv tool install ax-launchpad
axl install-browser
axl serve
```

`axl install-browser` downloads the browser the agents use, once. If the terminal says
`axl: command not found`, run `uv tool update-shell`, open a new terminal, and run
`cd ~/ax-launchpad` before trying again. (If another program already uses the name `axl`, type
`ax-launchpad` instead.)

Your browser opens the setup page (if it doesn't, open the link the terminal prints; it works once, within
24 hours, and `axl setup-link` makes a new one). Create your admin
sign-in and **save the sign-in link** in your password manager: it's how you get back in. Keep the
terminal window open while you work.

## 2. Connect Claude

In **Server setup**, under *AI models*, paste your key into *Claude (Anthropic) API key*, save it and check
the connection. The key stays on your computer.

## 3. Set up the test

Open **Guided setup**. It takes you through eight short screens:

1. **What to test:** choose *My site's public pages*. Agents look things up but never sign in or submit
   anything.
2. **AI agents:** `claude` and `fetcher` are picked for you. One works from screenshots; the other reads
   pages as text, the way AI search tools do.
3. **Your site:** type its address, click *Check this site*, then *Use this site*. The check takes seconds,
   with no AI: it shows whether your robots.txt lets AI agents read your pages, and whether the pages
   have readable text.
4. **Permission to test:** nothing to do for public pages. It shows what the test will and won't do.
5. **Customer journeys:** pick banking, insurance or retail (for anything else, journeys of your own:
   see [Writing tests](WRITING_TESTS.md)). Journeys that sign in or submit data are skipped in a
   read-only test (for a shop, 8 of the 11 run).
6. **Right answers:** fill in the ones you know. A journey whose answers are blank is skipped.
7. **Runs and cost:** choose *Quick look* for a first try. You see the estimated cost and time.
8. **Review and start:** a Quick look usually takes 5 to 15 minutes, and you can watch it live.
   Afterwards you can schedule it or share the report.

## 4. Read the report

- **Agent Journey Score** (0 to 100): one number to track over time.
- **The grid:** each journey against each agent. Click a cell to see what the agent did, step by step: its
  screenshots, its answer, and whether it matched your right answers.
- **Top issues:** what to fix, each with a suggested change.
- **Why a journey failed:** the agent *wouldn't* (it declined), *couldn't* (usually the page: an
  unlabelled button, a price shown only in an image or in the cart) or *wasn't allowed* (the site turned it
  away).

## 5. Go further: full journeys on staging

Signing in, checking out and submitting forms happen only on a site you're allowed to test. Choose
**Full journeys on staging** in Guided setup. It offers five ways to show permission:

| Way | Who does it |
|---|---|
| A response header at the site's edge | Whoever runs your CDN or load balancer |
| A DNS record | Whoever manages the domain |
| A small file on the site | Whoever deploys the site |
| It's an internal host on your network | You, as the admin |
| Written approval | You, as the admin, recording who approved it. Only with the site owner's written OK |

Save test customer accounts under **Server setup**, *Test logins*; never use real customers' accounts.
In the guided setup's sign-in step, *Find the sign-in fields* does the fiddly part, and *Test sign-in*
tries it once, with no AI and no cost.

A staging site behind a browser password prompt can't be tested yet. Behind company single sign-on, an
engineer can save a signed-in session for the test (see [Signing in](WRITING_TESTS.md#signing-in)).
Behind a VPN, connect this computer to it first.

## Good to know

- **What leaves your computer:** during a run, pages, screenshots and your right answers go to the AI
  provider (Anthropic, for Claude). Results and reports stay on your computer.
- **It respects your robots.txt** on public pages. If the test can't read it, or it shuts out unknown
  bots, the run stops: test with permission instead (section 5).
- **Always start it from the same folder.** It keeps everything in a `.axl` folder there; started
  anywhere else, it starts empty.
- **Stop:** Ctrl+C in the terminal. **Start again:** `cd ~/ax-launchpad && axl serve`, then open your saved
  sign-in link.
- **Lost your sign-in link?** While you're still signed in, make a new one under Server setup, *Your team*,
  with the admin role. If you're signed out, open a new terminal, run
  `cd ~/ax-launchpad && axl token create me --role admin`, and paste the line starting `axl_` on the
  sign-in screen.
- **Update:** `uv tool upgrade ax-launchpad`.
- **Stuck?** See [If something goes wrong](https://axlaunchpad.com/get-started.html#trouble), or
  [open an issue](https://github.com/rahulr85r/ax-launchpad/issues).
