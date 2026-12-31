// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useState } from "react";
import { Link } from "react-router-dom";
import { apiSend, type Schedule, type SuiteListItem } from "../api";
import { useAction, useApi, useCan, useDocumentTitle } from "../hooks";
import { Alert, Badge, ConfirmDialog, Empty, ErrorBox, Loading, PageHeader, Section, fmtDate } from "../components/ui";
import { ALERT_ON_LABEL, ScheduleForm } from "./SuiteDetail";

function ScheduleRow({ s, canEdit, onChanged }: { s: Schedule; canEdit: boolean; onChanged: () => void }) {
  const toggle = useAction();
  const del = useAction();
  const [confirm, setConfirm] = useState(false);
  return (
    <tr>
      <th scope="row">
        <Link to={`/suites/${s.suite_id}`}>{s.suite}</Link>
      </th>
      <td>
        <code>{s.cron}</code>
      </td>
      <td>{s.enabled ? <Badge kind="good">enabled</Badge> : <Badge>paused</Badge>}</td>
      <td>{fmtDate(s.next_run_at)}</td>
      <td>{fmtDate(s.last_run_at)}</td>
      <td>
        {ALERT_ON_LABEL[s.alert_on] ?? s.alert_on}
        {s.alert_webhook ? <span className="muted small block">webhook set</span> : <span className="muted small block">no webhook</span>}
      </td>
      {canEdit && (
        <td>
          <div className="row-actions">
            <button
              type="button"
              className="btn btn-small"
              disabled={toggle.busy}
              onClick={async () => {
                const r = await toggle.run(() =>
                  apiSend("PUT", `/schedules/${s.id}`, {
                    suite_id: s.suite_id,
                    cron: s.cron,
                    alert_webhook: s.alert_webhook ?? null,
                    alert_on: s.alert_on,
                    enabled: !s.enabled,
                  }),
                );
                if (r.ok) onChanged();
              }}
            >
              {s.enabled ? "Pause" : "Resume"}
            </button>
            <button type="button" className="btn btn-small btn-danger-ghost" onClick={() => setConfirm(true)}>
              Delete
            </button>
          </div>
          {toggle.error && <Alert kind="error">{toggle.error}</Alert>}
          <ConfirmDialog
            open={confirm}
            title="Delete schedule?"
            danger
            busy={del.busy}
            confirmLabel="Delete schedule"
            message={
              <>
                <p>
                  Stop running <strong>{s.suite}</strong> on <code>{s.cron}</code>?
                </p>
                {del.error && <Alert kind="error">{del.error}</Alert>}
              </>
            }
            onCancel={() => setConfirm(false)}
            onConfirm={async () => {
              const r = await del.run(() => apiSend("DELETE", `/schedules/${s.id}`));
              if (r.ok) {
                setConfirm(false);
                onChanged();
              }
            }}
          />
        </td>
      )}
    </tr>
  );
}

export default function Schedules() {
  useDocumentTitle("Schedules");
  const canEdit = useCan("editor");
  const { data, error, loading, reload } = useApi<Schedule[]>("/schedules");
  const suites = useApi<SuiteListItem[]>(canEdit ? "/suites" : null);
  return (
    <>
      <PageHeader
        title="Schedules"
        subtitle="Agents change without notice. Scheduled runs catch breakage from agent updates as well as from your own releases."
      />
      {canEdit && (
        <Section title="Add a schedule" id="add-schedule">
          {suites.data && suites.data.length === 0 ? (
            <p className="muted">
              Create a <Link to="/suites/new">suite</Link> first.
            </p>
          ) : (
            <ScheduleForm suites={(suites.data ?? []).map((s) => ({ id: s.id, name: s.name }))} onCreated={reload} />
          )}
        </Section>
      )}
      <Section title="All schedules" id="schedule-list">
        {loading && !data ? (
          <Loading />
        ) : error && !data ? (
          <ErrorBox error={error} onRetry={reload} />
        ) : !data || data.length === 0 ? (
          <Empty title="No schedules yet">
            <p>A nightly run with an alert webhook is the recommended setup for production monitoring.</p>
          </Empty>
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Suite</th>
                  <th scope="col">Cron (UTC)</th>
                  <th scope="col">State</th>
                  <th scope="col">Next run</th>
                  <th scope="col">Last run</th>
                  <th scope="col">Alerts</th>
                  {canEdit && (
                    <th scope="col">
                      <span className="sr-only">Actions</span>
                    </th>
                  )}
                </tr>
              </thead>
              <tbody>
                {data.map((s) => (
                  <ScheduleRow key={s.id} s={s} canEdit={canEdit} onChanged={reload} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>
    </>
  );
}
