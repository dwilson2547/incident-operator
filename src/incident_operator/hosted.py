"""A model behind an OpenAI-compatible API (OpenRouter, or a vLLM or llama.cpp server), for replay only (design §9.6).
The running service never uses this: its prompts go to gpu-scheduler, inside the house.

Whatever is sent has been through a Redactor: it happens in `ask()`, the only method that sends, so a caller can't
skip it. A reply format can't be redacted (its names are what the answer is matched by), so one that holds something
to take out is refused. On OpenRouter every request also demands zero data retention and no training on prompts.
That is set here rather than in the settings, so it can't be lost from them; with no provider that agrees, OpenRouter
refuses the request (503) and nothing is processed.

Answers come back in the shape of a finished gpu-scheduler job, so replay reads both the same way.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from .redact import Redactor
from .settings import Env

log = logging.getLogger("incident_operator.hosted")

ATTEMPTS = 4
RETRY = {429, 502, 503}              # turned away: nothing ran
LOST = {408, 504, 524}               # a timeout on the way: it may have run, and be billed
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
MAX_WAIT = 60.0                      # seconds; a longer Retry-After is an answer, not a pause
REASONING_ROOM = 16384               # extra output tokens when the model thinks: thinking counts towards max_tokens
PRIVATE_ROUTING = {"zdr": True, "data_collection": "deny", "require_parameters": True}


class HostedError(RuntimeError):
    pass


class BudgetSpent(HostedError):
    """The run's spending limit is reached, or can't be kept any more: nothing more is sent."""


@dataclass
class Spending:
    """What a run has cost so far, over all its incidents, from the costs the API reports. An answer that was lost may
    have been billed without saying how much, so after one of those the limit can't be kept and the run ends."""
    limit_usd: float
    cost: float = 0.0
    calls: int = 0
    unknown: str = ""                # why the cost is no longer known

    def check(self) -> None:
        if self.unknown:
            raise BudgetSpent(f"{self.unknown}, so what it cost is unknown and the ${self.limit_usd:.2f} limit "
                              "(HOSTED_MAX_COST_USD) can't be kept: nothing more is sent. See the provider's own usage "
                              "page, then run the incidents that are left")
        if self.cost >= self.limit_usd:
            raise BudgetSpent(f"spent ${self.cost:.4f} of the ${self.limit_usd:.2f} limit (HOSTED_MAX_COST_USD):"
                              " nothing more is sent")


@dataclass
class HostedConfig:
    url: str                         # up to and including /v1
    api_key: str
    model: str
    redact: list[str]                # names to take out besides what redact.py recognises (domains, people)
    max_cost_usd: float              # for the whole run, from the costs the API reports
    reasoning: str = "none"          # OpenRouter's effort: none | low | medium | high
    temperature: float | None = 0.0  # 0 as gpu-scheduler, which decodes greedily; None leaves it out of the request
    timeout: float = 900.0

    @classmethod
    def from_env(cls, env: Env, model: str, sending: bool, **options: Any) -> HostedConfig:
        """`sending` False (a dry run) needs no key."""
        cost = env.str("HOSTED_MAX_COST_USD")
        return cls(url=env.str("HOSTED_URL").rstrip("/"), api_key=env.str("HOSTED_API_KEY") if sending else "",
                   model=model, redact=env.list("HOSTED_REDACT"), max_cost_usd=float(cost) if cost else 0.0, **options)


def _first_json(text: str) -> dict | None:
    """The reply's first JSON object: some providers wrap it in a code fence even with a schema."""
    start = text.find("{")
    if start < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _error_text(r: httpx.Response) -> str:
    try:
        error = r.json()["error"]
        return str(error["message"] if isinstance(error, dict) else error)[:300]
    except (ValueError, KeyError, TypeError):
        return r.text[:300]


def sendable_format(redactor: Redactor, schema: dict) -> bool:
    text = json.dumps(schema, ensure_ascii=False)
    return redactor.text(text) == text


class HostedModel:
    """One per incident, as its Redactor is; `spending` is the run's."""

    def __init__(self, cfg: HostedConfig, redactor: Redactor, spending: Spending,
                 transport: httpx.BaseTransport | None = None):
        self.cfg, self.redactor, self.spending = cfg, redactor, spending
        host = urlsplit(cfg.url).hostname or ""
        self.openrouter = host == "openrouter.ai" or host.endswith(".openrouter.ai")
        self._http = httpx.Client(timeout=cfg.timeout, transport=transport,
                                  headers={"Authorization": f"Bearer {cfg.api_key}"})

    def body(self, messages: list[dict], schema: dict | None, max_new_tokens: int) -> dict:
        """The request exactly as sent, redacted."""
        thinking = self.cfg.reasoning != "none"
        body: dict[str, Any] = {
            "model": self.cfg.model, "messages": self.redactor.messages(messages),
            "max_tokens": max_new_tokens + (REASONING_ROOM if thinking else 0)}
        if self.cfg.temperature is not None:
            body["temperature"] = self.cfg.temperature
        if schema is not None:
            if not sendable_format(self.redactor, schema):
                raise HostedError("the reply format names something that has to be redacted: not sent")
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "reply", "strict": True, "schema": schema}}
        if self.openrouter:
            body |= {"provider": PRIVATE_ROUTING, "reasoning": {"effort": self.cfg.reasoning}}
        else:
            body["reasoning_effort"] = self.cfg.reasoning
        return body

    def ask(self, messages: list[dict], schema: dict | None, max_new_tokens: int) -> dict:
        self.spending.check()
        data = self._post(self.body(messages, schema, max_new_tokens))
        usage = data.get("usage") or {}
        self.spending.calls += 1
        self.spending.cost += float(usage.get("cost") or 0.0)
        if usage.get("cost") is None:
            self._cost_lost("an answer came without its cost")
        choice = (data.get("choices") or [{}])[0]
        if data.get("error") or choice.get("error"):              # an error after the 200 was sent
            error = data.get("error") or choice["error"]
            raise HostedError(f"{self.cfg.model}: {error.get('message') if isinstance(error, dict) else error}")
        text = (choice.get("message") or {}).get("content") or ""
        result = {"text": text, "input_tokens": usage.get("prompt_tokens"),
                  "output_tokens": usage.get("completion_tokens"), "finish": choice.get("finish_reason"),
                  "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
                  "cost": usage.get("cost")}
        if schema is not None:
            result["json"] = _first_json(text)
        return {"status": "done", "result": result, "ran_model": data.get("model") or self.cfg.model,
                "worker": data.get("provider") or urlsplit(self.cfg.url).hostname}

    def _cost_lost(self, why: str) -> None:
        if self.openrouter:                       # a server of our own reports no costs and sends no bill
            self.spending.unknown = why

    def _post(self, body: dict) -> dict:
        """Asks again only if the request was turned away or never arrived: one that may have run could bill twice."""
        for attempt in range(1, ATTEMPTS + 1):
            wait = 2.0 ** attempt
            try:
                r = self._http.post(self.cfg.url + "/chat/completions", json=body)
            except NOT_SENT as e:
                why = f"{type(e).__name__}: {e}"
            except httpx.TransportError as e:
                why = (f"no answer within {self.cfg.timeout:.0f}s" if isinstance(e, httpx.ReadTimeout)
                       else f"the connection broke ({type(e).__name__})")
                self._cost_lost(why)
                raise HostedError(why) from None
            else:
                if r.is_success:
                    try:
                        return r.json()
                    except ValueError:
                        self._cost_lost("an answer wasn't readable")
                        raise HostedError(f"the answer wasn't JSON: {r.text[:200]}") from None
                if r.status_code in LOST:
                    self._cost_lost(f"a request timed out on the way (HTTP {r.status_code})")
                why = f"HTTP {r.status_code}: {_error_text(r)}"
                after = r.headers.get("retry-after", "")
                wait = float(after) if after.isdigit() else wait
                if r.status_code not in RETRY or wait > MAX_WAIT:
                    raise HostedError(why)
            if attempt == ATTEMPTS:
                raise HostedError(f"{why} (after {ATTEMPTS} attempts)")
            log.warning("%s; trying again in %.0fs", why, wait)
            time.sleep(wait)
        raise AssertionError("unreachable")
