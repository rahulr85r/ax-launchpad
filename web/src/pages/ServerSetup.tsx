// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { apiSend, type BudgetInfo, type Connections } from "../api";
import { useAction, useApi, useCan, useDocumentTitle } from "../hooks";
import { Alert, Badge, ErrorBox, Loading, PageHeader, Section, fmtUsd } from "../components/ui";
import { InviteForm, ModelRow, STATUS_TEXT, SecretForm } from "../components/connections";

/** In-page link: the app routes on the URL's #, so a plain #anchor would change the page. */
function Jump({ to, children }: { to: string; children: React.ReactNode }) {
  return (
    <button
      type="button"
      className="link-button"
      onClick={() => {
        const sec = document.getElementById(to)?.closest("section");
        sec?.scrollIntoView({ behavior: "smooth", block: "start" });
        sec?.querySelector<HTMLElement>("input, select, button")?.focus({ preventScroll: true });
      }}
    >
      {children}
    </button>
  );
}

function Step({ n, done, optional, title, children }: { n: number; done: boolean; optional?: boolean; title: string; children: React.ReactNode }) {
  return (
    <li className={done ? "done" : ""}>
      <span className="check-mark" aria-hidden="true">
        {done ? "✓" : n}
      </span>
      <div>
        <p className="check-title">
          {title} {optional && <Badge>optional</Badge>} <span className="sr-only">{done ? "(done)" : "(to do)"}</span>
        </p>
        <div className="muted small">{children}</div>
      </div>
    </li>
  );
}

function Logins({ c, onChange }: { c: Connections; onChange: (c: Connections) => void }) {
  const [name, setName] = useState("AXL_TEST_USERNAME");
  const remove = useAction();
  const clean = name.trim().toUpperCase();
  return (
    <Section title="Test logins (for full journeys on staging)" id="logins">
      <p className="muted">
        Agents sign in as a <strong>test customer on staging</strong>, never a real customer. Suites refer to these by name (for example{" "}
        <code>env://AXL_TEST_USERNAME</code>); the values stay on the server and are never shown again. Names start with{" "}
        {c.login_patterns.map((p, i) => (
          <span key={p}>
            {i > 0 && " or "}
            <code>{p.replace("*", "")}</code>
          </span>
        ))}
        .
      </p>
      {c.logins.length > 0 && (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Name</th>
                <th scope="col">Where it's set</th>
                <th scope="col">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {c.logins.map((l) => (
                <tr key={l.name}>
                  <th scope="row">
                    <code>{l.name}</code>
                  </th>
                  <td>
                    <Badge kind={STATUS_TEXT[l.status].kind}>{l.status === "saved" ? "saved here" : "on the server"}</Badge>
                  </td>
                  <td>
                    {l.status === "saved" && (
                      <button
                        type="button"
                        className="btn btn-small btn-danger-ghost"
                        disabled={remove.busy}
                        onClick={async () => {
                          const r = await remove.run(() => apiSend<Connections>("DELETE", `/connections/${l.name}`));
                          if (r.ok) onChange(r.value);
                        }}
                      >
                        Remove <span className="sr-only">{l.name}</span>
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {remove.error && <Alert kind="error">{remove.error}</Alert>}
      <div className="field login-name">
        <label htmlFor="login-name">Name</label>
        <input id="login-name" className="code-input" list="login-names" value={name} onChange={(e) => setName(e.target.value)} />
        <datalist id="login-names">
          <option value="AXL_TEST_USERNAME" />
          <option value="AXL_TEST_PASSWORD" />
        </datalist>
      </div>
      <SecretForm
        key={clean}
        name={clean}
        label={`Value of ${clean || "…"}`}
        onSaved={(next) => {
          onChange(next);
          // The usual pair: once the username is saved, offer the password next.
          if (clean === "AXL_TEST_USERNAME" && !next.logins.some((l) => l.name === "AXL_TEST_PASSWORD")) setName("AXL_TEST_PASSWORD");
        }}
      />
    </Section>
  );
}

export default function ServerSetup() {
  useDocumentTitle("Server setup");
  const isAdmin = useCan("admin");
  const q = useApi<Connections>(isAdmin ? "/connections" : null);
  const budget = useApi<BudgetInfo>(isAdmin ? "/budget" : null);
  const tokens = useApi<{ id: number; revoked: boolean }[]>(isAdmin ? "/tokens" : null);
  const [c, setC] = useState<Connections | null>(null);
  useEffect(() => setC(q.data), [q.data]);

  if (!isAdmin)
    return (
      <>
        <PageHeader title="Server setup" />
        <Alert kind="info">
          Only admins can connect AI models, save test logins and invite people. Ask an admin of this server, or use the{" "}
          <Link to="/guide">guided setup</Link> to plan a test.
        </Alert>
      </>
    );
  if (!c) return q.error ? <ErrorBox error={q.error} onRetry={q.reload} /> : <Loading />;

  const cloud = c.models.some((m) => m.available);
  const anyModel = cloud || c.ollama.available;
  const team = (tokens.data ?? []).filter((t) => !t.revoked).length > 1;
  const logins = c.logins.length > 0;
  return (
    <>
      <PageHeader
        title="Server setup"
        subtitle="Connect AI models, save test logins and invite your team. Changes apply straight away: no restart, no command line."
      />
      <Section title="Checklist" id="checklist">
        <ol className="checklist">
          <Step n={1} done title="Your admin sign-in">
            You're signed in as an admin.
          </Step>
          <Step n={2} done={anyModel} title="Connect at least one AI model">
            {cloud
              ? "Agents can run."
              : anyModel
                ? "Agents can run on the local model. A cloud model gives results closer to what customers' agents do."
                : "Without one, only the scripted demo reference can run."}{" "}
            <Jump to="models">AI models</Jump>
          </Step>
          <Step n={3} done={team} optional title="Invite your team">
            Each person gets their own sign-in link, so the audit log shows who did what. <Jump to="team">Your team</Jump>
          </Step>
          <Step n={4} done={logins} optional title="Save test logins">
            Only for full journeys that sign in on staging. <Jump to="logins">Test logins</Jump>
          </Step>
          <Step n={5} done={false} optional title="Check the spending limit">
            {budget.data ? `${fmtUsd(budget.data.daily_cap_usd)} a day; ${fmtUsd(budget.data.spent_today_usd)} spent today.` : ""}{" "}
            <Link to="/settings">Change it in Settings</Link>
          </Step>
        </ol>
        <div className="btn-row">
          <Link to="/guide" className={`btn ${anyModel ? "btn-primary" : ""}`}>
            Next: plan a test in the guided setup →
          </Link>
        </div>
      </Section>

      <Section title="AI models" id="models">
        <p className="muted">
          When an agent runs, it sends your site's pages to its model provider. Keys are kept on the server, in its data folder, readable
          only by the account that runs it. They are never shown again or sent to a browser.
        </p>
        {c.data_mode === "local_only" && (
          <Alert kind="info">
            Data mode is <strong>local only</strong>: cloud models are not used even when connected. Change it in{" "}
            <Link to="/settings">Settings</Link>.
          </Alert>
        )}
        {c.separate_workers && (
          <Alert kind="info">
            This server runs its tests on separate workers. Workers on the same machine or sharing its data folder pick up saved keys
            before their next test; workers elsewhere need the keys in their own environment.
          </Alert>
        )}
        <div className="connections">
          {c.models.map((m) => (
            <ModelRow key={m.provider} m={m} onChange={setC} />
          ))}
          <div className="connection" id="model-ollama">
            <div className="connection-head">
              <h3>{c.ollama.label}</h3>
              <Badge kind={c.ollama.available ? "good" : "neutral"}>{c.ollama.available ? "running" : "not running"}</Badge>
            </div>
            <p className="muted small">
              Free and private: nothing leaves your network. Much weaker than the cloud models, so expect more failures that aren't your
              site's fault. Looked for at <code>{c.ollama.base_url}</code>.
            </p>
            {!c.ollama.available && (
              <p className="small">
                To use it, whoever runs the server installs Ollama on that machine and downloads a model (for example{" "}
                <code>ollama pull qwen2.5:7b</code>).
              </p>
            )}
            <button type="button" className="btn btn-small" onClick={q.reload}>
              Check again
            </button>
          </div>
        </div>
      </Section>

      <Section title="Your team" id="team">
        <InviteForm />
        <p className="hint">
          See everyone's sign-ins, or revoke one, in <Link to="/settings">Settings</Link>.
        </p>
      </Section>

      <Logins c={c} onChange={setC} />

      <Section title="Sites on your private network" id="internal">
        <p className="muted">
          Public sites need no setup here. A staging site on your internal network can only be tested once an admin adds its host to
          the allowlist in <Link to="/settings">Settings</Link>; the guided setup shows the exact host when it's needed.
        </p>
      </Section>
    </>
  );
}
