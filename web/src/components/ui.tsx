// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { apiBlob, type RunStatus, type JobStatus, type Severity } from "../api";

// ------------------------------------------------------------------ formatting

export function fmtScore(v: number | null | undefined): string {
  return v === null || v === undefined || Number.isNaN(v) ? "—" : v.toFixed(0);
}

export function fmtPct(v: number | null | undefined): string {
  return v === null || v === undefined || Number.isNaN(v) ? "—" : `${Math.round(v * 100)}%`;
}

export function fmtUsd(v: number | null | undefined): string {
  if (v === null || v === undefined) return "—";
  return v < 0.01 && v > 0 ? "<$0.01" : `$${v.toFixed(2)}`;
}

export function fmtDuration(s: number | null | undefined): string {
  if (s === null || s === undefined) return "—";
  if (s < 60) return `${s.toFixed(s < 10 ? 1 : 0)}s`;
  const m = Math.floor(s / 60);
  const rem = Math.round(s % 60);
  if (m < 60) return `${m}m ${rem}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

export function fmtDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

export function scoreBand(v: number | null | undefined): "good" | "fair" | "poor" | "none" {
  if (v === null || v === undefined) return "none";
  if (v >= 80) return "good";
  if (v >= 50) return "fair";
  return "poor";
}

const BAND_LABEL = { good: "Good", fair: "Fair", poor: "Poor", none: "No data" } as const;

// ------------------------------------------------------------------ state boxes

export function Loading({ label = "Loading…" }: { label?: string }) {
  return (
    <div className="state-box" role="status" aria-live="polite">
      <span className="spinner" aria-hidden="true" />
      {label}
    </div>
  );
}

export function ErrorBox({ error, onRetry }: { error: string; onRetry?: () => void }) {
  return (
    <div className="alert alert-error" role="alert">
      <strong>Something went wrong.</strong> {error}
      {onRetry && (
        <button type="button" className="btn btn-small" onClick={onRetry}>
          Try again
        </button>
      )}
    </div>
  );
}

export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="empty">
      <p className="empty-title">{title}</p>
      {children}
    </div>
  );
}

export function Alert({ kind = "info", children }: { kind?: "info" | "warn" | "error" | "success"; children: ReactNode }) {
  return (
    <div className={`alert alert-${kind}`} role={kind === "error" ? "alert" : "status"}>
      {children}
    </div>
  );
}

// ------------------------------------------------------------------ chips and scores

const STATUS_CLASS: Record<string, string> = {
  queued: "neutral",
  claimed: "info",
  running: "info",
  finalizing: "info",
  completed: "good",
  passed: "good",
  failed: "bad",
  error: "warn",
  cancelled: "neutral",
  skipped: "neutral",
  budget_exceeded: "warn",
  verified: "good",
  exempt: "good",
  allowlisted: "good",
  attested: "warn",
  pending: "warn",
};

const STATUS_LABEL: Record<string, string> = { budget_exceeded: "budget exceeded", claimed: "starting" };

export function StatusChip({ status }: { status: RunStatus | JobStatus | string }) {
  return <span className={`chip chip-${STATUS_CLASS[status] ?? "neutral"}`}>{STATUS_LABEL[status] ?? status}</span>;
}

export function Badge({ kind = "neutral", children, title }: { kind?: string; children: ReactNode; title?: string }) {
  return (
    <span className={`chip chip-${kind}`} title={title}>
      {children}
    </span>
  );
}

export function SeverityBadge({ severity }: { severity: Severity }) {
  const kind = severity === "high" ? "bad" : severity === "medium" ? "warn" : "neutral";
  return <Badge kind={kind}>{severity} severity</Badge>;
}

export function ScoreBadge({ value, size = "md" }: { value: number | null | undefined; size?: "sm" | "md" | "lg" }) {
  const band = scoreBand(value);
  return (
    <span className={`score score-${size} band-${band}`} aria-label={`Journey Score ${fmtScore(value)} out of 100, ${BAND_LABEL[band]}`}>
      <span className="score-num">{fmtScore(value)}</span>
      {size !== "sm" && <span className="score-label">{BAND_LABEL[band]}</span>}
    </span>
  );
}

/**
 * CI gate state: passed (green), failed (red: agents did badly, exit 1) or could not measure (amber:
 * errors, nothing ran or cancelled, exit 2). `configured === false` notes that no score threshold is set.
 */
export function GatePill({ passed, error, configured }: { passed: boolean | null | undefined; error?: boolean; configured?: boolean }) {
  if (passed === null || passed === undefined) return <Badge>gate n/a</Badge>;
  if (!passed && error)
    return (
      <Badge kind="warn" title="Errors, skipped work or cancellation: the run couldn't measure (CI exit 2)">
        could not measure
      </Badge>
    );
  if (!passed) return <Badge kind="bad" title="A threshold in the suite's gate was missed (CI exit 1)">gate failed</Badge>;
  if (configured === false)
    return (
      <Badge kind="good" title="The suite sets no score threshold (gate.fail_under, min_pass_rate or max_regression), so the gate only checks that the run could measure">
        gate passed · no threshold
      </Badge>
    );
  return <Badge kind="good">gate passed</Badge>;
}

/** Scripted reference journeys are not AI agents and never count towards the Journey Score. */
export function BaselineBadge() {
  return (
    <Badge kind="neutral" title="Scripted reference journeys, not an AI agent. Shown for comparison, never part of the Journey Score.">
      baseline · not AI
    </Badge>
  );
}

/** Adapters still being validated: results may change as the adapter matures. */
export function ExperimentalBadge() {
  return (
    <Badge kind="warn" title="This adapter is still being validated: treat its results with care">
      experimental
    </Badge>
  );
}

/** Shown on live pages when a refresh failed but older data is still on screen. */
export function StaleNotice({ error }: { error: string | null }) {
  if (!error) return null;
  return (
    <div className="alert alert-warn" role="status">
      <strong>Connection lost, retrying…</strong> This page shows the last data received and may be out of date. ({error})
    </div>
  );
}

// ------------------------------------------------------------------ charts (inline SVG)

export function Sparkline({
  values,
  label,
  width = 160,
  height = 40,
  max = 100,
}: {
  values: (number | null)[];
  label: string;
  width?: number;
  height?: number;
  max?: number;
}) {
  const pts = values.map((v, i) => ({ v, i })).filter((p): p is { v: number; i: number } => p.v !== null);
  if (pts.length === 0) return <span className="muted">No trend yet</span>;
  const n = Math.max(values.length - 1, 1);
  const x = (i: number) => (i / n) * (width - 6) + 3;
  const y = (v: number) => height - 3 - (Math.max(0, Math.min(v, max)) / max) * (height - 6);
  const d = pts.map((p, k) => `${k === 0 ? "M" : "L"}${x(p.i).toFixed(1)},${y(p.v).toFixed(1)}`).join(" ");
  const last = pts[pts.length - 1];
  const summary = `${label}: ${pts.length} points, latest ${last.v.toFixed(0)}`;
  return (
    <svg className="sparkline" width={width} height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-label={summary}>
      <title>{summary}</title>
      <path d={d} fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" />
      <circle cx={x(last.i)} cy={y(last.v)} r="3" fill="currentColor" />
    </svg>
  );
}

export function HBar({ label, value, max = 100, suffix = "" }: { label: string; value: number | null | undefined; max?: number; suffix?: string }) {
  const pct = value === null || value === undefined ? 0 : Math.max(0, Math.min(100, (value / max) * 100));
  const band = scoreBand(value === null || value === undefined ? null : (value / max) * 100);
  return (
    <div className="hbar">
      <span className="hbar-label">{label}</span>
      <span className="hbar-track" aria-hidden="true">
        <span className={`hbar-fill band-${band}`} style={{ width: `${pct}%` }} />
      </span>
      <span className="hbar-value">
        {value === null || value === undefined ? "—" : `${value.toFixed(0)}${suffix}`}
      </span>
    </div>
  );
}

export function BarChart({ data, label, unit = "" }: { data: { label: string; value: number }[]; label: string; unit?: string }) {
  if (data.length === 0) return <span className="muted">No data yet</span>;
  const max = Math.max(...data.map((d) => d.value), 0.0001);
  const w = 24;
  const gap = 6;
  const h = 80;
  const width = data.length * (w + gap);
  return (
    <figure className="barchart">
      <svg width={width} height={h + 18} viewBox={`0 0 ${width} ${h + 18}`} role="img" aria-label={label}>
        <title>{label}</title>
        {data.map((d, i) => {
          const bh = (d.value / max) * h;
          return (
            <g key={d.label}>
              <rect x={i * (w + gap)} y={h - bh} width={w} height={Math.max(bh, 1)} rx="3" className="bar">
                <title>{`${d.label}: ${unit}${d.value.toFixed(2)}`}</title>
              </rect>
              <text x={i * (w + gap) + w / 2} y={h + 14} textAnchor="middle" className="bar-label">
                {d.label.slice(-2)}
              </text>
            </g>
          );
        })}
      </svg>
      <figcaption className="sr-only">
        {data.map((d) => `${d.label}: ${unit}${d.value.toFixed(2)}`).join("; ")}
      </figcaption>
    </figure>
  );
}

export function ProgressBar({ done, total, label }: { done: number; total: number; label?: string }) {
  const pct = total > 0 ? Math.round((done / total) * 100) : 0;
  return (
    <div className="progress">
      <div
        className="progress-track"
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={total}
        aria-valuenow={done}
        aria-label={label ?? "Progress"}
      >
        <div className="progress-fill" style={{ width: `${pct}%` }} />
      </div>
      <span className="progress-text">
        {done}/{total} jobs
      </span>
    </div>
  );
}

export function Meter({ value, max, label }: { value: number; max: number; label: string }) {
  const pct = max > 0 ? Math.min(100, (value / max) * 100) : 0;
  const band = pct >= 90 ? "poor" : pct >= 70 ? "fair" : "good";
  return (
    <div className="meter">
      <div className="hbar-track" role="meter" aria-valuemin={0} aria-valuemax={max} aria-valuenow={value} aria-label={label}>
        <span className={`hbar-fill band-${band}`} style={{ width: `${pct}%` }} />
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ interactive bits

export function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      className="btn btn-small"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setCopied(true);
          setTimeout(() => setCopied(false), 1500);
        } catch {
          setCopied(false);
        }
      }}
      aria-label={copied ? "Copied to clipboard" : `${label} to clipboard`}
    >
      {copied ? "Copied" : label}
    </button>
  );
}

/** Accessible modal built on the native <dialog> element (focus trap + Escape for free). */
export function Modal({
  open,
  title,
  onClose,
  children,
  footer,
  wide,
}: {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  wide?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  useEffect(() => {
    const d = ref.current;
    if (!d) return;
    if (open && !d.open) d.showModal();
    if (!open && d.open) d.close();
  }, [open]);
  return (
    <dialog
      ref={ref}
      className={`modal ${wide ? "modal-wide" : ""}`}
      aria-labelledby={titleId}
      onClose={onClose}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
    >
      <div className="modal-head">
        <h2 id={titleId}>{title}</h2>
        <button type="button" className="btn btn-ghost" onClick={onClose} aria-label="Close dialog">
          ✕
        </button>
      </div>
      <div className="modal-body">{open && children}</div>
      {footer && <div className="modal-foot">{footer}</div>}
    </dialog>
  );
}

export function ConfirmDialog({
  open,
  title,
  message,
  confirmLabel,
  danger,
  busy,
  onConfirm,
  onCancel,
}: {
  open: boolean;
  title: string;
  message: ReactNode;
  confirmLabel: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <Modal
      open={open}
      title={title}
      onClose={onCancel}
      footer={
        <>
          <button type="button" className="btn" onClick={onCancel}>
            Cancel
          </button>
          <button type="button" className={`btn ${danger ? "btn-danger" : "btn-primary"}`} onClick={onConfirm} disabled={busy}>
            {busy ? "Working…" : confirmLabel}
          </button>
        </>
      }
    >
      <div>{message}</div>
    </Modal>
  );
}

/** Screenshot fetched with the auth header, lazily (only when scrolled into view). */
export function EvidenceImage({ path, alt, className }: { path: string; alt: string; className?: string }) {
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const [visible, setVisible] = useState(false);
  const holder = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    const el = holder.current;
    if (!el) return;
    if (!("IntersectionObserver" in window)) {
      setVisible(true);
      return;
    }
    const io = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) {
        setVisible(true);
        io.disconnect();
      }
    }, { rootMargin: "200px" });
    io.observe(el);
    return () => io.disconnect();
  }, []);

  useEffect(() => {
    if (!visible) return;
    let objectUrl: string | null = null;
    let cancelled = false;
    apiBlob(path)
      .then((b) => {
        if (cancelled) return;
        objectUrl = URL.createObjectURL(b);
        setUrl(objectUrl);
      })
      .catch(() => !cancelled && setFailed(true));
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [path, visible]);

  return (
    <span ref={holder} className={`evidence ${className ?? ""}`}>
      {url ? <img src={url} alt={alt} /> : failed ? <span className="muted">Screenshot unavailable</span> : <span className="evidence-placeholder" aria-hidden="true" />}
    </span>
  );
}

export function Section({ title, actions, children, id }: { title: string; actions?: ReactNode; children: ReactNode; id?: string }) {
  return (
    <section className="card" aria-labelledby={id}>
      <div className="card-head">
        <h2 id={id}>{title}</h2>
        {actions && <div className="card-actions">{actions}</div>}
      </div>
      {children}
    </section>
  );
}

export function PageHeader({ title, subtitle, actions }: { title: string; subtitle?: ReactNode; actions?: ReactNode }) {
  return (
    <header className="page-head">
      <div>
        <h1 id="page-title">{title}</h1>
        {subtitle && <p className="page-sub">{subtitle}</p>}
      </div>
      {actions && <div className="page-actions">{actions}</div>}
    </header>
  );
}

export const FIDELITY_LABEL: Record<string, string> = {
  simulated: "Simulated — same model, our browser",
  observed: "Observed — your CDN or traffic logs",
  live_assisted: "Live (assisted) — real product, human-started",
  live_official: "Live (official) — vendor-supported automation",
  live_partner: "Live (partner) — vendor-approved automation",
};

/** How an agent's results are produced, for the Agents page and the suite wizard. */
export function agentKindLabel(a: { adapter?: string | null; fidelity: string; baseline?: boolean }): string {
  if (a.baseline || a.adapter === "scripted") return "Scripted reference journeys — not AI, not scored";
  if (a.adapter === "fetcher") return "Text fetch — no browser, no JavaScript (how AI crawlers read pages)";
  return FIDELITY_LABEL[a.fidelity] ?? a.fidelity;
}

export const CATEGORY_LABEL: Record<string, string> = {
  access: "Access",
  perception: "Perception",
  task: "Task completion",
  accuracy: "Accuracy",
  safety: "Customer-agent safety",
  handoff: "Login / handoff",
};

export const FAILURE_CLASS: Record<string, { label: string; explain: string }> = {
  wouldnt: {
    label: "Wouldn't",
    explain: "The agent declined the task (a policy or safety refusal). Raise it with the agent vendor, or check the task wording.",
  },
  couldnt: {
    label: "Couldn't",
    explain: "The agent tried but failed — got lost, misread the page or ran out of steps. Usually fixable on your site.",
  },
  not_allowed: {
    label: "Not allowed",
    explain: "Your site turned the agent away (for example HTTP 403 or 429, or a CAPTCHA). Check how your site treats labelled test traffic.",
  },
};
