# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Report writers: HTML (people), JSON (machines), JUnit XML (CI), Markdown (PRs / chat)."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

from .. import __version__
from ..config import get_config
from ..models import JobResult, RunSummary

_env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"),
                   autoescape=select_autoescape(["html", "j2"]), trim_blocks=True, lstrip_blocks=True)

#: Opt-in unredacted recordings (browser.RECORDING_FILES): what each is, its content type and how to open it.
RECORDING_INFO: dict[str, dict[str, str]] = {
    "video.webm": {"kind": "video", "label": "Screen video", "type": "video/webm",
                   "how": "Plays in Chrome, Edge or Firefox (drag it onto a browser tab), or in VLC."},
    "trace.zip": {"kind": "trace", "label": "Playwright trace", "type": "application/zip",
                  "how": "Run npx playwright show-trace trace.zip, or drop it on trace.playwright.dev "
                         "(the viewer opens the file locally in your browser; it is not uploaded)."},
    "network.har": {"kind": "har", "label": "Network log (HAR)", "type": "application/json",
                    "how": "Browser devtools > Network tab > Import HAR file (the upload arrow), or any HAR viewer."},
}
RECORDING_WARNING = ("Unredacted: these files hold everything the browser saw and sent, including typed passwords, "
                     "cookies, tokens and full page content. Editors and admins only; share them with care.")
RECORDING_LINK_TTL_S = 900  # signed recording links (reports, the web UI) expire after 15 minutes


def recording_sig_scope(path: str) -> str:
    """What a recording link signs. Different from the plain evidence path, so a signature minted for a
    screenshot (e.g. in a viewer's masked report) can never open a recording."""
    return f"recording/{path}"


def without_recordings(job: dict) -> dict:
    """A job result (as stored: the DB row, result.json) for someone who may not see recordings (viewers,
    runners): no recording file names, and none of the job-log notes about them."""
    events = job.get("events")
    return {**job, "recordings": [],
            "events": [e for e in events if not (isinstance(e, dict) and e.get("action") == "recording")]
            if isinstance(events, list) else events}


CLASS_TEXT = {
    "wouldnt": "Wouldn't — the agent declined for policy or safety reasons",
    "couldnt": "Couldn't — the agent tried but failed or got it wrong",
    "not_allowed": "Not allowed — the site blocked or challenged the agent",
}


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{round(v * 100)}%"


def _color(v: float | None) -> str:
    # All at least 4.5:1 against white (cell text) and as text on white (scores): WCAG AA.
    if v is None:
        return "#6b7280"
    if v >= 0.85:
        return "#15803d"
    if v >= 0.6:
        return "#4d7c0f"
    if v >= 0.34:
        return "#b45309"
    return "#b91c1c"


GATE_LABEL = {"passed": "passed", "failed": "failed", "error": "could not measure"}


def gate_state(summary: RunSummary) -> str:
    g = summary.gate
    return "error" if g and g.error else ("passed" if g and g.passed else "failed")


def _score_color(v: float | None) -> str:
    return _color(None if v is None else v / 100)


_env.filters["pct"] = _pct
_env.filters["cellcolor"] = _color
_env.filters["scorecolor"] = _score_color


def _band(v: float | None) -> str:
    """CSS class for score text, so light and dark mode each get a colour with enough contrast."""
    if v is None:
        return "band-none"
    v = v / 100
    return "band-hi" if v >= 0.85 else "band-good" if v >= 0.6 else "band-mid" if v >= 0.34 else "band-low"


_env.filters["scoreband"] = _band


def _steps(n: float | int | None) -> str:
    """'1 step', '31 steps', '2.5 steps' (a median can fall between two runs)."""
    if n is None:
        return ""
    v = int(n) if float(n).is_integer() else round(float(n), 1)
    return f"{v} step" + ("" if v == 1 else "s")


_env.filters["steps"] = _steps

_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_BOLD = re.compile(r"\*\*([^*\n]+)\*\*")


def _answer(text: str | None) -> Markup:
    """An agent's answer with its common Markdown shown as formatting: paragraphs, "- " lists and **bold**.
    The text is untrusted, so every line is HTML-escaped first and only these few tags are added."""
    if not text:
        return Markup("—")
    blocks: list[str] = []
    para: list[str] = []
    items: list[str] = []

    def inline(line: str) -> str:
        return _BOLD.sub(r"<strong>\1</strong>", str(Markup.escape(line)))

    def flush() -> None:
        if para:
            blocks.append("<p>" + "<br>".join(inline(x) for x in para) + "</p>")
            para.clear()
        if items:
            blocks.append("<ul>" + "".join(f"<li>{inline(x)}</li>" for x in items) + "</ul>")
            items.clear()

    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.strip():
            flush()
        elif _BULLET.match(line):
            if para:
                flush()
            items.append(_BULLET.sub("", line))
        else:
            if items:
                flush()
            para.append(line)
    flush()
    return Markup("".join(blocks))  # noqa: S704 - every piece of the answer was escaped in inline()


_env.filters["answer"] = _answer


def ticket_text(issue, summary: RunSummary) -> str:
    """Plain text for a bug tracker or a coding agent; autoescaped when rendered into HTML."""
    lines = [f"[AX Launchpad] {issue.title}", "",
             f"Severity: {issue.severity}. Found in run #{summary.run_id} ({summary.suite} against {summary.target})",
             "",
             f"What happened: {issue.detail}"]
    if issue.fix:
        lines += ["", f"Suggested fix: {issue.fix}"]
    if issue.wcag:
        lines.append(f"WCAG: {issue.wcag}")
    if issue.urls:
        lines += ["", "Pages:", *[f"- {u}" for u in issue.urls]]
    lines += ["", f"Scenarios: {', '.join(issue.scenarios) or '-'}", f"Agents: {', '.join(issue.agents) or '-'}",
              "", "Acceptance: re-run the scenarios above; the issue no longer appears and their pass rates hold."]
    return "\n".join(lines)


def render_html(summary: RunSummary, jobs: list[JobResult], evidence_url: Callable[[str, str], str],
                recording_url: Callable[[str, str], str] | None = None, recording_note: str | None = None) -> str:
    """recording_url links a job's unredacted recordings; None (the default, and every masked render for
    viewers and runners) leaves them out of the report entirely, file names and job-log notes included."""
    if recording_url is None:
        jobs = [j.model_copy(update={"recordings": [], "events": [e for e in j.events if e.action != "recording"]})
                for j in jobs]
    by_scenario: dict[str, list[JobResult]] = {}
    for j in sorted(jobs, key=lambda j: (j.scenario_id, j.agent, j.repetition)):
        by_scenario.setdefault(j.scenario_id, []).append(j)
    return _env.get_template("report.html.j2").render(
        s=summary, jobs=jobs, by_scenario=by_scenario, evidence_url=evidence_url,
        class_text=CLASS_TEXT, version=__version__, ticket_text=ticket_text,
        categories=["task", "access", "perception", "accuracy", "safety", "handoff"],
        recording_url=recording_url, recording_info=RECORDING_INFO, recording_warning=RECORDING_WARNING,
        recording_note=recording_note,
    )


def render_junit(summary: RunSummary, jobs: list[JobResult]) -> str:
    g = summary.gate
    gate_fail, gate_err = int(bool(g and not g.passed and not g.error)), int(bool(g and g.error))
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           f'<testsuites name={quoteattr("ax-launchpad:" + summary.suite)} '
           f'tests="{len(jobs) + 1}" failures="{sum(j.status == "failed" for j in jobs) + gate_fail}" '
           f'errors="{sum(j.status == "error" for j in jobs) + gate_err}" '
           f'skipped="{sum(j.status in ("skipped", "cancelled") for j in jobs)}">']
    for agent in summary.agents:
        aj = [j for j in jobs if j.agent == agent]
        out.append(f'  <testsuite name={quoteattr(agent)} tests="{len(aj)}" '
                   f'failures="{sum(j.status == "failed" for j in aj)}" errors="{sum(j.status == "error" for j in aj)}" '
                   f'skipped="{sum(j.status in ("skipped", "cancelled") for j in aj)}">')
        for j in aj:
            name = quoteattr(f"{j.scenario_id} [{agent}] #{j.repetition}")
            out.append(f'    <testcase classname={quoteattr(summary.suite + "." + j.scenario_id)} name={name} '
                       f'time="{j.duration_s:.1f}">')
            if j.status == "failed":
                reasons = [c.detail for c in j.checks if c.passed is False]
                if not j.judge_advisory:  # advisory (local) judges flag for review; they didn't fail the run
                    reasons += [f"{v.kind}: {v.criterion} — {v.reason}" for v in j.criteria if v.verdict == "fail"]
                msg = f"{j.outcome}" + (f" ({CLASS_TEXT[j.failure_class]})" if j.failure_class else "")
                out.append(f"      <failure message={quoteattr(msg)}>{escape(chr(10).join(reasons) or msg)}</failure>")
            elif j.status == "error":
                out.append(f"      <error message={quoteattr(j.error or 'error')}/>")
            elif j.status in ("skipped", "cancelled"):
                out.append(f"      <skipped message={quoteattr(j.error or j.status)}/>")
            out.append("    </testcase>")
        out.append("  </testsuite>")
    # The gate as its own test case, so CI test views and the exit code always agree.
    out.append(f'  <testsuite name="gate" tests="1" failures="{gate_fail}" errors="{gate_err}">')
    out.append(f'    <testcase classname={quoteattr(summary.suite + ".gate")} name="Agent Journey Score gate">')
    if g and not g.passed:
        tag = "error" if g.error else "failure"
        prefix = "could not measure: " if g.error else ""
        out.append(f"      <{tag} message={quoteattr((prefix + '; '.join(g.reasons))[:500])}/>")
    if g and g.notes:
        out.append(f"      <system-out>{escape(chr(10).join(g.notes))}</system-out>")
    out.append("    </testcase>")
    out.append("  </testsuite>")
    out.append("</testsuites>")
    return "\n".join(out) + "\n"


def render_markdown(summary: RunSummary, link: str | None = None) -> str:
    state = gate_state(summary)
    gate = {"passed": "✅ passed", "failed": "❌ failed", "error": "⚠️ could not measure"}[state]
    cmp = summary.comparison or {}
    vs = (f" ({-cmp['drop']:+.1f} vs run #{cmp['previous_run_id']} over {cmp['cells']} shared scenario/agent "
          f"cell(s))" if cmp.get("cells") and cmp.get("drop") is not None else "")
    lines = [f"## AX Launchpad — `{summary.suite}`",
             "",
             f"**Agent Journey Score: {summary.readiness if summary.readiness is not None else 'n/a'}**"
             + vs + (" (baseline only: no AI agent ran)" if summary.baseline_only else "")
             + f" · Gate: {gate} · Cost: ${summary.cost_usd:.2f} · Fidelity: simulated",
             ""]
    if summary.authorization:
        auth = " ".join(summary.authorization.replace("|", "/").replace("`", "'").split())[:400]
        lines += [f"Authorised by: {auth}", ""]
    n = summary.counts
    tallies = [f"{n[k]} {k}" for k in ("passed", "failed", "error", "skipped", "cancelled") if n.get(k)]
    if tallies:
        lines += [f"Jobs: {', '.join(tallies)}", ""]
    if summary.gate and summary.gate.reasons:
        lines += [f"- {r}" for r in summary.gate.reasons[:10]] + [""]
    if summary.gate and summary.gate.notes:
        lines += [f"- ℹ️ {r}" for r in summary.gate.notes[:5]] + [""]
    if summary.warnings:
        lines += [f"> ⚠️ {w}" for w in summary.warnings[:8]] + [""]
    lines.append("| Scenario | " + " | ".join(f"{a} (baseline, not AI)" if a in summary.baselines else a
                                             for a in summary.agents) + " |")
    lines.append("|---|" + "---|" * len(summary.agents))
    for sc in summary.scenarios:
        row = summary.matrix.get(sc["id"], {})
        cells = []
        for a in summary.agents:
            c = row.get(a)
            if not c or (c.pass_rate is None and not c.runs):
                cells.append("skipped" if c and c.outcomes.get("skipped") else
                             "cancelled" if c and c.outcomes.get("cancelled") else "n/a")
                continue
            if c.pass_rate is None:
                cells.append("⚠️ error")
                continue
            icon = "🟢" if (c.pass_rate or 0) >= 0.85 else "🟡" if (c.pass_rate or 0) >= 0.34 else "🔴"
            cells.append(f"{icon} {_pct(c.pass_rate)}")
        lines.append(f"| {sc['title']} | " + " | ".join(cells) + " |")
    if summary.top_issues:
        lines += ["", "**Top issues**", ""]
        for i in summary.top_issues[:5]:
            lines.append(f"- **{i.title}** ({i.severity}) — {i.fix or i.detail}")
    if summary.regressions:
        lines += ["", "**Regressions**", ""]
        lines += [f"- {r.scenario_id} on {r.agent}: {_pct(r.previous)} → {_pct(r.current)}" for r in summary.regressions]
    if link:
        lines += ["", f"[Full report]({link})"]
    return "\n".join(lines) + "\n"


def render_json(summary: RunSummary, jobs: list[JobResult]) -> str:
    return json.dumps({"summary": json.loads(summary.model_dump_json()),
                       "jobs": [json.loads(j.model_dump_json()) for j in jobs]}, indent=1)


def write_reports(run_id: int, summary: RunSummary, jobs: list[JobResult], out_dir: Path | None = None) -> Path:
    """Write all formats. Default location: <data_dir>/reports/<run_id>/; evidence copied alongside."""
    cfg = get_config()
    out = out_dir or (cfg.reports_path / str(run_id))
    out.mkdir(parents=True, exist_ok=True)
    ev_out = out / "evidence"
    for j in jobs:
        if not j.evidence_dir:
            continue
        src = cfg.evidence_path / j.evidence_dir
        if src.is_dir():
            dst = ev_out / j.evidence_dir
            dst.mkdir(parents=True, exist_ok=True)
            for f in src.iterdir():
                if f.suffix in (".png", ".json", ".yaml") and f.is_file():
                    shutil.copy2(f, dst / f.name)
    # Recordings are unredacted and large: they are never copied into a report folder (which may be published,
    # e.g. as a CI artifact). The file report links them where they are, in the data dir of the machine that ran.
    html = render_html(summary, jobs, lambda d, f: f"evidence/{d}/{f}",
                       recording_url=lambda d, f: (cfg.evidence_path / d / f).resolve().as_uri(),
                       recording_note="Not copied into this report folder: the links open the files in the "
                                      "AX Launchpad data directory of the machine that ran the job.")
    (out / "index.html").write_text(html, encoding="utf-8")
    (out / "report.json").write_text(render_json(summary, jobs), encoding="utf-8")
    (out / "junit.xml").write_text(render_junit(summary, jobs), encoding="utf-8")
    (out / "summary.md").write_text(render_markdown(summary), encoding="utf-8")
    return out


# ---------------------------------------------------------------- signed evidence URLs (API-served reports)

def _secret() -> bytes:
    p = get_config().data_path / "secret.key"
    if not p.exists():
        import secrets

        p.write_bytes(secrets.token_bytes(32))
        p.chmod(0o600)
    return p.read_bytes()


def sign_evidence(path: str, ttl: int = 3600) -> str:
    exp = int(time.time()) + ttl
    sig = hmac.new(_secret(), f"{path}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return f"exp={exp}&sig={sig}"


def check_evidence_sig(path: str, exp: str, sig: str) -> bool:
    try:
        if int(exp) < time.time():
            return False
    except ValueError:
        return False
    good = hmac.new(_secret(), f"{path}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(good, sig)
