"""LLM adapter: one small interface over Gemini and Claude, with per-call tracing.

Messages use a neutral format:
  {"role": "user", "text": "..."}
  {"role": "assistant", "text": "...", "tool_calls": [{"id", "name", "args"}], "raw": <provider-native>}
  {"role": "tool", "results": [{"id", "name", "result": {...}}]}

Every call is logged to the `llm_calls` table with tokens, list-price cost and latency.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from trustdesk.config import Settings, get_settings
from trustdesk.db import Database

for _name in ("httpx", "google_genai", "google.genai"):
    logging.getLogger(_name).setLevel(logging.WARNING)

# USD per 1M tokens (input, output), paid-tier list prices. Output includes thinking tokens.
# Free-tier calls are billed $0; we still record the list-price cost so runs are comparable.
PRICES: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.6-flash": (1.50, 7.50),
    "gemini-3.5-flash": (1.50, 9.00),
    # Gemma models on the Gemini API are free-only: no paid list price.
    "gemma-4-31b-it": (0.0, 0.0),
    "gemma-4-26b-a4b-it": (0.0, 0.0),
}


class RateLimiter:
    """Client-side requests-per-minute limit per model, shared by every thread in the process.

    The Gemini free tier allows 15 requests per minute per model; we stay just under it so runs
    wait politely instead of collecting 429 errors. Set LLM_RPM=0 to disable (paid tiers).
    """

    def __init__(self, rpm: int):
        self.rpm = rpm
        self._lock = threading.Lock()
        self._sent: dict[str, list[float]] = {}

    def wait(self, model: str) -> None:
        if self.rpm <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                window = [t for t in self._sent.get(model, []) if now - t < 60]
                if len(window) < self.rpm:
                    window.append(now)
                    self._sent[model] = window
                    return
                sleep_for = 60 - (now - window[0]) + 0.05
                self._sent[model] = window
            time.sleep(sleep_for)


RATE_LIMITER = RateLimiter(int(os.getenv("LLM_RPM", "14")))


class QuotaExhausted(RuntimeError):
    """The provider refused for quota reasons and retrying will not help soon."""


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON schema (object)


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    raw: Any = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0

    def as_message(self) -> dict[str, Any]:
        return {"role": "assistant", "text": self.text, "tool_calls": self.tool_calls, "raw": self.raw}


class LLM(Protocol):
    provider: str
    model: str

    def chat(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None = None,
        *,
        session_id: str = "-",
        purpose: str = "agent",
        json_mode: bool = False,
    ) -> LLMResponse: ...


def cost_for(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = PRICES.get(model, (0.0, 0.0))
    return round(input_tokens / 1e6 * price_in + output_tokens / 1e6 * price_out, 6)


def _merge_user_texts(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Providers want alternating turns: fold consecutive user texts into one."""
    out: list[dict[str, Any]] = []
    for m in messages:
        if m["role"] == "user" and out and out[-1]["role"] == "user":
            out[-1] = {"role": "user", "text": out[-1]["text"] + "\n\n" + m["text"]}
        else:
            out.append(m)
    return out


_NETWORK_ERRORS = ("ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "RemoteProtocolError")


def _is_network_error(e: BaseException) -> bool:
    """Transient transport failures (DNS, dropped connection, timeout), whatever the HTTP library."""
    names = {cls.__name__ for cls in type(e).__mro__}
    return bool(names & set(_NETWORK_ERRORS)) or isinstance(e, TimeoutError | ConnectionError)


class _Base:
    provider = "base"

    def __init__(self, model: str, db: Database | None, max_retries: int = 6):
        self.model = model
        self.db = db
        self.max_retries = max_retries

    def _with_retries(self, fn):
        delay = 2.0
        for attempt in range(self.max_retries + 1):
            RATE_LIMITER.wait(self.model)
            try:
                return fn()
            except Exception as e:
                code = getattr(e, "code", None) or getattr(e, "status_code", None)
                text = str(e)
                if code == 429 and re.search(r"PerDay|per day|daily", text, re.I):
                    raise QuotaExhausted(text[:400]) from e
                retryable = code in (429, 500, 502, 503, 504, 529) or _is_network_error(e)
                if not retryable or attempt == self.max_retries:
                    if code == 429:
                        raise QuotaExhausted(text[:400]) from e
                    raise
                hint = re.search(r"retry in ([\d.]+)s", text)
                wait = float(hint.group(1)) + 1 if hint else delay
                time.sleep(wait + random.random())
                delay = min(delay * 2, 60)
        raise AssertionError("unreachable")

    def _trace(self, resp: LLMResponse, session_id: str, purpose: str) -> None:
        resp.cost_usd = cost_for(self.model, resp.input_tokens, resp.output_tokens)
        if self.db is not None:
            self.db.log_llm_call(
                session_id,
                purpose,
                self.provider,
                self.model,
                resp.input_tokens,
                resp.output_tokens,
                resp.cost_usd,
                resp.latency_ms,
            )


class GeminiLLM(_Base):
    provider = "gemini"

    def __init__(self, model: str, api_key: str, db: Database | None = None):
        super().__init__(model, db)
        from google import genai
        from google.genai import types

        self._types = types
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=120_000, retry_options=types.HttpRetryOptions(attempts=1)),
        )

    def _contents(self, messages: list[dict[str, Any]]) -> list[Any]:
        t = self._types
        contents = []
        for m in _merge_user_texts(messages):
            if m["role"] == "user":
                contents.append(t.Content(role="user", parts=[t.Part(text=m["text"])]))
            elif m["role"] == "assistant":
                raw = m.get("raw")
                if isinstance(raw, t.Content):  # keeps thought signatures intact
                    contents.append(raw)
                else:
                    parts = [t.Part(text=m["text"])] if m.get("text") else []
                    parts += [
                        t.Part(function_call=t.FunctionCall(id=c.get("id"), name=c["name"], args=c["args"]))
                        for c in m.get("tool_calls", [])
                    ]
                    contents.append(t.Content(role="model", parts=parts or [t.Part(text="")]))
            elif m["role"] == "tool":
                contents.append(
                    t.Content(
                        role="user",
                        parts=[
                            t.Part(
                                function_response=t.FunctionResponse(
                                    id=r.get("id"), name=r["name"], response={"result": r["result"]}
                                )
                            )
                            for r in m["results"]
                        ],
                    )
                )
        return contents

    def chat(self, system, messages, tools=None, *, session_id="-", purpose="agent", json_mode=False):
        t = self._types
        config = t.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=2048,
            automatic_function_calling=t.AutomaticFunctionCallingConfig(disable=True),
        )
        if tools:
            config.tools = [
                t.Tool(
                    function_declarations=[
                        t.FunctionDeclaration(
                            name=s.name, description=s.description, parameters_json_schema=s.parameters
                        )
                        for s in tools
                    ]
                )
            ]
        if json_mode:
            config.response_mime_type = "application/json"
        contents = self._contents(messages)
        start = time.perf_counter()
        r = self._with_retries(
            lambda: self._client.models.generate_content(model=self.model, contents=contents, config=config)
        )
        latency = int((time.perf_counter() - start) * 1000)
        content = r.candidates[0].content if r.candidates and r.candidates[0].content else None
        parts = (content.parts if content else None) or []
        text = "".join(p.text for p in parts if p.text and not p.thought)
        calls = [
            {
                "id": p.function_call.id or f"call_{i}",
                "name": p.function_call.name,
                "args": p.function_call.args or {},
            }
            for i, p in enumerate(parts)
            if p.function_call
        ]
        usage = r.usage_metadata
        resp = LLMResponse(
            text=text.strip(),
            tool_calls=calls,
            raw=content,
            input_tokens=(usage.prompt_token_count or 0) if usage else 0,
            output_tokens=((usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0))
            if usage
            else 0,
            latency_ms=latency,
        )
        self._trace(resp, session_id, purpose)
        return resp


class AnthropicLLM(_Base):
    """Claude adapter. Implemented against the Messages API; not exercised in this build's measured runs
    (the measured runs used Gemini), so treat it as untested."""

    provider = "anthropic"

    def __init__(self, model: str, api_key: str, db: Database | None = None):
        super().__init__(model, db)
        import anthropic

        self._client = anthropic.Anthropic(api_key=api_key, max_retries=0)

    def _messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in _merge_user_texts(messages):
            if m["role"] == "user":
                out.append({"role": "user", "content": m["text"]})
            elif m["role"] == "assistant":
                blocks: list[dict[str, Any]] = []
                if m.get("text"):
                    blocks.append({"type": "text", "text": m["text"]})
                blocks += [
                    {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"]}
                    for c in m.get("tool_calls", [])
                ]
                out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "…"}]})
            elif m["role"] == "tool":
                out.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": r["id"],
                                "content": json.dumps(r["result"]),
                            }
                            for r in m["results"]
                        ],
                    }
                )
        return out

    def chat(self, system, messages, tools=None, *, session_id="-", purpose="agent", json_mode=False):
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": 2048,
            "system": system + ("\nRespond with JSON only." if json_mode else ""),
            "messages": self._messages(messages),
        }
        if tools:
            kwargs["tools"] = [
                {"name": s.name, "description": s.description, "input_schema": s.parameters} for s in tools
            ]
        start = time.perf_counter()
        r = self._with_retries(lambda: self._client.messages.create(**kwargs))
        latency = int((time.perf_counter() - start) * 1000)
        text = "".join(b.text for b in r.content if b.type == "text")
        calls = [
            {"id": b.id, "name": b.name, "args": dict(b.input)} for b in r.content if b.type == "tool_use"
        ]
        resp = LLMResponse(
            text=text.strip(),
            tool_calls=calls,
            raw=None,
            input_tokens=r.usage.input_tokens,
            output_tokens=r.usage.output_tokens,
            latency_ms=latency,
        )
        self._trace(resp, session_id, purpose)
        return resp


def make_llm(role: str = "agent", db: Database | None = None, settings: Settings | None = None) -> LLM:
    """role: 'agent' (TrustDesk and baseline) or 'shopper' (the simulated shopper)."""
    s = settings or get_settings()
    provider = s.llm_provider if role == "agent" else s.shopper_provider
    model = s.agent_model if role == "agent" else s.shopper_model
    if provider == "gemini":
        if not s.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is not set (see .env.example)")
        return GeminiLLM(model, s.gemini_api_key, db)
    if provider == "anthropic":
        if not s.anthropic_api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set (see .env.example)")
        return AnthropicLLM(model, s.anthropic_api_key, db)
    raise ValueError(f"unknown LLM provider {provider!r}")
