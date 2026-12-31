// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useState } from "react";
import { apiSend, setToken, signInLink } from "../api";
import { useAction } from "../hooks";
import { Alert, CopyButton } from "../components/ui";

/** The code from a pasted setup link, or the code itself. */
function codeFrom(text: string): string {
  const t = text.trim();
  const m = t.match(/[?&]code=([A-Za-z0-9_-]{8,100})/);
  return m ? m[1] : t;
}

/**
 * First run: the server has no admin yet. Whoever started it trades the one-time setup code (from the link
 * `axl serve` opened) for the first admin sign-in, then saves that sign-in link.
 */
export default function Welcome({ code: given, onDone }: { code: string | null; onDone: (token: string) => void }) {
  const [code, setCode] = useState(given ?? "");
  const [name, setName] = useState("");
  const [made, setMade] = useState<{ token: string; link: string } | null>(null);
  const [kept, setKept] = useState(false);
  const claim = useAction();

  if (made)
    return (
      <main className="login" id="main">
        <div className="login-card welcome-card">
          <h1>Save your sign-in link</h1>
          <p>This link signs you in as the admin of this server. It is shown only once.</p>
          <div className="code-row">
            <pre>
              <code>{made.link}</code>
            </pre>
            <CopyButton text={made.link} label="Copy link" />
          </div>
          <Alert kind="warn">
            Keep it in your password manager or a private bookmark. Anyone with it can run tests and change settings here. If you lose
            it while still signed in, make yourself a new one under Server setup, Your team.
          </Alert>
          <label className="choice">
            <input type="checkbox" checked={kept} onChange={(e) => setKept(e.target.checked)} />
            <span>I've saved my sign-in link</span>
          </label>
          <button type="button" className="btn btn-primary" disabled={!kept} onClick={() => onDone(made.token)}>
            Continue to server setup
          </button>
        </div>
      </main>
    );

  return (
    <main className="login" id="main">
      <div className="login-card welcome-card">
        <h1>Welcome to AX Launchpad</h1>
        <p className="muted">You're setting up this server. It takes a few minutes, all in this browser:</p>
        <ol className="welcome-steps">
          <li>Create your admin sign-in (now).</li>
          <li>Connect an AI model, such as Claude, OpenAI or Gemini, by pasting a key.</li>
          <li>Invite your team, then plan your first test in the guided setup.</li>
        </ol>
        <form
          onSubmit={async (e) => {
            e.preventDefault();
            const r = await claim.run(() =>
              apiSend<{ token: string }>("POST", "/setup/claim", { code: codeFrom(code), name: name.trim() }),
            );
            if (r.ok) {
              // Signed in for this browser session straight away, so a closed or reloaded tab doesn't lock them out.
              setToken(r.value.token);
              setMade({ token: r.value.token, link: signInLink(r.value.token) });
            }
          }}
        >
          <label htmlFor="welcome-name">Your name</label>
          <input
            id="welcome-name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="e.g. Priya Shah"
            maxLength={100}
            required
            aria-describedby="welcome-name-hint"
          />
          <p id="welcome-name-hint" className="hint">
            Shown in the audit log next to everything you do.
          </p>
          {!given && (
            <>
              <label htmlFor="welcome-code">Setup code</label>
              <input
                id="welcome-code"
                type="password"
                autoComplete="off"
                value={code}
                onChange={(e) => setCode(e.target.value)}
                required
                aria-describedby="welcome-code-hint"
              />
              <p id="welcome-code-hint" className="hint">
                Paste the setup link or code. When AX Launchpad started, it opened the setup link in a browser and printed it. Lost
                it? Whoever runs the server can get a new one with <code>axl setup-link</code>, or read <code>setup-code.txt</code> in
                its data folder.
              </p>
            </>
          )}
          {claim.error && <Alert kind="error">{claim.error}</Alert>}
          <button type="submit" className="btn btn-primary" disabled={claim.busy || !name.trim() || !code.trim()}>
            {claim.busy ? "Creating…" : "Create my admin sign-in"}
          </button>
        </form>
      </div>
    </main>
  );
}
