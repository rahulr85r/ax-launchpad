# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Cost accounting and hard spending caps (daily, per run, per scenario x agent job)."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select

from .config import get_config
from .db import Spend, get_setting, session, utcnow

# USD per million tokens: input, output, cache_read, cache_write.
# Anthropic prices from the Claude API model table (2026-11). OpenAI/Gemini entries are
# placeholders: set real prices under `pricing:` in axl.yaml for your contract.
PRICES: dict[str, dict[str, float]] = {
    "anthropic:claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_read": 0.20, "cache_write": 5.0},
    "anthropic:claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.10, "cache_write": 2.5},
    "anthropic:claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125},
    "anthropic:claude-fable-5-2": {"input": 8.0, "output": 40.0, "cache_read": 0.20, "cache_write": 10.0},
    "anthropic:claude-opus-5": {"input": 5.0, "output": 25.0, "cache_read": 0.50, "cache_write": 6.25},
    "anthropic:claude-opus-4-8": {"input": 5.0, "output": 25.0, "cache_read": 0.50, "cache_write": 6.25},
}
FALLBACK_PRICE = {"input": 5.0, "output": 25.0, "cache_read": 0.5, "cache_write": 6.25}  # conservative


class BudgetExceeded(RuntimeError):
    pass


def price_for(model_ref: str) -> tuple[dict[str, float], bool]:
    """Return (price, known). Unknown models get a conservative fallback and known=False."""
    provider = model_ref.split(":", 1)[0]
    if provider == "ollama":
        return {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0}, True
    cfg = get_config()
    if model_ref in cfg.pricing:
        return {**FALLBACK_PRICE, **cfg.pricing[model_ref]}, True
    if model_ref in PRICES:
        return PRICES[model_ref], True
    return FALLBACK_PRICE, False


def cost_of(model_ref: str, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0) -> float:
    p, _ = price_for(model_ref)
    return (
        input_tokens * p["input"] + output_tokens * p["output"]
        + cache_read * p["cache_read"] + cache_write * p["cache_write"]
    ) / 1_000_000


def today() -> str:
    return utcnow().strftime("%Y-%m-%d")


def spent_today() -> float:
    with session() as s:
        return float(s.scalar(select(func.coalesce(func.sum(Spend.cost_usd), 0.0)).where(Spend.day == today())) or 0.0)


def spent_for_run(run_id: int) -> float:
    with session() as s:
        return float(s.scalar(select(func.coalesce(func.sum(Spend.cost_usd), 0.0)).where(Spend.run_id == run_id)) or 0.0)


def history(days: int = 14) -> list[dict]:
    with session() as s:
        rows = s.execute(
            select(Spend.day, func.sum(Spend.cost_usd)).group_by(Spend.day).order_by(Spend.day.desc()).limit(days)
        ).all()
    return [{"day": d, "usd": round(float(v or 0), 4)} for d, v in reversed(rows)]


def budget_info() -> dict:
    cap = float(get_setting("daily_budget_usd", 10.0))
    spent = spent_today()
    return {
        "daily_cap_usd": cap,
        "spent_today_usd": round(spent, 4),
        "remaining_usd": round(max(0.0, cap - spent), 4),
        "per_run_cap_usd": float(get_setting("per_run_budget_usd", 5.0)),
        "history": history(),
    }


@dataclass
class BudgetGuard:
    """Checked before every paid model call; records every call's actual cost."""

    run_id: int | None
    job_id: int | None
    job_cap_usd: float
    job_spent: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0

    def check(self, model_ref: str, est_input_tokens: int = 20_000, est_output_tokens: int = 2_000) -> None:
        if model_ref.startswith("ollama:"):
            return
        est = cost_of(model_ref, est_input_tokens, est_output_tokens)
        if self.job_cap_usd and self.job_spent + est > self.job_cap_usd:
            raise BudgetExceeded(
                f"scenario budget reached (${self.job_spent:.2f} of ${self.job_cap_usd:.2f}); raise defaults.budget_usd"
            )
        if self.run_id is not None:
            run_cap = float(get_setting("per_run_budget_usd", 5.0))
            if run_cap and spent_for_run(self.run_id) + est > run_cap:
                raise BudgetExceeded(f"per-run budget of ${run_cap:.2f} reached")
        cap = float(get_setting("daily_budget_usd", 10.0))
        if spent_today() + est > cap:
            raise BudgetExceeded(f"daily budget of ${cap:.2f} reached; resets at 00:00 UTC or raise it in Settings")

    def record(self, model_ref: str, input_tokens: int, output_tokens: int, cache_read: int = 0,
               cache_write: int = 0, purpose: str = "agent") -> float:
        cost = cost_of(model_ref, input_tokens, output_tokens, cache_read, cache_write)
        self.job_spent += cost
        self.input_tokens += input_tokens + cache_read + cache_write
        self.output_tokens += output_tokens
        provider, _, model = model_ref.partition(":")
        with session() as s:
            s.add(Spend(day=today(), run_id=self.run_id, job_id=self.job_id, provider=provider, model=model,
                        input_tokens=input_tokens + cache_read + cache_write, output_tokens=output_tokens,
                        cost_usd=cost, purpose=purpose))
        return cost


# What one job uses, for the pre-run estimate. Measured on real runs (January 2027, Claude Opus 5.5, 11 retail
# journeys on a test shop): a browser agent's job took 4-8 steps, about 45,000 input tokens (mostly cached) and
# 800 output tokens, $0.07-0.08 and 20-30 seconds; the judge about 4,000 in and 170 out per job. The estimate
# allows roughly twice that, because real sites often take more steps. Spending caps, not the estimate, are what
# stop a run that costs more.
AGENT_JOB_TOKENS = {"input_tokens": 15_000, "output_tokens": 1_600, "cache_read": 60_000, "cache_write": 10_000}
JUDGE_JOB_TOKENS = {"input_tokens": 6_000, "output_tokens": 400}
AGENT_JOB_MINUTES = 0.75
LOCAL_MODEL_JOB_MINUTES = 3.0   # local models share one machine, so these are counted one after another
NO_MODEL_JOB_MINUTES = 0.2      # scripted baselines: seconds, no model calls


def estimate_run(n_jobs_by_agent: dict[str, int], agent_models: dict[str, str], judged_jobs: int,
                 judge_model: str | None, parallel: int = 1) -> dict:
    """Rough pre-run estimate of cost and wall-clock time. `parallel` is how many jobs run at once."""
    total = 0.0
    job_minutes = 0.0    # jobs that can run side by side
    local_minutes = 0.0
    for agent, n in n_jobs_by_agent.items():
        model = agent_models.get(agent, "")
        if not model:
            job_minutes += n * NO_MODEL_JOB_MINUTES
            continue
        if model.startswith("ollama:"):
            local_minutes += n * LOCAL_MODEL_JOB_MINUTES
            continue
        total += n * cost_of(model, **AGENT_JOB_TOKENS)
        job_minutes += n * AGENT_JOB_MINUTES
    if judge_model and not judge_model.startswith("ollama:"):
        total += judged_jobs * cost_of(judge_model, **JUDGE_JOB_TOKENS)
    minutes = job_minutes / max(1, parallel) + local_minutes
    remaining = budget_info()["remaining_usd"]
    return {
        "jobs": sum(n_jobs_by_agent.values()),
        "est_cost_usd": round(total, 2),
        "est_minutes": round(minutes, 1),
        "budget_remaining_usd": remaining,
        "within_budget": total <= remaining,
    }
