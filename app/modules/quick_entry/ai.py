"""AI fallback for quick-entry notes the rule parser can't read.

Providers are tried in order (OpenRouter free models, Gemini, then Groq); the first one
that answers with valid JSON wins. Both speak the OpenAI chat-completions format, so one small
adapter covers them. The AI only proposes entries: the service checks every amount against the
user's own text and every name against the business's lists before showing anything.
"""

import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from app.core.config import Settings

logger = logging.getLogger(__name__)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


class AiUnavailableError(Exception):
    """No provider configured, or every provider failed."""


Accept = Callable[[dict[str, Any]], bool]


class Extractor(Protocol):
    @property
    def available(self) -> bool: ...

    def extract(
        self, system: str, user: str, accept: Accept | None = None
    ) -> tuple[str, dict[str, Any]]:
        """Returns (provider label, parsed JSON object). A reply that `accept` rejects (e.g. no
        usable entries) counts as a failure, so the next provider gets a turn."""
        ...


@dataclass(frozen=True, slots=True)
class Provider:
    label: str  # e.g. "openrouter:meta-llama/llama-3.3-70b-instruct:free"
    url: str
    api_key: str
    model: str
    extra_headers: tuple[tuple[str, str], ...] = ()


def _json_object(text: str) -> dict[str, Any]:
    """The JSON object in a model's reply (some wrap it in ``` fences or add a sentence)."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the reply")
    value = json.loads(text[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("reply is not a JSON object")  # noqa: TRY004 - a bad reply, not a bug
    return value


class ProviderChain:
    def __init__(
        self,
        providers: list[Provider],
        timeout_seconds: float,
        total_seconds: float = 45.0,
        cooldown_seconds: float = 300.0,
    ) -> None:
        self.providers = providers
        self.timeout = timeout_seconds
        self.total = total_seconds  # the user is waiting: stop trying after this
        self.cooldown = cooldown_seconds
        # Models that ran out of quota (429) or were overloaded (503) sit out until this time.
        self._resting_until: dict[str, float] = {}

    @property
    def available(self) -> bool:
        return bool(self.providers)

    def extract(
        self, system: str, user: str, accept: Accept | None = None
    ) -> tuple[str, dict[str, Any]]:
        deadline = time.monotonic() + self.total
        for provider in self.providers:
            now = time.monotonic()
            if now >= deadline:
                break
            if self._resting_until.get(provider.label, 0.0) > now:
                continue
            try:
                reply = _json_object(self._call(provider, system, user))
            except (urllib.error.URLError, TimeoutError, ValueError, KeyError, IndexError) as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()  # an error response still holds the connection
                if getattr(exc, "code", None) in {429, 503}:
                    self._resting_until[provider.label] = time.monotonic() + self.cooldown
                # Model and status only: replies can echo the user's finance notes.
                logger.warning(
                    "ai provider failed",
                    extra={"provider": provider.label, "status": getattr(exc, "code", None)},
                )
                continue
            if accept is None or accept(reply):
                return provider.label, reply
            logger.info("ai reply not usable, trying next", extra={"provider": provider.label})
        raise AiUnavailableError

    def _call(self, provider: Provider, system: str, user: str) -> str:
        body = json.dumps(
            {
                "model": provider.model,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            }
        ).encode()
        headers = {
            "Authorization": f"Bearer {provider.api_key}",
            "Content-Type": "application/json",
            # Some providers sit behind Cloudflare, which blocks the default Python user agent.
            "User-Agent": "ProfitPal/1.0 (+https://profitpal.app)",
            **dict(provider.extra_headers),
        }
        # Fixed https URLs from this module, so S310 (file: scheme) can't apply.
        request = urllib.request.Request(provider.url, data=body, headers=headers, method="POST")  # noqa: S310
        with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310
            reply = json.loads(response.read())
        content: str = reply["choices"][0]["message"]["content"]
        return content


def build_extractor(settings: Settings) -> ProviderChain:
    """Providers in AI_PROVIDER_ORDER; each needs its key, and contributes its models in order."""
    openrouter_headers = (("HTTP-Referer", "https://profitpal.app"), ("X-Title", "Profit Pal"))
    sources = {
        "openrouter": (
            settings.ai_openrouter_api_key,
            OPENROUTER_URL,
            settings.ai_openrouter_models,
            openrouter_headers,
        ),
        "gemini": (settings.ai_gemini_api_key, GEMINI_URL, settings.ai_gemini_models, ()),
        "groq": (settings.ai_groq_api_key, GROQ_URL, settings.ai_groq_models, ()),
    }
    providers: list[Provider] = []
    for name in settings.ai_provider_order:
        key, url, models, headers = sources[name]
        if key is not None:
            secret = key.get_secret_value()
            providers += [
                Provider(f"{name}:{model}", url, secret, model, headers) for model in models
            ]
    return ProviderChain(
        providers,
        settings.ai_timeout_seconds,
        settings.ai_total_seconds,
        settings.ai_cooldown_seconds,
    )
