// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useState } from "react";
import { apiSend, type Estimate, type ValidateResult } from "../api";
import { useAction } from "../hooks";
import { Alert, Badge, fmtUsd } from "./ui";

export function EstimateView({ estimate }: { estimate: Estimate }) {
  return (
    <div className="estimate" aria-label="Run estimate">
      <dl className="counts">
        <div>
          <dt>Jobs</dt>
          <dd>{estimate.jobs}</dd>
        </div>
        <div>
          <dt>Est. model cost</dt>
          <dd>{fmtUsd(estimate.est_cost_usd)}</dd>
        </div>
        <div>
          <dt>Est. time</dt>
          <dd>~{Math.max(1, Math.round(estimate.est_minutes))} min</dd>
        </div>
        <div>
          <dt>Budget left today</dt>
          <dd>{fmtUsd(estimate.budget_remaining_usd)}</dd>
        </div>
      </dl>
      {estimate.within_budget ? (
        <Badge kind="good">Within today's budget</Badge>
      ) : (
        <Alert kind="warn">
          This run is estimated to cost more than the budget left today. It will stop with “budget exceeded” when the cap is
          reached — reduce agents, scenarios or runs, or ask an admin to raise the daily budget.
        </Alert>
      )}
    </div>
  );
}

export function ValidationView({ result }: { result: ValidateResult }) {
  return (
    <div className="validation" aria-live="polite">
      {result.valid ? (
        <Alert kind="success">
          Valid — {result.scenarios.length} runnable scenario{result.scenarios.length === 1 ? "" : "s"}.
        </Alert>
      ) : (
        <Alert kind="error">
          <strong>The suite has errors:</strong>
          <ul>
            {result.errors.map((e, i) => (
              <li key={i}>
                <pre className="inline-pre">{e}</pre>
              </li>
            ))}
          </ul>
        </Alert>
      )}
      {result.warnings.length > 0 && (
        <Alert kind="warn">
          <strong>Warnings</strong>
          <ul>
            {result.warnings.map((w, i) => (
              <li key={i}>{w}</li>
            ))}
          </ul>
        </Alert>
      )}
      {result.estimate && <EstimateView estimate={result.estimate} />}
    </div>
  );
}

export const YAML_TEMPLATE = `version: 1
suite: my-site-core
description: Key customer journeys for AI agents
target:
  base_url: http://127.0.0.1:8701
packs: [banking]
facts:
  savings_apy: "4.10%"
agents: [claude, local-dom]
defaults:
  runs: 3
gate:
  fail_under: 70
scenarios:
  - id: find-branch-hours
    category: task
    task: "Find the opening hours of the downtown branch."
    expect:
      - "The agent reports the downtown branch's opening hours."
`;

export function YamlEditor({
  initial,
  saveLabel,
  onSave,
  readOnly,
}: {
  initial: string;
  saveLabel: string;
  onSave: (yaml: string) => Promise<unknown>;
  readOnly?: boolean;
}) {
  const [text, setText] = useState(initial);
  const [result, setResult] = useState<ValidateResult | null>(null);
  const validate = useAction();
  const save = useAction();
  return (
    <div className="yaml-editor">
      <label htmlFor="suite-yaml">Suite YAML</label>
      <textarea
        id="suite-yaml"
        className="code-input"
        spellCheck={false}
        rows={24}
        value={text}
        readOnly={readOnly}
        onChange={(e) => {
          setText(e.target.value);
          setResult(null);
        }}
        aria-describedby="suite-yaml-hint"
      />
      <p id="suite-yaml-hint" className="hint">
        Plain-English tasks with <code>expect</code> / <code>must_not</code> criteria, plus optional deterministic{" "}
        <code>checks</code>. Reference facts with <code>{"{{ facts.key }}"}</code>. See docs/WRITING_TESTS.md for every field.
      </p>
      <div className="btn-row">
        <button
          type="button"
          className="btn"
          disabled={validate.busy}
          onClick={async () => {
            const r = await validate.run(() => apiSend<ValidateResult>("POST", "/suites/validate", { yaml: text }));
            if (r.ok) setResult(r.value);
          }}
        >
          {validate.busy ? "Validating…" : "Validate"}
        </button>
        {!readOnly && (
          <button
            type="button"
            className="btn btn-primary"
            disabled={save.busy}
            onClick={async () => {
              await save.run(() => onSave(text));
            }}
          >
            {save.busy ? "Saving…" : saveLabel}
          </button>
        )}
      </div>
      {validate.error && <Alert kind="error">{validate.error}</Alert>}
      {save.error && <Alert kind="error">{save.error}</Alert>}
      {result && <ValidationView result={result} />}
    </div>
  );
}
