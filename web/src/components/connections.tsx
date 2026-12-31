// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useState } from "react";
import { Link } from "react-router-dom";
import { apiSend, signInLink, type CheckResult, type Connections, type ModelConnection, type SecretStatus } from "../api";
import { useAction } from "../hooks";
import { Alert, Badge, CopyButton } from "./ui";

/** Where to get a key, in words (vendor pages move; the names don't). */
const WHERE: Record<string, string> = {
  anthropic: "Create one in the Claude Console, under API keys.",
  openai: "Create one in the OpenAI platform, under API keys.",
  gemini: "Create one in Google AI Studio, under Get API key.",
};

export const STATUS_TEXT: Record<SecretStatus, { label: string; kind: string }> = {
  saved: { label: "connected: key saved here", kind: "good" },
  environment: { label: "connected: set on the server", kind: "good" },
  cli: { label: "connected: Anthropic CLI sign-in on the server", kind: "good" },
  missing: { label: "not connected", kind: "neutral" },
};

/**
 * One secret value, sent once to the server and never kept or shown here again. The value goes in a password
 * field and is cleared as soon as it is saved.
 */
export function SecretForm({
  name,
  label,
  hint,
  replacing,
  onSaved,
  autoFocus,
}: {
  name: string;
  label: string;
  hint?: string;
  replacing?: boolean;
  onSaved: (c: Connections) => void;
  autoFocus?: boolean;
}) {
  const [value, setValue] = useState("");
  const save = useAction();
  const id = `secret-${name}`;
  return (
    <form
      className="secret-form"
      onSubmit={async (e) => {
        e.preventDefault();
        const r = await save.run(() => apiSend<Connections>("PUT", `/connections/${encodeURIComponent(name)}`, { value }));
        if (r.ok) {
          setValue("");
          onSaved(r.value);
        }
      }}
    >
      <label htmlFor={id}>{replacing ? `Replace: ${label}` : label}</label>
      <div className="secret-row">
        <input
          id={id}
          type="password"
          autoComplete="off"
          spellCheck={false}
          autoFocus={autoFocus}
          value={value}
          onChange={(e) => setValue(e.target.value)}
          aria-describedby={hint ? `${id}-hint` : undefined}
        />
        <button type="submit" className="btn btn-primary" disabled={save.busy || !value.trim()}>
          {save.busy ? "Saving…" : "Save"}
        </button>
      </div>
      {hint && (
        <p id={`${id}-hint`} className="hint">
          {hint}
        </p>
      )}
      {save.error && <Alert kind="error">{save.error}</Alert>}
    </form>
  );
}

/** A model provider: whether it's connected, and (for admins) paste, check or remove its key. */
export function ModelRow({ m, onChange }: { m: ModelConnection; onChange: (c: Connections) => void }) {
  const check = useAction();
  const remove = useAction();
  const [result, setResult] = useState<CheckResult | null>(null);
  const st = STATUS_TEXT[m.status];
  return (
    <div className="connection" id={`model-${m.provider}`}>
      <div className="connection-head">
        <h3>{m.label}</h3>
        <Badge kind={st.kind}>{st.label}</Badge>
      </div>
      {m.status === "environment" && (
        <p className="muted small">
          Set by whoever runs the server (its environment or <code>.env</code> file, as <code>{m.env}</code>). Change it there.
        </p>
      )}
      {m.status === "cli" && <p className="muted small">Someone signed in with <code>ant auth login</code> on the server.</p>}
      {m.status !== "missing" && !m.available && m.reason && <Alert kind="warn">{m.reason}</Alert>}
      {(m.status === "missing" || m.status === "saved" || m.status === "cli") && (
        <SecretForm
          name={m.env}
          label={`${m.label} API key`}
          replacing={m.status === "saved"}
          hint={m.status === "missing" ? WHERE[m.provider] : undefined}
          onSaved={(c) => {
            setResult(null);
            onChange(c);
          }}
        />
      )}
      <div className="btn-row">
        {m.status !== "missing" && (
          <button
            type="button"
            className="btn btn-small"
            disabled={check.busy}
            onClick={async () => {
              setResult(null);
              const r = await check.run(() => apiSend<CheckResult>("POST", "/connections/check", { provider: m.provider }));
              if (r.ok) setResult(r.value);
            }}
          >
            {check.busy ? "Checking…" : "Check the connection"}
          </button>
        )}
        {m.status === "saved" && (
          <button
            type="button"
            className="btn btn-small btn-danger-ghost"
            disabled={remove.busy}
            onClick={async () => {
              const r = await remove.run(() => apiSend<Connections>("DELETE", `/connections/${m.env}`));
              if (r.ok) {
                setResult(null);
                onChange(r.value);
              }
            }}
          >
            Remove the key
          </button>
        )}
      </div>
      {result && <Alert kind={result.ok ? "success" : "error"}>{result.message}</Alert>}
      {(check.error || remove.error) && <Alert kind="error">{check.error || remove.error}</Alert>}
    </div>
  );
}

export const ROLE_TEXT: { role: string; explain: string }[] = [
  { role: "viewer", explain: "Reads dashboards, runs and reports" },
  { role: "runner", explain: "Viewer, plus starts and cancels runs (good for CI)" },
  { role: "editor", explain: "Runner, plus sets up sites, suites and schedules" },
  { role: "admin", explain: "Everything, including settings, keys and sign-ins" },
];

/** Give a teammate their own sign-in link. */
export function InviteForm() {
  const [name, setName] = useState("");
  const [role, setRole] = useState("editor");
  const [made, setMade] = useState<{ name: string; link: string } | null>(null);
  const create = useAction();
  return (
    <>
      <form
        className="form-grid form-inline invite-form"
        onSubmit={async (e) => {
          e.preventDefault();
          const who = name.trim();
          const r = await create.run(() => apiSend<{ id: number; token: string }>("POST", "/tokens", { name: who, role }));
          if (r.ok) {
            setMade({ name: who, link: signInLink(r.value.token) });
            setName("");
          }
        }}
      >
        <div className="field">
          <label htmlFor="invite-name">Their name</label>
          <input id="invite-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. Sam (QA)" maxLength={100} />
        </div>
        <div className="field">
          <label htmlFor="invite-role">What they can do</label>
          <select id="invite-role" value={role} onChange={(e) => setRole(e.target.value)} aria-describedby="invite-role-hint">
            {ROLE_TEXT.map((r) => (
              <option key={r.role} value={r.role}>
                {r.role}
              </option>
            ))}
          </select>
          <p id="invite-role-hint" className="hint">
            {ROLE_TEXT.find((r) => r.role === role)?.explain}
          </p>
        </div>
        <div className="invite-submit">
          <button type="submit" className="btn btn-primary" disabled={create.busy || !name.trim()}>
            {create.busy ? "Creating…" : "Create their sign-in link"}
          </button>
        </div>
      </form>
      {create.error && <Alert kind="error">{create.error}</Alert>}
      {made && (
        <div className="invite-made">
          <Alert kind="warn">
            Send this link to <strong>{made.name}</strong> privately (not in a shared channel). Anyone with it can sign in as them. It
            is shown only once; you can revoke it in <Link to="/settings">Settings</Link>.
          </Alert>
          <div className="code-row">
            <pre>
              <code>{made.link}</code>
            </pre>
            <CopyButton text={made.link} label="Copy link" />
          </div>
        </div>
      )}
    </>
  );
}
