// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useState } from "react";
import { AUTHORISED_STATUSES, apiSend, type Target } from "../api";
import { useAction, useApi, useCan, useDocumentTitle } from "../hooks";
import {
  Alert,
  ConfirmDialog,
  CopyButton,
  Empty,
  ErrorBox,
  Loading,
  PageHeader,
  Section,
  StatusChip,
  fmtDate,
} from "../components/ui";

function AddTargetForm({ onCreated }: { onCreated: () => void }) {
  const [name, setName] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const { busy, error, run } = useAction();
  const originOk = /^https?:\/\/[^/\s]+\/?$/.test(baseUrl.trim());
  return (
    <form
      className="form-grid"
      onSubmit={async (e) => {
        e.preventDefault();
        const ok = await run(() => apiSend<Target>("POST", "/targets", { name: name.trim(), base_url: baseUrl.trim().replace(/\/$/, "") }));
        if (ok.ok) {
          setName("");
          setBaseUrl("");
          onCreated();
        }
      }}
    >
      <div className="field">
        <label htmlFor="t-name">Name</label>
        <input id="t-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="Retail banking staging" required />
      </div>
      <div className="field">
        <label htmlFor="t-url">Base URL (origin only)</label>
        <input
          id="t-url"
          value={baseUrl}
          onChange={(e) => setBaseUrl(e.target.value)}
          placeholder="https://staging.example.com"
          aria-describedby="t-url-hint"
          aria-invalid={baseUrl !== "" && !originOk}
          required
        />
        <p id="t-url-hint" className="hint">
          Scheme and host, no path. Use a staging environment with synthetic test accounts. Demo sites:{" "}
          <code>http://127.0.0.1:8701</code> (bank), <code>:8702</code> (shop), <code>:8703</code> (insurance). localhost and
          private-network hosts need an admin to allowlist them in Settings (<code>axl serve --with-demo</code> does this for the
          demo sites).
        </p>
      </div>
      {error && <Alert kind="error">{error}</Alert>}
      <div>
        <button type="submit" className="btn btn-primary" disabled={busy || !originOk || !name.trim()}>
          {busy ? "Adding…" : "Add target"}
        </button>
      </div>
    </form>
  );
}

function AttestForm({ target, onChanged }: { target: Target; onChanged: () => void }) {
  const [reason, setReason] = useState("");
  const [days, setDays] = useState(30);
  const [paths, setPaths] = useState("");
  const { busy, error, run } = useAction();
  const reasonOk = reason.trim().length >= 8;
  const pathList = paths
    .split(/[\s,]+/)
    .map((p) => p.trim())
    .filter(Boolean);
  const pathsOk = pathList.every((p) => p.startsWith("/"));
  const id = `attest-${target.id}`;
  return (
    <form
      className="form-grid"
      aria-labelledby={`${id}-title`}
      onSubmit={async (e) => {
        e.preventDefault();
        const r = await run(() =>
          apiSend<Target>("POST", `/targets/${target.id}/attest`, { reason: reason.trim(), days, paths: pathList }),
        );
        if (r.ok) onChanged();
      }}
    >
      <h4 id={`${id}-title`}>Option 4: attest (admins)</h4>
      <p className="hint">
        For a site whose owners can't publish any of the above in time, for example a domain that belongs to another team.
        You vouch for the test instead of proving ownership. The attestation expires, goes in the audit log, and every report
        names you and the reason, marked "ownership not proven".
      </p>
      <div className="field">
        <label htmlFor={`${id}-reason`}>Who authorised this test, and why</label>
        <input
          id={`${id}-reason`}
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder="CHG-1234, approved by the digital channels lead"
          maxLength={300}
          aria-describedby={`${id}-reason-hint`}
          required
        />
        <p id={`${id}-reason-hint`} className="hint">
          A change ticket or an approver's name (8 to 300 characters).
        </p>
      </div>
      <div className="field">
        <label htmlFor={`${id}-days`}>Expires after (days, at most 90)</label>
        <input
          id={`${id}-days`}
          type="number"
          min={1}
          max={90}
          value={days}
          onChange={(e) => setDays(Math.max(1, Math.min(90, Number(e.target.value) || 1)))}
        />
      </div>
      <div className="field">
        <label htmlFor={`${id}-paths`}>Only these paths (optional)</label>
        <input
          id={`${id}-paths`}
          value={paths}
          onChange={(e) => setPaths(e.target.value)}
          placeholder="/login /help"
          aria-describedby={`${id}-paths-hint`}
          aria-invalid={!pathsOk}
        />
        <p id={`${id}-paths-hint`} className="hint">
          Separate with spaces or commas; each starts with <code>/</code>. Empty means the whole site.
        </p>
      </div>
      {error && <Alert kind="error">{error}</Alert>}
      <div>
        <button type="submit" className="btn" disabled={busy || !reasonOk || !pathsOk}>
          {busy ? "Saving…" : "Attest"}
        </button>
      </div>
    </form>
  );
}

export function VerificationPanel({ target, onChanged }: { target: Target; onChanged: () => void }) {
  const canEdit = useCan("editor");
  const isAdmin = useCan("admin");
  const { busy, error, run } = useAction();
  const withdraw = useAction();
  const v = target.verification;
  const ok = AUTHORISED_STATUSES.includes(v.status);
  const proven = v.status === "verified" || v.status === "exempt" || v.status === "allowlisted";
  const wellKnownJson = JSON.stringify({ verify: v.token ?? "<token>", contact: "qa-team@example.com", allowed_paths: ["/"], max_concurrency: 2 }, null, 2);
  return (
    <div className="verify">
      <p>
        <StatusChip status={v.status} /> {v.method && <span className="muted">via {v.method.replace("_", "-")}</span>}
        {v.verified_at && <span className="muted"> · verified {fmtDate(v.verified_at)}</span>}
        {v.expires_at && <span className="muted"> · re-check by {fmtDate(v.expires_at)}</span>}
      </p>
      {v.message && <p className="muted">{v.message}</p>}
      {v.status === "exempt" && <p className="muted">Local and bundled demo targets don't need verification.</p>}
      {v.status === "allowlisted" && <p className="muted">An admin allowlisted this internal host.</p>}
      {v.status === "attested" && v.attestation && (
        <Alert kind="warn">
          <strong>Ownership not proven.</strong> {v.attestation.by} attested this site on {fmtDate(v.attestation.at)}:{" "}
          “{v.attestation.reason}”. It expires {fmtDate(v.attestation.expires)}, and every report for this site says so. If the
          site's owners publish a DNS record, file or header, <em>Re-check now</em> makes it verified.
          {isAdmin && (
            <div>
              <button
                type="button"
                className="btn btn-small btn-danger-ghost"
                disabled={withdraw.busy}
                onClick={async () => {
                  const r = await withdraw.run(() => apiSend<Target>("DELETE", `/targets/${target.id}/attest`));
                  if (r.ok) onChanged();
                }}
              >
                {withdraw.busy ? "Withdrawing…" : "Withdraw attestation"}
              </button>
            </div>
          )}
          {withdraw.error && <Alert kind="error">{withdraw.error}</Alert>}
        </Alert>
      )}
      {!ok && v.needs_allowlist && (
        <Alert kind="warn">
          This host is on this machine or a private network, so a DNS record or a well-known file can't prove ownership here.
          An admin can add it to the <strong>Internal host allowlist</strong> in Settings (for example{" "}
          <code>{target.origin.replace(/^https?:\/\//, "")}</code>), then select <em>Re-check</em>.
        </Alert>
      )}
      {!proven && !v.needs_allowlist && (
        <>
          <p>
            Prove you control this site using <strong>one</strong> of these, then select <em>Verify now</em>. Runs that sign in or
            submit forms need an authorised target.{" "}
            {v.strict
              ? "This deployment accepts proof only (require_ownership_proof)."
              : "Until then, suites can still run read-only (page loads only: GET and HEAD requests, no sign-in, robots.txt respected)."}
          </p>
          <div className="verify-methods">
            <div>
              <h4>Option 1 — DNS TXT record</h4>
              <p className="hint">Covers this host and its subdomains.</p>
              {v.instructions?.dns ? (
                <div className="code-row">
                  <pre>
                    <code>{v.instructions.dns}</code>
                  </pre>
                  <CopyButton text={v.instructions.dns} label="Copy record" />
                </div>
              ) : (
                <p className="muted">No DNS instructions available for this host.</p>
              )}
            </div>
            <div>
              <h4>Option 2 — well-known file</h4>
              <p className="hint">
                {v.instructions?.well_known ?? `Serve ${target.origin}/.well-known/ax-launchpad.json`}. The optional fields let
                you control scope: allowed paths, max concurrency and test windows.
              </p>
              <div className="code-row">
                <pre>
                  <code>{wellKnownJson}</code>
                </pre>
                <CopyButton text={wellKnownJson} label="Copy JSON" />
              </div>
            </div>
            <div>
              <h4>Option 3: response header</h4>
              <p className="hint">
                Whoever runs the site's edge (CDN, WAF, load balancer) or the app can add it. No DNS or web team needed.
              </p>
              {v.instructions?.header ? (
                <div className="code-row">
                  <pre>
                    <code>{v.instructions.header.split("   (")[0]}</code>
                  </pre>
                  <CopyButton text={v.instructions.header.split("   (")[0]} label="Copy header" />
                </div>
              ) : null}
            </div>
          </div>
          {isAdmin && !v.strict && v.status !== "attested" && <AttestForm target={target} onChanged={onChanged} />}
        </>
      )}
      {error && <Alert kind="error">{error}</Alert>}
      {canEdit && v.status !== "exempt" && (
        <button
          type="button"
          className="btn"
          disabled={busy}
          onClick={async () => {
            const r = await run(() => apiSend<Target>("POST", `/targets/${target.id}/verify`));
            if (r.ok) onChanged();
          }}
        >
          {busy ? "Checking…" : ok || v.needs_allowlist ? "Re-check now" : "Verify now"}
        </button>
      )}
    </div>
  );
}

export default function Targets() {
  useDocumentTitle("Targets");
  const canEdit = useCan("editor");
  const { data, error, loading, reload } = useApi<Target[]>("/targets");
  const [expanded, setExpanded] = useState<number | null>(null);
  const [toDelete, setToDelete] = useState<Target | null>(null);
  const del = useAction();

  return (
    <>
      <PageHeader
        title="Targets"
        subtitle="The sites agents may test. Signing in and submitting forms need a verified, allowlisted or attested target; any other public site can only be tested read-only."
      />
      {canEdit && (
        <Section title="Add a target" id="add-target">
          <AddTargetForm onCreated={reload} />
        </Section>
      )}
      <Section title="Your targets" id="target-list">
        {loading && !data ? (
          <Loading />
        ) : error && !data ? (
          <ErrorBox error={error} onRetry={reload} />
        ) : !data || data.length === 0 ? (
          <Empty title="No targets yet">
            <p>Add the origin of a staging site, or the demo bank at http://127.0.0.1:8701.</p>
          </Empty>
        ) : (
          <ul className="target-list">
            {data.map((t) => (
              <li key={t.id} className="target">
                <div className="target-head">
                  <div>
                    <h3>{t.name}</h3>
                    <code>{t.origin}</code>
                  </div>
                  <StatusChip status={t.verification.status} />
                  <div className="row-actions">
                    <button
                      type="button"
                      className="btn btn-small"
                      aria-expanded={expanded === t.id}
                      aria-controls={`target-${t.id}-details`}
                      onClick={() => setExpanded(expanded === t.id ? null : t.id)}
                    >
                      {expanded === t.id ? "Hide details" : "Verification & scope"}
                    </button>
                    {canEdit && (
                      <button type="button" className="btn btn-small btn-danger-ghost" onClick={() => setToDelete(t)}>
                        Delete
                      </button>
                    )}
                  </div>
                </div>
                {expanded === t.id && (
                  <div id={`target-${t.id}-details`} className="target-body">
                    <VerificationPanel target={t} onChanged={reload} />
                    <div className="scope">
                      <h4>Scope</h4>
                      <dl className="kv">
                        <dt>Allowed paths</dt>
                        <dd>{t.scope?.allowed_paths?.length ? t.scope.allowed_paths.map((p) => <code key={p}>{p} </code>) : "All paths"}</dd>
                        <dt>Max concurrency</dt>
                        <dd>{t.scope?.max_concurrency ?? "Default"}</dd>
                        <dt>Test windows</dt>
                        <dd>{t.scope?.test_windows?.length ? t.scope.test_windows.join(", ") : "Any time"}</dd>
                        <dt>Added</dt>
                        <dd>{fmtDate(t.created_at)}</dd>
                      </dl>
                      <p className="hint">
                        {t.verification.status === "attested"
                          ? "Scope comes from the attestation."
                          : "Scope comes from the site's well-known file, so the site owner stays in control."}
                      </p>
                    </div>
                  </div>
                )}
              </li>
            ))}
          </ul>
        )}
      </Section>
      <ConfirmDialog
        open={toDelete !== null}
        title="Delete target?"
        danger
        busy={del.busy}
        confirmLabel="Delete target"
        message={
          <>
            <p>
              Delete <strong>{toDelete?.name}</strong> ({toDelete?.origin})? Suites that use it can no longer run.
            </p>
            {del.error && <Alert kind="error">{del.error}</Alert>}
          </>
        }
        onCancel={() => setToDelete(null)}
        onConfirm={async () => {
          if (!toDelete) return;
          const r = await del.run(() => apiSend("DELETE", `/targets/${toDelete.id}`));
          if (r.ok) {
            setToDelete(null);
            reload();
          }
        }}
      />
    </>
  );
}
