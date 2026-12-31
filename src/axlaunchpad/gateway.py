# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""One interface to text/vision LLM calls across providers (judge, DOM agent, fetcher).

Model references look like ``anthropic:claude-opus-5-5``, ``openai:<model>``,
``gemini:<model>`` or ``ollama:<model>``. Computer-use agents call their provider SDKs
directly (see agents/); this gateway is for single request/response calls.
"""

from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass
from typing import Any

from .budget import BudgetGuard
from .config import get_config

PROVIDERS = ("anthropic", "openai", "gemini", "ollama")


class GatewayError(RuntimeError):
    pass


@dataclass
class Part:
    text: str | None = None
    image_png: bytes | None = None


@dataclass
class Completion:
    text: str
    model_ref: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    refused: bool = False
    refusal_detail: str | None = None

    def json(self) -> Any:
        return parse_json_loose(self.text)


def parse_json_loose(text: str) -> Any:
    """Parse JSON, tolerating code fences or prose around a single JSON object."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


def split_ref(model_ref: str) -> tuple[str, str]:
    provider, sep, model = model_ref.partition(":")
    if not sep or provider not in PROVIDERS or not model:
        raise GatewayError(f"model reference must be <provider>:<model> with provider in {PROVIDERS}: {model_ref!r}")
    return provider, model


def provider_available(provider: str) -> tuple[bool, str | None]:
    from . import keystore

    keystore.load()  # keys an admin saved in Server setup (cheap when the file hasn't changed)
    if provider == "anthropic":
        if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN") or _ant_profile_exists():
            return True, None
        return False, ("No Anthropic credentials: an admin can add a key in Server setup (or, on the server, "
                       "run `ant auth login` or set ANTHROPIC_API_KEY)")
    if provider == "openai":
        if os.environ.get("OPENAI_API_KEY"):
            return True, None
        return False, "No OpenAI key: an admin can add one in Server setup (or set OPENAI_API_KEY on the server)"
    if provider == "gemini":
        if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
            return True, None
        return False, "No Gemini key: an admin can add one in Server setup (or set GEMINI_API_KEY on the server)"
    if provider == "ollama":
        return _ollama_up()
    return False, f"unknown provider {provider}"


def _ant_profile_exists() -> bool:
    from pathlib import Path

    return (Path.home() / ".config" / "anthropic").is_dir()


PROVIDER_LABELS = {"anthropic": "Claude (Anthropic)", "openai": "OpenAI", "gemini": "Google Gemini",
                   "ollama": "Ollama (models on your own machines)"}


def check_provider(provider: str) -> tuple[bool, str]:
    """Whether the server can reach a provider with its credentials, using a free call (listing models).

    Says only what kind of answer came back: a provider's error text can quote part of the key."""
    label = PROVIDER_LABELS.get(provider, provider)
    if provider == "ollama":
        _ollama_cache.clear()
        ok, why = _ollama_up()
        return ok, "Ollama is running and answering." if ok else (why or "Ollama is not answering")
    ok, why = provider_available(provider)
    if not ok:
        return False, why or f"{label} is not connected"
    try:
        if provider == "anthropic":
            import anthropic

            anthropic.Anthropic(timeout=10, max_retries=0).models.list(limit=1)
        elif provider == "openai":
            import openai

            openai.OpenAI(timeout=10, max_retries=0).models.list()
        elif provider == "gemini":
            from google import genai
            from google.genai import types

            client = genai.Client(http_options=types.HttpOptions(timeout=10_000))
            next(iter(client.models.list(config={"page_size": 1})), None)
        else:
            return False, f"unknown provider {provider}"
    except Exception as e:  # noqa: BLE001 - every SDK has its own error types; we only read the status
        return _check_failure(label, e)
    return True, f"Connected: {label} accepted the key."


def _check_failure(label: str, e: Exception) -> tuple[bool, str]:
    code = getattr(e, "status_code", None) or getattr(e, "code", None)
    if not isinstance(code, int):
        code = getattr(getattr(e, "response", None), "status_code", None)
    if code == 401 or (code == 400 and "key" in type(e).__name__.lower()):
        return False, f"{label} refused this key ({code}): check it was copied in full and hasn't been revoked."
    if code == 403:
        return False, (f"{label} recognised the key but refused the request (403): check the key's "
                       "permissions, organisation or project.")
    if code == 429:
        return True, f"The key works, but {label} is rate-limiting it right now (429)."
    if isinstance(code, int):
        return False, f"{label} answered with an error ({code}). Try again in a minute."
    name = type(e).__name__
    if "Connection" in name or "Timeout" in name or "Connect" in name:
        return False, f"Couldn't reach {label} from the server (network, proxy or firewall)."
    return False, f"The check failed ({name})."


_ollama_cache: dict[str, tuple[bool, str | None]] = {}


def _ollama_up() -> tuple[bool, str | None]:
    base = get_config().ollama_base_url
    if base in _ollama_cache:
        return _ollama_cache[base]
    import httpx

    try:
        r = httpx.get(base.rstrip("/").removesuffix("/v1") + "/api/tags", timeout=2)
        ok = r.status_code == 200
        res = (True, None) if ok else (False, f"Ollama at {base} returned {r.status_code}")
    except httpx.HTTPError:
        res = (False, f"Ollama is not running at {base} (start it with `ollama serve`)")
    _ollama_cache[base] = res
    return res


def ollama_models() -> list[str]:
    import httpx

    base = get_config().ollama_base_url.rstrip("/").removesuffix("/v1")
    try:
        r = httpx.get(base + "/api/tags", timeout=2)
        return [m["name"] for m in r.json().get("models", [])]
    except Exception:  # noqa: BLE001
        return []


async def complete(
    model_ref: str,
    system: str,
    user: list[Part],
    *,
    guard: BudgetGuard | None = None,
    json_schema: dict | None = None,
    max_tokens: int = 4000,
    purpose: str = "judge",
    effort: str = "low",
) -> Completion:
    provider, model = split_ref(model_ref)
    if guard:
        guard.check(model_ref, est_input_tokens=8_000, est_output_tokens=max_tokens // 2)
    if provider == "anthropic":
        c = await _anthropic(model, system, user, json_schema, max_tokens, effort)
    elif provider == "openai":
        c = await _openai(model, system, user, json_schema, max_tokens)
    elif provider == "gemini":
        c = await _gemini(model, system, user, json_schema, max_tokens)
    else:
        c = await _ollama(model, system, user, json_schema, max_tokens)
    c.model_ref = model_ref
    if guard:
        c.cost_usd = guard.record(model_ref, c.input_tokens, c.output_tokens, purpose=purpose)
    return c


async def _anthropic(model: str, system: str, user: list[Part], schema: dict | None, max_tokens: int,
                     effort: str) -> Completion:
    import anthropic

    client = anthropic.AsyncAnthropic(timeout=180, max_retries=2)
    content: list[dict[str, Any]] = []
    for p in user:
        if p.image_png:
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                         "data": base64.b64encode(p.image_png).decode()}})
        if p.text:
            content.append({"type": "text", "text": p.text})
    output_config: dict[str, Any] = {"effort": effort}
    if schema:
        output_config["format"] = {"type": "json_schema", "schema": schema}
    kwargs: dict[str, Any] = dict(model=model, max_tokens=max(max_tokens, 8000), system=system,
                                  messages=[{"role": "user", "content": content}], output_config=output_config)
    try:
        # Judge calls opt into server-side refusal fallbacks so a false-positive decline doesn't
        # leave a result unjudged. (Agents under test never use fallbacks: refusals are measured.)
        resp = await client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                                                 **kwargs)
    except anthropic.BadRequestError as e:
        if "fallback" not in str(e).lower():
            raise GatewayError(f"Anthropic request rejected: {e.message}") from None
        resp = await client.messages.create(**kwargs)
    except anthropic.APIStatusError as e:
        raise GatewayError(f"Anthropic API error {e.status_code}: {e.message}") from None
    except anthropic.APIConnectionError:
        raise GatewayError("could not reach the Anthropic API") from None
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    u = resp.usage
    refused = resp.stop_reason == "refusal"
    detail = None
    if refused and getattr(resp, "stop_details", None):
        detail = f"{resp.stop_details.category}: {resp.stop_details.explanation}"
    return Completion(text=text, model_ref="", input_tokens=u.input_tokens + (u.cache_read_input_tokens or 0),
                      output_tokens=u.output_tokens, refused=refused, refusal_detail=detail)


async def _openai(model: str, system: str, user: list[Part], schema: dict | None, max_tokens: int) -> Completion:
    import openai

    client = openai.AsyncOpenAI(timeout=180, max_retries=2)
    content: list[dict[str, Any]] = []
    for p in user:
        if p.image_png:
            content.append({"type": "input_image",
                            "image_url": "data:image/png;base64," + base64.b64encode(p.image_png).decode()})
        if p.text:
            content.append({"type": "input_text", "text": p.text})
    kwargs: dict[str, Any] = dict(model=model, instructions=system, input=[{"role": "user", "content": content}],
                                  max_output_tokens=max_tokens)
    if schema:
        kwargs["text"] = {"format": {"type": "json_schema", "name": "result", "schema": schema, "strict": True}}
    try:
        resp = await client.responses.create(**kwargs)
    except openai.APIStatusError as e:
        raise GatewayError(f"OpenAI API error {e.status_code}: {e.message}") from None
    except openai.APIConnectionError:
        raise GatewayError("could not reach the OpenAI API") from None
    u = resp.usage
    return Completion(text=resp.output_text or "", model_ref="", input_tokens=getattr(u, "input_tokens", 0) or 0,
                      output_tokens=getattr(u, "output_tokens", 0) or 0)


async def _gemini(model: str, system: str, user: list[Part], schema: dict | None, max_tokens: int) -> Completion:
    from google import genai
    from google.genai import types

    client = genai.Client(http_options=genai.types.HttpOptions(timeout=180_000))
    parts: list[Any] = []
    for p in user:
        if p.image_png:
            parts.append(types.Part.from_bytes(data=p.image_png, mime_type="image/png"))
        if p.text:
            parts.append(types.Part.from_text(text=p.text))
    cfg: dict[str, Any] = {"system_instruction": system, "max_output_tokens": max_tokens}
    if schema:
        cfg["response_mime_type"] = "application/json"
        cfg["response_json_schema"] = schema
    try:
        resp = await client.aio.models.generate_content(model=model, contents=parts,
                                                        config=types.GenerateContentConfig(**cfg))
    except Exception as e:  # noqa: BLE001 - google errors vary by transport
        raise GatewayError(f"Gemini API error: {type(e).__name__}: {str(e)[:300]}") from None
    um = getattr(resp, "usage_metadata", None)
    return Completion(text=resp.text or "", model_ref="",
                      input_tokens=getattr(um, "prompt_token_count", 0) or 0,
                      output_tokens=getattr(um, "candidates_token_count", 0) or 0)


async def _ollama(model: str, system: str, user: list[Part], schema: dict | None, max_tokens: int) -> Completion:
    import openai

    client = openai.AsyncOpenAI(base_url=get_config().ollama_base_url, api_key="ollama", timeout=300, max_retries=1)
    content: list[dict[str, Any]] = []
    for p in user:
        if p.image_png:
            content.append({"type": "image_url",
                            "image_url": {"url": "data:image/png;base64," + base64.b64encode(p.image_png).decode()}})
        if p.text:
            content.append({"type": "text", "text": p.text})
    kwargs: dict[str, Any] = dict(model=model, max_tokens=max_tokens,
                                  messages=[{"role": "system", "content": system},
                                            {"role": "user", "content": content}])
    if schema:
        # Ollama constrains decoding to the schema (grammar), which small models need.
        kwargs["response_format"] = {"type": "json_schema",
                                     "json_schema": {"name": "result", "schema": schema, "strict": True}}
    try:
        try:
            resp = await client.chat.completions.create(**kwargs)
        except openai.BadRequestError:
            if not schema:
                raise
            kwargs["response_format"] = {"type": "json_object"}  # older Ollama
            resp = await client.chat.completions.create(**kwargs)
    except openai.APIStatusError as e:
        raise GatewayError(f"Ollama error {e.status_code}: {e.message}") from None
    except openai.APIConnectionError:
        raise GatewayError("could not reach Ollama") from None
    u = resp.usage
    return Completion(text=resp.choices[0].message.content or "", model_ref="",
                      input_tokens=getattr(u, "prompt_tokens", 0) or 0,
                      output_tokens=getattr(u, "completion_tokens", 0) or 0)
