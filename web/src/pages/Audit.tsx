// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useState } from "react";
import { type AuditEntry } from "../api";
import { useApi, useCan, useDocumentTitle } from "../hooks";
import { Alert, Empty, ErrorBox, Loading, PageHeader, Section, fmtDate } from "../components/ui";

export default function Audit() {
  useDocumentTitle("Audit log");
  const isAdmin = useCan("admin");
  const [q, setQ] = useState("");
  const { data, error, loading, reload } = useApi<AuditEntry[]>(isAdmin ? "/audit?limit=500" : null);
  if (!isAdmin) {
    return (
      <>
        <PageHeader title="Audit log" />
        <Alert kind="warn">Only admins can view the audit log.</Alert>
      </>
    );
  }
  const needle = q.trim().toLowerCase();
  const rows = (data ?? []).filter(
    (e) =>
      !needle ||
      [e.actor, e.action, e.object_type ?? "", e.object_id ?? "", JSON.stringify(e.details ?? {})].join(" ").toLowerCase().includes(needle),
  );
  return (
    <>
      <PageHeader title="Audit log" subtitle="Who did what, and when: runs started, settings changed, tokens created, targets verified." />
      <Section
        title="Events"
        id="audit"
        actions={
          <div className="field inline">
            <label htmlFor="audit-q">Filter</label>
            <input id="audit-q" type="search" value={q} onChange={(e) => setQ(e.target.value)} placeholder="actor, action, object…" />
          </div>
        }
      >
        {loading && !data ? (
          <Loading />
        ) : error && !data ? (
          <ErrorBox error={error} onRetry={reload} />
        ) : rows.length === 0 ? (
          <Empty title={needle ? "No matching events" : "No events yet"} />
        ) : (
          <div className="table-wrap">
            <table className="table small">
              <thead>
                <tr>
                  <th scope="col">When</th>
                  <th scope="col">Actor</th>
                  <th scope="col">Action</th>
                  <th scope="col">Object</th>
                  <th scope="col">Details</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((e) => (
                  <tr key={e.id}>
                    <td>{fmtDate(e.at)}</td>
                    <td>{e.actor}</td>
                    <th scope="row">
                      <code>{e.action}</code>
                    </th>
                    <td>{e.object_type ? `${e.object_type} ${e.object_id ?? ""}` : "—"}</td>
                    <td className="break">{e.details && Object.keys(e.details).length > 0 ? <code>{JSON.stringify(e.details)}</code> : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>
    </>
  );
}
