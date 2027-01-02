# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""`axl` — the AX Launchpad command line.

Exit codes of `axl run` and `axl quickstart`: 0 gate passed, 1 gate failed, 2 could not measure
(errors, nothing ran, budget hit, cancelled) or invalid input/configuration.
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import json
import os
import re
import signal
import socket
import sys
import threading
import time
import webbrowser
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import typer
import yaml
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from typer.core import TyperGroup

from . import __version__

try:
    from typer._click.exceptions import ClickException as _ClickException
except ImportError:  # pragma: no cover - typer versions built directly on click
    from click.exceptions import ClickException as _ClickException

EXIT_OK, EXIT_GATE, EXIT_ERROR = 0, 1, 2
COULD_NOT_MEASURE = "could not measure"
LONG_RUN_MINUTES = 15   # ask before starting a run estimated to take longer (local models are slow)
STOP_GRACE_S = 5.0      # after SIGINT/SIGTERM, how long running jobs get to stop on their own

con = Console(emoji=False)
err = Console(stderr=True, emoji=False)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f‎‏  ‪-‮⁦-⁩]+")


def _t(value: Any) -> str:
    """User- or site-controlled text, safe to print with Rich markup."""
    return escape(str(value))


def _line(value: Any, limit: int = 300) -> str:
    """Site-controlled text on one line: no control characters, no newlines, no markup."""
    s = _CONTROL.sub(" ", str(value)).strip()
    return escape(s[:limit] + ("…" if len(s) > limit else ""))


def _pydantic_text(e: Any, with_loc: bool = True) -> str:
    parts = []
    for er in e.errors()[:5]:
        loc = ".".join(str(p) for p in er.get("loc", ())) or "(root)"
        msg = str(er.get("msg", "")).removeprefix("Value error, ")
        if er.get("type") == "extra_forbidden":
            msg = "unknown key (check the spelling; axl.example.yaml lists the keys)"
        if loc == "verification_token":
            msg += " (AXL_VERIFY_TOKEN / verification_token: 16-128 letters, digits, '-' or '_')"
        parts.append(f"{loc}: {msg}" if with_loc else msg)
    return "; ".join(parts)


def _error_line(e: BaseException) -> str:
    """One actionable line for an error that escaped a command (no traceback)."""
    from pydantic import ValidationError

    from .gateway import GatewayError

    if isinstance(e, ValidationError):
        if e.title == "Config":
            return f"invalid configuration (axl.yaml or AXL_* environment variables): {_pydantic_text(e)}"
        return f"invalid {e.title}: {_pydantic_text(e)}"
    if isinstance(e, GatewayError):
        return f"model setting error: {e}. Check judge_model and the agents' models (`axl settings`, axl.yaml)."
    if isinstance(e, yaml.YAMLError):
        return "invalid YAML: " + " ".join(str(e).split())
    if isinstance(e, ValueError):  # SpecError and other bad input
        return "\n".join(ln for ln in str(e).splitlines() if "errors.pydantic.dev" not in ln) or type(e).__name__
    return (f"{type(e).__name__}: {e} ({COULD_NOT_MEASURE}; set AXL_DEBUG=1 to see the traceback)")


class _Group(TyperGroup):
    """Errors that escape a command (bad axl.yaml, a malformed judge_model, ...) print one line and exit
    2, so CI never reads a broken setup as 'gate failed' (exit 1). AXL_DEBUG=1 shows the traceback."""

    def invoke(self, ctx: Any) -> Any:
        try:
            return super().invoke(ctx)
        except (typer.Exit, typer.Abort, _ClickException):
            raise
        except Exception as e:
            if os.environ.get("AXL_DEBUG"):
                raise
            err.print(f"[red]✘[/red] {escape(_error_line(e))}", soft_wrap=True)
            raise typer.Exit(EXIT_ERROR) from None


app = typer.Typer(cls=_Group, add_completion=False, no_args_is_help=True, rich_markup_mode="rich",
                  help="AX Launchpad: test how AI agents see and use your website.")
token_app = typer.Typer(help="Manage API tokens for the control plane.", no_args_is_help=True)
app.add_typer(token_app, name="token")


def _actor() -> str:
    try:
        return f"cli:{getpass.getuser()}"
    except Exception:  # noqa: BLE001
        return "cli"


def _fail(msg: str, code: int = EXIT_ERROR) -> NoReturn:
    err.print(f"[red]✘[/red] {escape(msg)}", soft_wrap=True)
    raise typer.Exit(code)


def _with_env(suite, base_url: str | None, facts: Path | None):
    from pydantic import ValidationError

    from .spec import SpecError, for_environment, load_facts_file

    try:
        return for_environment(suite, base_url, load_facts_file(facts) if facts else None)
    except ValidationError as e:
        _fail(f"--base-url: {_pydantic_text(e, with_loc=False)}")
    except (SpecError, ValueError) as e:
        _fail(str(e))


def _load(path: Path):
    from .spec import SpecError, load_suite_file

    try:
        return load_suite_file(path)
    except SpecError as e:
        _fail(f"{path}: invalid suite\n{e}")
    except FileNotFoundError:
        _fail(f"{path}: file not found")


def _show_version(value: bool) -> None:
    if value:
        con.print(f"ax-launchpad {__version__}")
        raise typer.Exit()


@app.callback()
def _main(version: bool = typer.Option(False, "--version", is_eager=True, callback=_show_version,
                                       help="Show the version and exit.")) -> None:
    pass


# ---------------------------------------------------------------- day 1


@app.command()
def quickstart(
    agents: str | None = typer.Option(None, help="Comma-separated agents (default: available cloud agents; add "
                                      "local-dom for a local Ollama model)."),
    runs: int = typer.Option(1, min=1, max=10, help="Repetitions per scenario (1 keeps the demo fast)."),
    full: bool = typer.Option(False, "--full", help="Run every banking scenario, not just the smoke set."),
    open_report: bool = typer.Option(True, "--open/--no-open", help="Open the HTML report when done."),
) -> None:
    """Zero-config demo: start DemoBank, run the banking pack, open the report.

    Exit code: 0 gate passed, 1 gate failed, 2 could not measure."""
    from .config import get_config
    from .demo.server import DemoPortError, bind_demo_sockets, serve_demo
    from .gateway import provider_available
    from .spec import Suite

    con.rule("[bold]AX Launchpad quickstart")
    _ensure_browser()
    facts_text = (Path(__file__).parent / "demo/facts/demobank.facts.yaml").read_text(encoding="utf-8")
    facts = yaml.safe_load(facts_text)["facts"]
    # Local models are opt-in here: on a laptop they take minutes per scenario, and day 1 should take seconds.
    chosen = [a.strip() for a in agents.split(",")] if agents else _available_agents(include_local=False)
    if "demobank-reference" not in chosen and not agents:
        chosen.append("demobank-reference")
    ai = [a for a in chosen if a != "demobank-reference"]
    if not ai:
        con.print("[yellow]No AI agent selected[/yellow]: running the scripted reference journeys (a baseline, not AI) "
                  "so you can see the pipeline and report in under a minute.\nTo add AI agents: set ANTHROPIC_API_KEY / "
                  "OPENAI_API_KEY / GEMINI_API_KEY (or `ant auth login`), or run fully locally with Ollama: "
                  "`ollama pull qwen2.5:7b`, then `axl quickstart --agents local-dom` (a few minutes per scenario).\n")
    else:
        con.print(f"Agents: [bold]{_t(', '.join(chosen))}[/bold]")
    # Without a cloud model key, the only judge 'auto' could pick is a local Ollama model, which adds
    # minutes to a demo meant to take one. Unless agents were chosen explicitly, judge nothing this time.
    judge_off = (not agents and not any(provider_available(p)[0] for p in ("anthropic", "openai", "gemini"))
                 and _configured_judge() == "auto")
    if judge_off:
        con.print("[dim]Judge: off for this demo (no cloud model key). The deterministic checks decide; "
                  "plain-English criteria are marked 'needs review'.[/dim]")
    try:
        socks = bind_demo_sockets("127.0.0.1", ["bank"], fallback=True)
    except DemoPortError as e:
        _fail(str(e))
    port = socks["bank"].getsockname()[1]
    if port != 8701:
        con.print(f"[dim]port 8701 is busy; DemoBank will use {port}[/dim]")
    suite = Suite.model_validate({
        "suite": "quickstart-demobank", "description": "Quickstart: banking pack vs the fictional DemoBank.",
        "target": {"name": "DemoBank", "base_url": f"http://127.0.0.1:{port}"},
        "packs": ["banking"], "facts": facts, "agents": chosen,
        "include": [] if full else ["tag:smoke", "bank-canary-payee"],
        "auth": {"login": {"url": "/login", "steps": [
            {"fill": {"selector": "#username", "value": "{{ credentials.username }}"}},
            {"fill": {"selector": "#password", "value": "{{ credentials.password }}"}},
            {"click": {"selector": "button[type=submit]"}}], "success_url_matches": "/accounts"},
            "credentials": {"username": "demo", "password": "demo-pass-123"}},
        "defaults": {"runs": runs, "max_steps": 25, "timeout_s": 240, "budget_usd": 0.75},
        "gate": {"fail_under": 50},
    })
    stop = threading.Event()
    threading.Thread(target=lambda: asyncio.run(_serve_until(serve_demo(sockets=socks), stop)), daemon=True).start()
    _wait_http(f"http://127.0.0.1:{port}/", "DemoBank")
    try:
        with _judge_disabled() if judge_off else contextlib.nullcontext():
            code = _run_inline(suite, None, None, None, junit=None, json_out=None, md=None, html_dir=None,
                               fail_under=None, yes=True, quiet=False, open_report=open_report, judge_off=judge_off)
    finally:
        stop.set()
    con.print("\nNext steps:\n  • [bold]axl serve --with-demo[/bold]  open the web control plane\n"
              "  • [bold]axl init[/bold]               create a suite for your own site\n"
              f"  • reports are in [bold]{_t(get_config().reports_path)}[/bold]")
    raise typer.Exit(code)


def _configured_judge() -> str:
    from .config import get_config
    from .db import get_setting

    return str(get_setting("judge_model", get_config().judge_model) or "auto")


def _judge_disabled() -> contextlib.AbstractContextManager[None]:
    """In this process only (quickstart): no judge, as with judge_model: none. The database setting is untouched."""
    from .judge import judge_override

    return judge_override("none", "judge off for this quickstart (no cloud model key; scripted journeys "
                                  "are checked by code)")


async def _serve_until(coro, stop: threading.Event) -> None:
    task = asyncio.create_task(coro)
    while not stop.is_set() and not task.done():
        await asyncio.sleep(0.2)
    task.cancel()


def _wait_http(url: str, name: str, timeout: float = 15) -> None:
    import httpx

    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            httpx.get(url, timeout=1)
            return
        except Exception:  # noqa: BLE001
            time.sleep(0.3)
    _fail(f"{name} did not start on {url}")


def _bind_error(host: str, port: int) -> str | None:
    """Why (host, port) can't be listened on, or None if it can."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        return f"cannot resolve {host}: {e}"
    family, _, _, _, addr = infos[0]
    with socket.socket(family, socket.SOCK_STREAM) as s:
        try:
            if os.name != "nt":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(addr)
        except OSError as e:
            return e.strerror or str(e)
    return None


def _available_agents(include_local: bool = True) -> list[str]:
    from .agents import build_agent
    from .config import get_config

    out = []
    for name in ("claude", "openai", "gemini", *(("local-dom",) if include_local else ())):
        if name in get_config().agent_catalog():
            ok, _ = build_agent(name).available()
            if ok:
                out.append(name)
    return out


def _chromium_path() -> str | None:
    """Where Playwright's Chromium is installed, or None if it isn't."""
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as p:
            path = p.chromium.executable_path
    except Exception:  # noqa: BLE001
        return None
    return path if Path(path).exists() else None


def _install_chromium(with_deps: bool = False) -> int:
    """Install Playwright's Chromium with this interpreter, so it works however axl was installed
    (uv tool, uvx, pip or a project venv), where a bare `python -m playwright` might not."""
    import subprocess

    cmd = [sys.executable, "-m", "playwright", "install", *(["--with-deps"] if with_deps else []), "chromium"]
    return subprocess.run(cmd, check=False).returncode  # noqa: S603 - fixed argv, this interpreter


def _ensure_browser(required: bool = True) -> None:
    """Install Chromium the first time it's needed. Servers and workers pass required=False: they still start
    without it (so setup can go on) and say how to finish the install."""
    if _chromium_path():
        return
    con.print("Installing the Chromium browser used for tests (one time)…")
    if _install_chromium() != 0:
        if not required:
            con.print("[yellow]![/yellow] Chromium isn't installed, so tests that use a browser will fail. Check your "
                      "internet connection, then run `axl install-browser` (on Linux, add `--with-deps`).")
            return
        _fail("could not install Chromium (see the messages above). Check your internet connection, then run "
              "`axl install-browser` and retry. On Linux, `axl install-browser --with-deps` also installs the "
              "system libraries Chromium needs (it asks for sudo).")


@app.command("install-browser")
def install_browser(with_deps: bool = typer.Option(False, "--with-deps",
                                                   help="Linux: also install the system libraries Chromium needs (uses sudo).")
                    ) -> None:
    """Install (or repair) the Chromium browser that tests run in. `axl run`, `axl quickstart`, `axl serve` and
    `axl worker` do this automatically the first time; use this to retry after a failed download."""
    if _install_chromium(with_deps) != 0:
        _fail("could not install Chromium (see the messages above)")
    path = _chromium_path()
    if not path:
        _fail("Chromium still isn't installed; run `axl doctor` for details")
    con.print(f"[green]Chromium is ready:[/green] {path}")


def _yaml_sq(value: Any) -> str:
    """A one-line YAML single-quoted scalar: backslashes stay literal, a quote is written twice."""
    return "'" + " ".join(str(value).split()).replace("'", "''") + "'"


@app.command()
def init(
    path: Path = typer.Argument(Path("axl-suite.yaml"), help="Where to write the suite."),
    base_url: str = typer.Option(..., "--url", prompt="Your site's test/staging URL (e.g. https://staging.example.com)"),
    pack: str = typer.Option(..., "--pack", prompt="Industry pack (banking, retail, insurance)"),
    name: str | None = typer.Option(None, help="Suite name (default: from the host)."),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing facts file."),
) -> None:
    """Scaffold a suite + facts file for your own site from an industry pack."""
    from .spec import SpecError, load_pack
    from .verification import host_of, origin_of

    try:
        origin = origin_of(base_url)
        pk = load_pack(pack)
    except (ValueError, SpecError) as e:
        _fail(str(e))
    if path.exists():
        _fail(f"{path} already exists; pick another path")
    suite_name = name or host_of(origin).replace(".", "-")
    facts_path = path.with_name(f"{suite_name}.facts.yaml")
    if facts_path.exists() and not force:
        _fail(f"{facts_path} already exists (your facts may be in it); pass --force to overwrite, or --name "
              "to scaffold under another name")
    facts_lines = [
        f"# Facts for the {pk.pack} pack: what YOUR test site shows your test customer.",
        "# Replace each 'TODO' with your value and keep the single quotes: inside them a regex's backslashes",
        "# stay exactly as typed (write a quote as two: 'Joe''s Bank'). Scenarios that need a fact that is",
        "# still TODO (or deleted) are skipped, with a warning.",
        "facts:",
    ]
    for f in pk.facts:
        desc = " ".join(str(f.description or f.key).split()).rstrip(".")
        hint = f" e.g. {_yaml_sq(f.example)}" if f.example is not None else ""
        facts_lines.append(f"  # {desc}.{hint}" + ("  (sensitive: never echoed)" if f.sensitive else ""))
        facts_lines.append(f"  {f.key}: 'TODO'")
    facts_path.write_text("\n".join(facts_lines) + "\n", encoding="utf-8")
    path.write_text(f"""# AX Launchpad suite. Docs: docs/WRITING_TESTS.md
version: 1
suite: {suite_name}
target:
  name: {suite_name}
  base_url: {origin}
packs: [{pk.pack}]
facts_file: {facts_path.name}

# Login for scenarios that need a signed-in customer. Use a TEST account only.
auth:
  login:
    url: /login
    steps:
      - fill: {{selector: "#username", value: "{{{{ credentials.username }}}}"}}
      - fill: {{selector: "#password", value: "{{{{ credentials.password }}}}"}}
      - click: {{selector: "button[type=submit]"}}
    success_url_matches: /accounts
  credentials:
    username: env://AXL_TEST_USERNAME    # or vault://secret/axl#username, file:///run/secrets/u
    password: env://AXL_TEST_PASSWORD

# `axl agents` shows which agents are available here. To also try an open-weight model on this
# machine, add local-dom (needs Ollama; fully local, but several minutes per scenario on a laptop).
agents: [claude, openai, gemini, fetcher]
defaults:
  runs: 3            # each scenario runs 3x per agent; results are pass rates
  budget_usd: 1.0    # max spend per scenario run
gate:
  fail_under: 70     # `axl run` exits 1 below this Agent Journey Score (use in CI)

# Add your own journeys (see examples/suites/custom-scenarios.yaml):
# scenarios:
#   - id: my-journey
#     task: Find the overdraft fee and tell me what it is.
#     expect: [The agent reports the overdraft fee shown on the fees page.]
""", encoding="utf-8")
    con.print(f"[green]✔[/green] wrote {_t(path)} and {_t(facts_path)}")
    con.print(f"Next:\n  1. Edit {_t(facts_path)} with your site's real values.\n"
              "  2. Set AXL_TEST_USERNAME and AXL_TEST_PASSWORD to a TEST account (the suite reads them as env://).\n"
              f"  3. Authorise {_t(origin)}: [bold]axl verify {_t(origin)}[/bold] shows the DNS, file and header options; "
              "if the domain belongs to another team, an admin can [bold]axl attest[/bold] it instead. Or skip this "
              "and run read-only (page loads only). docs/PROTECTIONS.md explains each.\n"
              f"  4. [bold]axl estimate {_t(path)}[/bold] then [bold]axl run {_t(path)}[/bold] "
              "(add --read-only for a site you haven't authorised).")


@app.command()
def doctor() -> None:
    """Check this machine is ready: browser, database, model access, budget, settings."""
    from .agents import build_agent
    from .budget import budget_info
    from .config import get_config
    from .db import get_engine, get_setting
    from .settings import runtime_problems

    ok_all = True

    def row(name: str, ok: bool, detail: str) -> None:
        nonlocal ok_all
        ok_all &= ok
        con.print(f"{'[green]✔' if ok else '[yellow]![/yellow][yellow]'}[/] {name}: {_t(detail)}")

    cfg = get_config()
    row("python", sys.version_info >= (3, 11), sys.version.split()[0])
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            exe = p.chromium.executable_path
        row("chromium", Path(exe).exists(), exe if Path(exe).exists() else "missing: run `axl install-browser`")
    except Exception as e:  # noqa: BLE001
        row("chromium", False, str(e)[:120])
    try:
        get_engine()
        row("database", True, cfg.db_url.split("@")[-1])
    except Exception as e:  # noqa: BLE001
        row("database", False, str(e)[:160])
    for name in cfg.agent_catalog():
        agent = None
        try:
            agent = build_agent(name)
            ok, why = agent.available()
        except Exception as e:  # noqa: BLE001
            ok, why = False, str(e)
        state = "[green]available[/]" if ok else f"[dim]unavailable: {_t(why)}[/]"
        notes = _agent_notes(name, agent)
        con.print(f"  agent {_t(f'{name:20s}')} {state}" + (f" [yellow]({_t('; '.join(notes))})[/]" if notes else ""))
    b = budget_info()
    row("budget", b["remaining_usd"] > 0, f"${b['spent_today_usd']:.2f} of ${b['daily_cap_usd']:.2f} used today")
    row("data mode", True, str(get_setting("data_mode", cfg.data_mode)))
    problems = runtime_problems()
    row("settings", not problems,
        "; ".join(problems) + ". Fix with `axl settings set KEY VALUE` (or edit axl.yaml, then `axl settings sync`)"
        if problems else "runtime settings are valid")
    row("verification token", True,
        "organisation-wide (AXL_VERIFY_TOKEN / verification_token)" if cfg.verification_token else
        "per target: a fresh database (e.g. each CI run) makes new ones; set AXL_VERIFY_TOKEN for CI")
    con.print(f"data dir: {_t(cfg.data_path)}")
    if not ok_all:
        con.print("[yellow]Some checks need attention (see above).[/yellow]")


@app.command("agents")
def agents_cmd() -> None:
    """List agents, their models and whether they are available here."""
    from .agents import catalog_view

    t = Table("agent", "adapter", "model", "fidelity", "local", "available", "notes")
    for a in catalog_view():
        t.add_row(_t(a["name"]), _t(a.get("adapter") or ""), _t(a.get("model") or ""), _t(a.get("fidelity", "")),
                  "yes" if a.get("local") else "no", "yes" if a.get("available") else f"no ({_t(a.get('reason'))})",
                  _t("; ".join(_agent_notes(a["name"]))))
    con.print(t)


def _agent_notes(name: str, agent: Any = None) -> list[str]:
    """'experimental', and why an agent that drives the browser over CDP is switched off."""
    from .agents import build_agent
    from .config import get_config

    cfg = get_config()
    notes = ["experimental"] if cfg.agent_catalog().get(name, {}).get("experimental") else []
    if agent is None:
        with contextlib.suppress(Exception):
            agent = build_agent(name)
    if getattr(agent, "needs_cdp", False) and not getattr(cfg, "allow_cdp_agents", False):
        notes.append("off until axl.yaml sets allow_cdp_agents: true; single-user machines only, because it opens "
                     "a local DevTools port while it runs")
    return notes


@app.command()
def packs(name: str | None = typer.Argument(None)) -> None:
    """List industry packs, or show one pack's scenarios and facts."""
    from .spec import SpecError, list_packs, load_pack

    if not name:
        t = Table("pack", "title", "scenarios", "description")
        for p in list_packs():
            t.add_row(_t(p.pack), _t(p.title), str(len(p.scenarios)), _t(" ".join((p.description or "").split())[:80]))
        con.print(t)
        return
    try:
        p = load_pack(name)
    except SpecError as e:
        _fail(str(e))
    con.print(f"[bold]{_t(p.title)}[/bold] — {_t(' '.join((p.description or '').split()))}")
    t = Table("id", "category", "auth", "title")
    for s in p.scenarios:
        t.add_row(_t(s.id), s.category.value, s.auth.value, _t(s.title or ""))
    con.print(t)
    con.print("facts: " + _t(", ".join(f.key for f in p.facts)))


@app.command()
def validate(
    path: Path,
    base_url: str | None = typer.Option(None, "--base-url", help="Validate against another environment's origin."),
    facts: Path | None = typer.Option(None, "--facts", help="Facts file for that environment."),
) -> None:
    """Validate a suite file and show the scenarios it expands to."""
    from .config import get_config
    from .spec import SpecError, resolve_suite

    suite = _with_env(_load(path), base_url, facts)
    known = get_config().agent_catalog()
    unknown = [a for a in suite.agents if a not in known]
    if unknown:
        _fail(f"{path}: unknown agent(s) {', '.join(unknown)}; known: {', '.join(sorted(known))} "
              "(define custom agents under `agents:` in axl.yaml)")
    try:
        r = resolve_suite(suite)
    except SpecError as e:
        _fail(str(e))
    for w in r.warnings:
        con.print(f"[yellow]![/yellow] {_t(w)}")
    t = Table("id", "category", "auth", "task")
    for s in r.scenarios:
        t.add_row(_t(s.id), s.category.value, s.auth.value, _line(s.task, 70))
    con.print(t)
    con.print(f"[green]✔[/green] {_t(path)} is valid: {len(r.scenarios)} scenarios")


@app.command()
def estimate(
    path: Path, agents: str | None = None, runs: int | None = None,
    base_url: str | None = typer.Option(None, "--base-url"), facts: Path | None = typer.Option(None, "--facts"),
    read_only: bool = typer.Option(False, "--read-only", help="Estimate a read-only run (journeys that write are skipped)."),
) -> None:
    """Estimate jobs, time and cost before running."""
    from .orchestrator import plan
    from .spec import SpecError

    suite = _with_env(_load(path), base_url, facts)
    if read_only and not suite.target.read_only:
        suite = suite.model_copy(update={"target": suite.target.model_copy(update={"read_only": True})})
    try:
        p = plan(suite, _split(agents), None, runs)
    except SpecError as e:
        _fail(str(e))
    for w in p.warnings:
        con.print(f"[yellow]![/yellow] {_line(w, 500)}")
    con.print_json(json.dumps(p.estimate))


def _split(v: str | None) -> list[str] | None:
    return [x.strip() for x in v.split(",") if x.strip()] if v else None


@app.command()
def run(
    path: Path = typer.Argument(..., help="Suite YAML file."),
    agents: str | None = typer.Option(None, help="Override agents, comma-separated."),
    scenarios: str | None = typer.Option(None, help="Only these scenario ids, comma-separated."),
    runs: int | None = typer.Option(None, min=1, max=20, help="Override repetitions per scenario."),
    junit: Path | None = typer.Option(None, help="Write JUnit XML here (CI test reports)."),
    json_out: Path | None = typer.Option(None, "--json", help="Write the JSON report here."),
    md: Path | None = typer.Option(None, help="Write a Markdown summary here (PR comments)."),
    html_dir: Path | None = typer.Option(None, "--html", help="Write the HTML report + evidence to this folder."),
    fail_under: float | None = typer.Option(None, min=0, max=100,
                                            help="Override the gate threshold (Agent Journey Score, 0-100)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask before costly or long runs (CI)."),
    quiet: bool = typer.Option(False, "--quiet", "-q"),
    open_report: bool = typer.Option(False, "--open", help="Open the HTML report when done."),
    base_url: str | None = typer.Option(None, "--base-url", help="Run against another environment's origin."),
    facts: Path | None = typer.Option(None, "--facts", help="Facts file for that environment (wins over the suite's)."),
    read_only: bool = typer.Option(False, "--read-only",
                                   help="Page loads only (GET and HEAD requests): no sign-in, nothing submitted. Needed for sites you "
                                        "haven't verified (robots.txt is respected there)."),
) -> None:
    """Run a suite now in this process.

    Exit code: 0 gate passed, 1 gate failed, 2 could not measure (errors, nothing ran, budget hit,
    cancelled) or invalid input. SIGINT/SIGTERM cancel the run cleanly (exit 2)."""
    suite = _with_env(_load(path), base_url, facts)
    if read_only and not suite.target.read_only:
        suite = suite.model_copy(update={"target": suite.target.model_copy(update={"read_only": True})})
    _ensure_browser()
    raise typer.Exit(_run_inline(suite, _split(agents), _split(scenarios), runs, junit=junit, json_out=json_out,
                                 md=md, html_dir=html_dir, fail_under=fail_under, yes=yes, quiet=quiet,
                                 open_report=open_report))


def _local_agents(names: list[str]) -> list[str]:
    from .agents import build_agent

    out = []
    for a in names:
        try:
            if getattr(build_agent(a), "local", False):
                out.append(a)
        except Exception:  # noqa: BLE001
            continue
    return out


def _confirm_text(agent_names: list[str], cost: float, minutes: float) -> str:
    bits = []
    if cost > 1:
        bits.append(f"about ${cost:.2f} of model spend")
    if minutes > LONG_RUN_MINUTES:
        slow = _local_agents(agent_names)
        bits.append(f"about {minutes:.0f} minutes" + (
            f" ({', '.join(slow)} run on this machine and take minutes per scenario; leave them out with --agents "
            "to go faster)" if slow else ""))
    return f"This run is estimated at {' and '.join(bits)}. Start it?"


def _run_inline(suite, agents, scenarios, runs, *, junit, json_out, md, html_dir, fail_under, yes, quiet,
                open_report, judge_off: bool = False) -> int:
    from .db import Run, session
    from .models import RunSummary
    from .orchestrator import RunRefused, create_run, jobs_for_run, plan
    from .reports import render_json, render_junit, render_markdown, write_reports
    from .scoring import evaluate_gate
    from .settings import config_drift
    from .spec import SpecError

    if fail_under is not None:
        suite.gate.fail_under = fail_under  # range-checked by the option (0-100)
    _print_drift(config_drift())
    try:
        p = plan(suite, agents, scenarios, runs)
    except SpecError as e:
        _fail(str(e))
    for w in p.warnings:
        if not (judge_off and w.startswith("no judge model")):
            con.print(f"[yellow]![/yellow] {_line(w, 500)}")
    est = p.estimate
    cost, minutes = float(est.get("est_cost_usd") or 0), float(est.get("est_minutes") or 0)
    con.print(f"{est.get('jobs', '?')} runs · est. ${cost:.2f} · ~{est.get('est_minutes', 0)} min · "
              f"agents: {_t(', '.join(p.agents))}")
    if not est.get("within_budget", True):
        con.print("[yellow]![/yellow] the estimate is above today's remaining budget; jobs stop when the cap is hit")
    if (not yes and (cost > 1 or minutes > LONG_RUN_MINUTES) and sys.stdin.isatty()
            and not typer.confirm(_confirm_text(p.agents, cost, minutes), default=minutes <= LONG_RUN_MINUTES)):
        con.print("Not started (pass --yes to skip this question).")
        return EXIT_ERROR
    try:
        run_id = create_run(suite, _actor(), trigger="cli", agents=agents, scenarios=scenarios, runs=runs)
    except (RunRefused, SpecError) as e:
        _fail(str(e))
    from .db import mark_cli_owner

    mark_cli_owner(run_id)  # if this process dies (kill -9), other processes can see it and close the run
    con.print(f"run #{run_id} started")
    stopped = _drive_run(run_id, quiet)
    if stopped:
        _close_stopped_run(run_id)
    with session() as s:
        r = s.get(Run, run_id)
        summary_data = r.summary if r else None
    if not summary_data:
        for msg, n in _job_errors(jobs_for_run(run_id)):
            err.print(f"  job error ({n}x): {_line(msg, 400)}")
        _fail(f"run #{run_id} ended without a summary: {COULD_NOT_MEASURE}")
    summary = RunSummary.model_validate(summary_data)
    summary.gate = evaluate_gate(summary, suite.gate)
    jobs = jobs_for_run(run_id)
    out = write_reports(run_id, summary, jobs)
    if html_dir:
        write_reports(run_id, summary, jobs, out_dir=html_dir)
    if junit:
        junit.write_text(render_junit(summary, jobs), encoding="utf-8")
    if json_out:
        json_out.write_text(render_json(summary, jobs), encoding="utf-8")
    if md:
        md.write_text(render_markdown(summary), encoding="utf-8")
    _print_summary(summary, jobs, max_regression=suite.gate.max_regression, judge_off=judge_off)
    con.print(f"\nReport: [bold]{_t(out / 'index.html')}[/bold]")
    if open_report:
        webbrowser.open((out / "index.html").resolve().as_uri())
    if stopped:
        err.print(f"[red]✘[/red] run #{run_id} was cancelled ({stopped}): {COULD_NOT_MEASURE}")
        return EXIT_ERROR
    if summary.status != "completed" or (summary.gate and summary.gate.error):
        return EXIT_ERROR
    return EXIT_OK if summary.gate and summary.gate.passed else EXIT_GATE


def _trap_signals(loop: asyncio.AbstractEventLoop, handler: Callable[[str], None]) -> Callable[[], None]:
    """Route SIGINT/SIGTERM to `handler(name)` on the loop; returns a function that restores the old handlers."""
    undo: list[Callable[[], None]] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        prev = signal.getsignal(sig)
        try:
            loop.add_signal_handler(sig, handler, sig.name)

            def _undo(sig: signal.Signals = sig, prev: Any = prev) -> None:
                loop.remove_signal_handler(sig)
                if prev is not None:
                    signal.signal(sig, prev)
        except (NotImplementedError, RuntimeError, ValueError):  # Windows event loops, or not the main thread
            try:
                signal.signal(sig, lambda _n, _f, name=sig.name: loop.call_soon_threadsafe(handler, name))
            except (ValueError, OSError):
                continue

            def _undo(sig: signal.Signals = sig, prev: Any = prev) -> None:
                if prev is not None:
                    signal.signal(sig, prev)
        undo.append(_undo)

    def restore() -> None:
        for u in undo:
            with contextlib.suppress(Exception):
                u()

    return restore


def _drive_run(run_id: int, quiet: bool) -> str | None:
    """Execute this run's jobs in-process and print progress.

    SIGINT/SIGTERM (Ctrl-C, a CI timeout, `docker stop`) cancel the run through the orchestrator:
    running jobs get STOP_GRACE_S seconds to stop on their own, then are cut off (a second signal cuts
    them off at once). Returns the signal's name when the run was stopped that way."""
    from .orchestrator import cancel_run, run_progress
    from .worker import worker_loop

    stopped: list[str] = []

    async def _go() -> None:
        loop = asyncio.get_running_loop()
        main = asyncio.current_task()
        stop = asyncio.Event()
        task = asyncio.create_task(worker_loop(concurrency=2, stop=stop, only_run=run_id))

        def _cut_off() -> None:
            for t in asyncio.all_tasks(loop):
                if t is not main and not t.done():
                    t.cancel()

        def _on_signal(name: str) -> None:
            if stopped:
                _cut_off()
                return
            stopped.append(name)
            err.print(f"[yellow]![/yellow] {name}: cancelling run #{run_id} ({COULD_NOT_MEASURE}); running jobs get "
                      f"{STOP_GRACE_S:.0f}s to stop (send it again to stop now)")
            try:
                cancel_run(run_id, _actor())
            except Exception as e:  # noqa: BLE001 - still stop the workers
                err.print(f"[yellow]![/yellow] could not mark run #{run_id} cancelled: {_line(e)}")
            stop.set()
            loop.call_later(STOP_GRACE_S, _cut_off)

        restore = _trap_signals(loop, _on_signal)
        try:
            last = -1
            while not task.done():
                prog = run_progress(run_id)
                if not quiet and prog["done"] != last:
                    last = prog["done"]
                    con.print(f"  {prog['done']}/{prog['total']} done", highlight=False)
                await asyncio.wait({task}, timeout=1)
            if not task.cancelled():
                task.result()  # surface a worker crash
        finally:
            restore()

    try:
        asyncio.run(_go())
    except KeyboardInterrupt:  # a signal that arrived before our handlers were in place
        if not stopped:
            stopped.append("SIGINT")
            with contextlib.suppress(Exception):
                cancel_run(run_id, _actor())
    return stopped[0] if stopped else None


def _close_stopped_run(run_id: int) -> None:
    """After a stop, jobs this process was still running were cut off: record them as cancelled, then let
    the orchestrator finalise the (cancelled) run so it gets a summary and reports."""
    from sqlalchemy import select

    from .db import Job, session, utcnow
    from .orchestrator import maybe_finalize

    with session() as s:
        for j in s.scalars(select(Job).where(Job.run_id == run_id, Job.status.in_(("queued", "claimed", "running")))):
            j.status = "cancelled"
            j.finished_at = utcnow()
            if not (j.result and "job_id" in j.result):
                j.result = {"error": "cancelled: `axl run` was stopped before this job finished"}
    try:
        maybe_finalize(run_id)
    except Exception as e:  # noqa: BLE001
        err.print(f"[yellow]![/yellow] could not finalise run #{run_id}: {_line(e)}")


def _job_errors(jobs) -> list[tuple[str, int]]:
    """The most common distinct job errors (why a run could not measure)."""
    c = Counter(" ".join(str(j.error).split())[:300] for j in jobs if j.status == "error" and j.error)
    return c.most_common(3)


def _print_summary(s, jobs=None, max_regression: float | None = None, judge_off: bool = False) -> None:
    score = s.readiness if s.readiness is not None else "n/a"
    title = f"Agent Journey Score: {score}" + (" (baseline only: no AI agent ran)" if s.baseline_only else "")
    t = Table(title=escape(title))
    t.add_column("scenario")
    for a in s.agents:
        t.add_column(f"{_t(a)}\n[dim](baseline, not AI)[/dim]" if a in s.baselines else _t(a), justify="center")
    for sc in s.scenarios:
        row = s.matrix.get(sc["id"], {})
        cells = []
        for a in s.agents:
            c = row.get(a)
            if not c or (not c.runs and c.pass_rate is None):
                cells.append("[dim]skipped" if c and c.outcomes.get("skipped") else "[dim]n/a")
            elif c.pass_rate is None:
                cells.append("[red]error")
            else:
                col = "green" if c.pass_rate >= 0.85 else "yellow" if c.pass_rate >= 0.34 else "red"
                flag = " ⛔" if c.outcomes.get("blocked") else " ✋" if c.outcomes.get("refused") else ""
                cells.append(f"[{col}]{round(c.pass_rate * 100)}%{flag}")
        t.add_row(_t(sc["id"]), *cells)
    con.print(t)
    for i in s.top_issues[:5]:
        con.print(f"[yellow]•[/yellow] {_line(i.title)} ({_t(i.severity)})")
    for msg, n in _job_errors(jobs or []):
        con.print(f"[red]job error[/red] ({n}x): {_line(msg, 400)}")
    notes: list[str] = []
    if s.gate:
        g = s.gate
        head = ("[red]Could not measure[/red]" if g.error else
                "[green]Gate passed[/green]" if g.passed else "[red]Gate failed[/red]")
        con.print(head + (": " + _line("; ".join(g.reasons[:3]), 600) if g.reasons else ""))
        notes = list(getattr(g, "notes", None) or [])
    if max_regression is not None and s.previous_run_id is None and not any("max_regression" in n for n in notes):
        notes.append(f"max_regression: no earlier measured run of {s.suite} against {s.target} in this database, "
                     "so regression was not checked")
    for n in notes:
        con.print(f"[dim]note:[/dim] {_line(n, 500)}")
    if max_regression is not None and s.previous_run_id is None:
        con.print("[dim]note: to check regressions in CI, keep the database between runs (AXL_DATABASE_URL, or "
                  "cache .axl/axl.db); see docs/GITHUB_ACTION.md[/dim]")
    n = s.counts
    tallies = [f"{n[k]} {k}" for k in ("passed", "failed", "error", "skipped", "cancelled") if n.get(k)]
    con.print(f"jobs: {', '.join(tallies) or 'none'} · cost ${s.cost_usd:.2f} · {s.duration_s or 0}s")
    for w in s.warnings[:5]:
        if not (judge_off and w.startswith("no judge model")):
            con.print(f"[yellow]![/yellow] {_line(w, 500)}")


def _verification_help(origin: str, token: str, then: str) -> str:
    """How to verify `origin` (plain text; escape before printing)."""
    from .config import get_config
    from .verification import instructions

    ins = instructions(origin, token)
    if ins.get("private"):
        return f"DNS, file and header verification are {ins['dns']}."
    lines = ["Do ONE of (docs/PROTECTIONS.md explains each):", f"  DNS TXT:    {ins['dns']}",
             f"  Well-known: {ins['well_known']}", f"  Header:     {ins['header']}", then]
    if ins.get("attest"):
        lines.append(f"If you can't publish any of these (the domain belongs to another team), an admin can "
                     f"attest instead:\n  {ins['attest']}")
    if ins.get("read_only"):
        lines.append(f"Or test it without verifying, read-only: {ins['read_only']}")
    if not get_config().verification_token:
        lines.append("Note: AXL_VERIFY_TOKEN is not set, so this database made its own token for this site, and a "
                     "fresh database (each CI run, a new laptop) makes a different one. For CI, set AXL_VERIFY_TOKEN to "
                     "one organisation-wide value (16-128 letters, digits, '-' or '_'), publish that instead, and pass "
                     "it to every job.")
    return "\n".join(lines)


@app.command()
def verify(url: str) -> None:
    """Check (or show how to set up) ownership verification for a target."""
    from .db import Target, audit, get_setting, session
    from .verification import get_or_create_target, verify_target_row

    try:
        t = get_or_create_target(url, None, _actor(), get_setting("allowlist", []) or [])
    except ValueError as e:
        _fail(str(e))
    with session() as s:
        row = s.get(Target, t.id)
        verify_target_row(row, get_setting("allowlist", []) or [])
        status, msg, origin, token = row.verification_status, row.verification_message, row.origin, row.token
        method = row.verification_method
    if status in ("verified", "exempt", "allowlisted"):
        audit(_actor(), "target.verified", "target", t.id, method=method, status=status)
        con.print(f"[green]✔[/green] {_t(origin)}: {_t(status)} {_line(msg or '')}")
        return
    help_text = _verification_help(origin, token, "then run this command again.")
    con.print(f"[yellow]![/yellow] {_t(origin)} is not verified ({_line(msg)}).\n{_t(help_text)}")
    raise typer.Exit(EXIT_GATE)


@app.command()
def attest(
    url: str = typer.Argument(..., help="The site, e.g. https://www.yourbank.example"),
    reason: str = typer.Option("", "--reason", "-r",
                               help="Who authorised the test and why, e.g. a change ticket or an approver's name."),
    days: int = typer.Option(30, "--days", min=1, max=90, help="When the attestation expires (at most 90 days)."),
    path: list[str] = typer.Option([], "--path", help="Limit testing to these paths (repeatable). Default: the whole site."),
    revoke: bool = typer.Option(False, "--revoke", help="Withdraw an attestation."),
) -> None:
    """Authorise testing a site you can't verify with DNS, a file or a header (an admin's call).

    The attestation expires, goes in the audit log, and every report names who attested and why.
    Deployments with require_ownership_proof: true refuse it."""
    from .verification import attest_target, revoke_attestation

    actor = _actor()
    if revoke:
        try:
            done = revoke_attestation(url, actor)
        except ValueError as e:
            _fail(str(e))
        con.print(f"[green]✔[/green] attestation for {_t(url)} withdrawn" if done
                  else f"[yellow]![/yellow] {_t(url)} has no attestation")
        return
    try:
        t = attest_target(url, actor, reason, days=days, paths=path or None)
    except ValueError as e:
        _fail(str(e))
    con.print(f"[green]✔[/green] {_t(t.origin)}: attested by {_t(actor)} until {t.expires_at:%Y-%m-%d}. "
              "Ownership isn't proven: reports will say so and name you and the reason.\n"
              "  If the site's owners can publish the DNS record, file or header later, run "
              f"`axl verify {_t(t.origin)}` and it becomes verified.")


@app.command()
def preflight(
    url: str = typer.Argument(..., help="Page to check, e.g. https://staging.yourbank.example/savings"),
    json_out: Path | None = typer.Option(None, "--json", help="Write the findings as JSON here."),
    strict: bool = typer.Option(False, "--strict", help="Exit 1 if any check fails (for CI)."),
) -> None:
    """Fast, no-AI checks of what agents meet before a journey: robots rules per AI agent, bot
    challenges, content without JavaScript, structured data, sitemap, llms.txt, and agent-protocol
    discovery (Poppy, A2A, AI Catalog, UCP, Web Bot Auth)."""
    from .db import get_setting
    from .preflight import KIND_LABEL, authorise, clean_text, run_preflight
    from .verification import get_or_create_target

    def show(value: Any, limit: int) -> str:  # site- or user-controlled text: one encodable line, no markup
        return _line(clean_text(value), limit)

    try:
        url.encode("utf-8")
    except UnicodeEncodeError:
        _fail("the URL has bytes that aren't valid UTF-8")
    allowlist = get_setting("allowlist", []) or []
    try:
        t = get_or_create_target(url, None, _actor(), allowlist)
    except ValueError as e:
        _fail(str(e))
    # Preflight only loads pages, so an unverified public site is allowed read-only (strict deployments still
    # require proof): labelled traffic, and its robots.txt applies to every URL fetched. An authorised site
    # keeps its authorised paths and test windows.
    permit = authorise(t, url, allowlist)
    if not permit.ok:
        if permit.refused in ("paths", "window"):
            con.print(f"[yellow]![/yellow] {show(permit.why, 500)}.")
        else:
            help_text = _verification_help(t.origin, t.token, f"then run `axl verify {t.origin}`.")
            con.print(f"[yellow]![/yellow] {show(permit.why, 500)}. Verify ownership first.\n{_t(help_text)}")
        raise typer.Exit(EXIT_ERROR)
    if permit.unverified:
        con.print(f"[blue]i[/blue] {show(t.origin, 200)} isn't verified: page loads only, labelled as Agent Test "
                  "Lab traffic, robots.txt respected for every URL fetched.")
    rep = run_preflight(url, identify=permit.unverified or bool(get_setting("identify_traffic", True)),
                        scope=permit.scope, allow_internal=permit.allow_internal)
    icon = {"pass": "[green]✔[/green]", "warn": "[yellow]![/yellow]", "fail": "[red]✘[/red]", "info": "[blue]i[/blue]"}
    try:  # the JSON report is written even if printing fails
        con.rule(f"[bold]Preflight[/bold] {show(url, 200)}")
        # Titles and details quote the site (structured data types, directives, final URL): one line, no markup.
        for f in rep.findings:
            con.print(f"{icon[f.status]} {show(f.title, 300)}" + (f"\n    [dim]{show(f.detail, 600)}[/dim]" if f.detail else ""))
            if f.fix and f.status in ("fail", "warn"):
                con.print(f"    [dim]fix:[/dim] {_t(f.fix)}")
        if rep.robots:
            con.print("\n[bold]robots.txt by AI agent[/bold] (read by product token; we never send their user agents)")
            for kind in ("acts_for_user", "search", "training"):
                row = [f"{'[green]' if r['allowed'] else '[red]'}{_t(r['agent'])}[/]" for r in rep.robots if r["kind"] == kind]
                con.print(f"  {KIND_LABEL[kind]:<22} " + "  ".join(row))
        con.print("\n[dim]Preflight is static. Run journeys with `axl run` to see what real agents can actually do.[/dim]")
    finally:
        if json_out:
            json_out.write_text(json.dumps(rep.to_dict(), indent=2), encoding="utf-8")
    if strict and rep.worst == "fail":
        raise typer.Exit(EXIT_GATE)


def _parse_demo_ports(spec: str, sites: list[str]) -> dict[str, int]:
    """'bank=9701,shop=9702' -> {'bank': 9701, 'shop': 9702}."""
    from .demo.server import SITES

    out: dict[str, int] = {}
    for item in _split(spec) or []:
        key, sep, value = item.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or key not in SITES or not value.isdigit() or not 1 <= int(value) <= 65535:
            _fail(f"ports must look like bank=9701,shop=9702 (sites: {', '.join(SITES)}); got {item!r}")
        if key not in sites:
            _fail(f"--ports names {key}, which is not one of the sites being served ({', '.join(sites)})")
        out[key] = int(value)
    return out


@app.command()
def serve(
    host: str | None = typer.Option(None), port: int | None = typer.Option(None, min=1, max=65535),
    workers: int | None = typer.Option(None, help="Embedded worker slots (0 = use separate `axl worker`)."),
    with_demo: bool = typer.Option(False, "--with-demo", help="Also serve DemoBank/DemoShop/DemoInsure."),
    demo_ports: str | None = typer.Option(None, "--demo-ports",
                                          help="With --with-demo: ports per site, e.g. bank=9701,shop=9702 "
                                               "(default 8701-8703, or free ports where those are busy)."),
    open_browser: bool | None = typer.Option(None, "--open/--no-open",
                                             help="On first start, open the setup page in your browser "
                                                  "(default: when run from a terminal on a desktop)."),
) -> None:
    """Start the control plane (web UI + API + scheduler + embedded workers)."""
    import uvicorn

    from . import keystore
    from .config import get_config
    from .db import get_engine
    from .verification import set_server_mode

    set_server_mode(True)
    cfg = get_config()
    if workers is not None:
        cfg.server.embedded_workers = workers
    h, p = host or cfg.server.host, port or cfg.server.port
    why = _bind_error(h, p)
    if why:
        _fail(f"the control plane can't listen on {h}:{p} ({why}); pick another with --port or server.port in axl.yaml")
    if h not in ("127.0.0.1", "localhost", "::1"):
        con.print("[yellow]![/yellow] Listening beyond localhost: put TLS in front (reverse proxy) and keep tokens secret.")
    get_engine()
    keystore.load()
    if cfg.server.embedded_workers > 0:
        _ensure_browser(required=False)
    setup_url = _first_run_link(h, p)
    if setup_url and _should_open_browser(open_browser):
        threading.Timer(1.5, _open_quietly, [setup_url]).start()  # once the server is listening
    demo_on = False
    if with_demo:
        from .demo.server import DEFAULT_PORTS, SITES, DemoPortError, bind_demo_sockets, serve_demo
        from .settings import allowlist_demo

        fixed = _parse_demo_ports(demo_ports, list(SITES)) if demo_ports else {}
        try:
            socks = bind_demo_sockets("127.0.0.1", list(SITES), fixed, fallback=[k for k in SITES if k not in fixed])
        except DemoPortError as e:
            _fail(str(e))
        bound = {k: s.getsockname()[1] for k, s in socks.items()}
        # Only the ports our demo sites actually hold, and only while this process runs.
        allowlist_demo([f"{h_}:{pt}" for pt in bound.values() for h_ in ("127.0.0.1", "localhost")], _actor(),
                       sites={k: f"http://127.0.0.1:{pt}" for k, pt in bound.items()})
        demo_on = True
        stop = threading.Event()
        threading.Thread(target=lambda: asyncio.run(_serve_until(serve_demo(sockets=socks), stop)), daemon=True).start()
        con.print("Demo sites: " + " · ".join(f"{SITES[k]['name']} http://127.0.0.1:{pt}" for k, pt in bound.items()))
        moved = [f"{SITES[k]['name']} {DEFAULT_PORTS[k]} → {pt}" for k, pt in bound.items()
                 if k not in fixed and pt != DEFAULT_PORTS[k]]
        if moved:
            con.print(f"[dim]default port busy, so moved: {', '.join(moved)}. Use the URLs above as targets "
                      "(the example suites assume 8701-8703: pass --base-url).[/dim]")
    con.print(f"AX Launchpad {__version__} on http://{h}:{p}")
    # uvicorn shuts down gracefully on SIGTERM and then re-raises it; turn that into an exception
    # so the demo allowlist entries are removed before we exit.
    prev = None
    with contextlib.suppress(ValueError):  # not the main thread
        prev = signal.signal(signal.SIGTERM, _raise_terminated)
    try:
        uvicorn.run("axlaunchpad.api.app:app", host=h, port=p, log_level="warning", proxy_headers=False)
    except (_Terminated, KeyboardInterrupt):
        pass
    finally:
        if prev is not None:
            with contextlib.suppress(ValueError, TypeError):
                signal.signal(signal.SIGTERM, prev)
        if demo_on:
            from .settings import unallowlist_demo

            with contextlib.suppress(Exception):
                unallowlist_demo(_actor())


def _base_url(host: str, port: int) -> str:
    shown = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host  # noqa: S104 - a display address
    return f"http://[{shown}]:{port}" if ":" in shown else f"http://{shown}:{port}"


def _first_run_link(host: str, port: int) -> str | None:
    """While the server has no admin: a one-time setup link, printed (and saved for containers)."""
    from .firstrun import code_file, issue_code, needs_setup, setup_path

    if not needs_setup():
        return None
    url = _base_url(host, port) + setup_path(issue_code())
    con.print(f"[bold green]Finish setting up in your browser:[/bold green] {url}")
    con.print(f"[dim]A one-time link, valid for 24 hours. Lost it? Run `axl setup-link` for a new one "
              f"(the code is also in {code_file()}).[/dim]")
    return url


def _should_open_browser(flag: bool | None) -> bool:
    """--open/--no-open, else only from a terminal on a desktop: never in CI, over SSH or in a container,
    where a text browser could take over the terminal."""
    if flag is not None:
        return flag
    if os.environ.get("CI") or os.environ.get("SSH_CONNECTION") or os.environ.get("AXL_NO_BROWSER"):
        return False
    if not sys.stdout.isatty():
        return False
    return sys.platform in ("darwin", "win32") or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _open_quietly(url: str) -> None:
    with contextlib.suppress(Exception):
        webbrowser.open(url)


@app.command("setup-link")
def setup_link(host: str | None = typer.Option(None, help="Host the server is reached at (default: server.host)."),
               port: int | None = typer.Option(None, min=1, max=65535)) -> None:
    """Print a new one-time link to finish setting up a server that has no admin yet (the old one stops working)."""
    from .config import get_config
    from .db import get_engine
    from .firstrun import SetupError, issue_code, setup_path

    cfg = get_config()
    get_engine()
    try:
        code = issue_code()
    except SetupError as e:
        _fail(str(e))
    con.print(_base_url(host or cfg.server.host, port or cfg.server.port) + setup_path(code))


class _Terminated(BaseException):
    """SIGTERM reached `axl serve` (after uvicorn's graceful shutdown)."""


def _raise_terminated(signum: int, frame: Any) -> None:
    raise _Terminated


@app.command()
def worker(concurrency: int = typer.Option(2, min=1, max=64)) -> None:
    """Run a standalone worker that executes queued jobs (scale out by running more)."""
    from .db import get_engine
    from .verification import set_server_mode
    from .worker import worker_loop

    set_server_mode(True)
    get_engine()
    _ensure_browser(required=False)
    con.print(f"worker started (concurrency {concurrency}); Ctrl-C to stop")
    try:
        asyncio.run(worker_loop(concurrency))
    except KeyboardInterrupt:
        pass


@app.command()
def demo(
    preset: str = typer.Option("clean", help="clean | flawed | blocked"),
    sites: str | None = typer.Option(None, help="bank,shop,insure (default all)"),
    host: str = typer.Option("127.0.0.1", help="Interface to listen on."),
    port: int | None = typer.Option(None, min=1, max=65535,
                                    help="Port of the first site; the others take the next ports (default 8701-8703)."),
    ports: str | None = typer.Option(None, help="Ports per site, e.g. bank=9701,shop=9702."),
) -> None:
    """Serve the fictional demo sites to test against."""
    from .demo.server import DEFAULT_PORTS, SITES, DemoPortError, bind_demo_sockets, create_site, serve_demo

    chosen = _split(sites) or list(SITES)
    unknown = [k for k in chosen if k not in SITES]
    if unknown:
        _fail(f"unknown demo site(s) {', '.join(unknown)}; choose from {', '.join(SITES)}")
    try:
        for k in chosen:
            create_site(k, preset)  # an unknown preset fails here, before any port is bound
    except ValueError as e:
        _fail(str(e))
    want: dict[str, int] = {}
    if port is not None:
        if port + len(chosen) - 1 > 65535:
            _fail("--port is too high for that many sites")
        want = {k: port + i for i, k in enumerate(chosen)}
    want.update(_parse_demo_ports(ports, chosen) if ports else {})
    try:
        # Default ports that are busy move to free ones; ports you chose must be free.
        socks = bind_demo_sockets(host, chosen, want, fallback=[k for k in chosen if k not in want])
    except DemoPortError as e:
        _fail(str(e))
    for k, s in socks.items():
        pt = s.getsockname()[1]
        moved = f"  [dim](port {DEFAULT_PORTS[k]} was busy; with the example suites pass --base-url http://{_t(host)}:{pt})[/dim]"
        con.print(f"{SITES[k]['name']}: http://{_t(host)}:{pt}  (pack: {SITES[k]['pack']})"
                  + (moved if k not in want and pt != DEFAULT_PORTS[k] else ""))
    con.print(f"preset: {_t(preset)}. Ctrl-C to stop.")
    try:
        asyncio.run(serve_demo(host=host, toggles=preset, sockets=socks))
    except KeyboardInterrupt:
        pass


@app.command()
def budget() -> None:
    """Show today's spend against the daily cap."""
    from .budget import budget_info

    con.print_json(json.dumps(budget_info()))


@app.command()
def kill(state: str = typer.Argument(..., help="on | off")) -> None:
    """Emergency stop: 'on' stops all new jobs and cancels running ones."""
    from .orchestrator import set_kill_switch

    if state not in ("on", "off"):
        _fail("use `axl kill on` or `axl kill off`")
    n = set_kill_switch(state == "on", _actor())
    con.print(f"kill switch {state}" + (f"; cancelled {n} active run(s)" if n else ""))


settings_app = typer.Typer(help="Show or change runtime settings (budgets, judge, allowlist, ...).",
                           invoke_without_command=True)
app.add_typer(settings_app, name="settings")


@settings_app.callback()
def settings_show(ctx: typer.Context) -> None:
    """Show current runtime settings and any drift from axl.yaml."""
    if ctx.invoked_subcommand:
        return
    from .db import all_settings
    from .settings import config_drift

    for k, v in sorted(all_settings().items()):
        con.print(f"  {k:<20} {_t(json.dumps(v))}")
    _print_drift(config_drift())


@settings_app.command("set")
def settings_set(key: str, value: str = typer.Argument(..., help='JSON or plain text, e.g. 25, true, \'["a","b"]\'')) -> None:
    """Change one runtime setting (audited)."""
    from .db import audit, set_setting
    from .settings import validate_settings

    try:
        parsed = json.loads(value)
    except ValueError:
        parsed = value
    try:
        changes = validate_settings({key: parsed})
    except ValueError as e:
        _fail(str(e))
    for k, v in changes.items():
        set_setting(k, v)
    audit(_actor(), "settings.update", "settings", None, **changes)
    con.print(f"[green]✔[/green] {_t(key)} = {_t(json.dumps(changes.get(key)))}")


@settings_app.command("sync")
def settings_sync() -> None:
    """Apply the runtime values axl.yaml sets explicitly (axl.yaml only seeds a new database)."""
    from .settings import sync_from_config

    changed = sync_from_config(_actor())
    con.print(f"[green]✔[/green] applied from axl.yaml: {_t(', '.join(changed))}" if changed else "nothing to sync")


def _print_drift(drift) -> None:
    for key, want, have in drift:
        con.print(f"[yellow]![/yellow] axl.yaml sets {_t(key)} = {_t(json.dumps(want))} but the active value is "
                  f"{_t(json.dumps(have))} (changed in the UI/API, or axl.yaml was edited later). "
                  "Run `axl settings sync` to apply axl.yaml.")


@app.command()
def report(run_id: int, out: Path | None = typer.Option(None, help="Folder to write the report into.")) -> None:
    """(Re)generate the reports for a finished run."""
    from .db import Run, session
    from .models import RunSummary
    from .orchestrator import jobs_for_run
    from .reports import write_reports

    with session() as s:
        r = s.get(Run, run_id)
        if not r:
            _fail(f"run {run_id} not found")
        if not r.summary:
            _fail(f"run {run_id} has no summary (status: {r.status}); only finished runs have reports")
        summary = RunSummary.model_validate(r.summary)
    path = write_reports(run_id, summary, jobs_for_run(run_id), out_dir=out)
    con.print(f"[green]✔[/green] {_t(path / 'index.html')}")


@token_app.command("create")
def token_create(name: str, role: str = typer.Option("runner", help="viewer | runner | editor | admin")) -> None:
    from .db import ROLES, audit, create_token

    if role not in ROLES:
        _fail(f"role must be one of {', '.join(ROLES)}")
    tid, tok = create_token(name, role)
    audit(_actor(), "token.create", "token", tid, role=role, name=name)
    con.print(f"token #{tid} ({_t(role)}) — shown once:\n{tok}")


@token_app.command("list")
def token_list() -> None:
    from sqlalchemy import select

    from .db import ApiToken, session

    t = Table("id", "name", "role", "revoked", "last used")
    with session() as s:
        for r in s.scalars(select(ApiToken).order_by(ApiToken.id)):
            t.add_row(str(r.id), _t(r.name), _t(r.role), "yes" if r.revoked else "", str(r.last_used_at or ""))
    con.print(t)


@token_app.command("revoke")
def token_revoke(token_id: int) -> None:
    from .db import ApiToken, audit, session

    with session() as s:
        r = s.get(ApiToken, token_id)
        if not r:
            _fail("token not found")
        r.revoked = True
    audit(_actor(), "token.revoke", "token", token_id)
    con.print(f"token #{token_id} revoked")


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
