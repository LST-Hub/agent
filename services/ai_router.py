"""
Which OpenAI model answers, and what happens when OpenAI fails.

Router (PM / management questions in the Agent chat, services/pm_assistant.py): a short, plain lookup question
("hours of Mayur last week", "who has not posted today") goes to OPENAI_SIMPLE_MODEL (default the extraction model,
gpt-4.1-mini); anything that asks for a summary, comparison, reasons or advice, or is long, goes to
OPENAI_ASSISTANT_MODEL (gpt-4.1). When the simple model's answer is empty or says it could not find the data, the
question is asked again with the main model. Off unless AI_ROUTER=on (everything goes to the main model).

Fallback (every OpenAI call, through services/observability.tracked): when a call fails with a rate limit, timeout,
connection problem, server error or an unknown model, it is tried once more with the fallback model
(OPENAI_FALLBACK_MODEL, else the other model family, FALLBACKS). A bad request is not retried. Both tries are recorded in
ai_usage, so ops-status shows how often the fallback was needed.
"""

import os
import re
from typing import Optional

# A model's fallback is in the other family, so an outage of one model family does not stop the agent.
FALLBACKS = {"gpt-5.5": "gpt-4.1", "gpt-5.4-mini": "gpt-4.1-mini", "gpt-5.4": "gpt-4.1",
             "gpt-4.1-mini": "gpt-5.4-mini", "gpt-4.1-nano": "gpt-4.1-mini", "gpt-4.1": "gpt-5.5",
             "gpt-4o-mini": "gpt-4.1-mini", "gpt-4o": "gpt-4.1"}
REASONING_HEADROOM = 2000        # extra output tokens when the model reasons (reasoning counts as output)
RETRY_STATUS = {404, 408, 409, 429, 500, 502, 503, 504}

# words that need the stronger model: summaries, reasons, comparisons, advice, reading descriptions
COMPLEX = re.compile(
    r"\b(why|summar\w*|analy\w*|compar\w*|vs|versus|differen\w*|trend\w*|explain\w*|reason\w*|recommend\w*|"
    r"suggest\w*|should|advice|advise|insight\w*|pattern\w*|risk\w*|describe|description\w*|worked on|"
    r"what did|report|review|assess\w*|improv\w*|plan for|forecast|capacity|utili[sz]\w*|billable share|"
    r"rank\w*|top \d+|which (?:project|person|people)s? (?:is|are|has|have) (?:the )?(?:most|least|best|worst))\b",
    re.IGNORECASE)
SIMPLE_MAX_CHARS = 90
UNSURE = re.compile(r"could ?n[o']t find|can ?n[o']t find|not able to|unable to|i don'?t have|no data|"
                    r"cannot see|can'?t see", re.IGNORECASE)


def enabled() -> bool:
    return os.getenv("AI_ROUTER", "off").strip().lower() not in ("off", "0", "false", "no")


def simple_model() -> str:
    from config.settings import settings
    return (os.getenv("OPENAI_SIMPLE_MODEL") or settings.ai.extraction_model).strip()


def is_simple(question: str) -> bool:
    q = " ".join((question or "").split())
    return (0 < len(q) <= SIMPLE_MAX_CHARS and "\n" not in (question or "").strip() and q.count("?") <= 1
            and not COMPLEX.search(q))


def choose(question: str, main_model: str) -> str:
    """The model for a PM / management question."""
    if not enabled():
        return main_model
    cheap = simple_model()
    return cheap if cheap and cheap != main_model and is_simple(question) else main_model


def unsure(answer: Optional[str]) -> bool:
    """An answer worth asking the main model again: empty, or the model says it could not find the data."""
    return not (answer or "").strip() or bool(UNSURE.search(answer or ""))


def fallback_for(model: str) -> Optional[str]:
    override = (os.getenv("OPENAI_FALLBACK_MODEL") or "").strip()
    if override:
        return override if override != model else None
    m = (model or "").lower()
    best = max((k for k in FALLBACKS if m.startswith(k)), key=len, default=None)
    return FALLBACKS.get(best) if best else None


def retryable(exc: BaseException) -> bool:
    """A rate limit, timeout, connection or server problem, or an unknown model: worth one try on another model."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status in RETRY_STATUS or status >= 500
    name = type(exc).__name__
    return name in ("APITimeoutError", "APIConnectionError", "RateLimitError", "InternalServerError",
                    "TimeoutError", "ConnectionError", "ReadTimeout", "ConnectTimeout")


# ------------------------------------------------------------------ GPT-5 models: the request settings they accept

def reasoning_model(model: str) -> bool:
    """GPT-5 and o-series models: reasoning_effort, max_completion_tokens, temperature only without reasoning."""
    m = (model or "").lower()
    return m.startswith(("gpt-5", "o1", "o3", "o4"))


def default_effort() -> str:
    """OPENAI_REASONING_EFFORT (default none: as fast as gpt-4.1; low / medium / high think more first)."""
    return (os.getenv("OPENAI_REASONING_EFFORT") or "none").strip().lower()


def adapt(kw: dict) -> dict:
    """The same request in the form the model accepts. GPT-5: max_tokens -> max_completion_tokens (with room for
    reasoning), a reasoning_effort (default none), and temperature only when there is no reasoning; with function
    tools only "none" works in chat completions (tried Dec 2026: gpt-5.5 and gpt-5.4-mini answer 400 otherwise).
    Older models: no reasoning_effort."""
    kw = dict(kw)
    if not reasoning_model(kw.get("model", "")):
        kw.pop("reasoning_effort", None)
        return kw
    if kw.get("tools"):
        kw["reasoning_effort"] = "none"
    effort = kw.setdefault("reasoning_effort", default_effort())
    if "max_tokens" in kw:
        kw["max_completion_tokens"] = kw.pop("max_tokens")
    if effort != "none":
        kw.pop("temperature", None)
        if "max_completion_tokens" in kw:
            kw["max_completion_tokens"] += REASONING_HEADROOM
    return kw


def relax(kw: dict, exc: BaseException):
    """After a 400 for one setting the model does not support (temperature, reasoning_effort, ...): the request
    without it, else None."""
    if getattr(exc, "status_code", None) != 400:
        return None
    text = str(exc)
    for name in ("temperature", "reasoning_effort", "max_tokens", "tool_choice"):
        if name in kw and f"'{name}'" in text:
            out = dict(kw)
            out.pop(name)
            return out
    return None
