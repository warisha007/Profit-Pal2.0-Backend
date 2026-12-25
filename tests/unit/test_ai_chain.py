"""The AI provider chain: fallback, quota cooldown, unusable replies and provider order."""

import urllib.error
from email.message import Message

import pytest

from app.modules.quick_entry.ai import AiUnavailableError, Provider, ProviderChain, build_extractor
from tests.conftest import SettingsFactory


def provider(label: str) -> Provider:
    return Provider(label, "https://example.invalid", "key", label)


class ScriptedChain(ProviderChain):
    """Answers from a script instead of the network: an exception, or the reply text."""

    def __init__(self, script: dict[str, Exception | str], **kwargs: float) -> None:
        super().__init__([provider(label) for label in script], 1, **kwargs)
        self.script = script
        self.calls: list[str] = []

    def _call(self, provider: Provider, system: str, user: str) -> str:
        self.calls.append(provider.label)
        outcome = self.script[provider.label]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.invalid", code, "error", Message(), None)


def test_next_model_answers_when_one_fails() -> None:
    chain = ScriptedChain({"a": http_error(500), "b": TimeoutError(), "c": 'ok: {"entries": []}'})
    assert chain.extract("system", "user") == ("c", {"entries": []})
    assert chain.calls == ["a", "b", "c"]


def test_out_of_quota_models_sit_out() -> None:
    chain = ScriptedChain({"a": http_error(429), "b": '{"entries": []}'}, cooldown_seconds=300)
    chain.extract("system", "user")
    chain.extract("system", "user")
    assert chain.calls == ["a", "b", "b"]  # "a" is skipped on the second request


def test_unusable_reply_lets_the_next_model_try() -> None:
    chain = ScriptedChain({"a": '{"entries": []}', "b": '{"entries": [1]}'})
    label, reply = chain.extract("system", "user", lambda reply: bool(reply["entries"]))
    assert (label, reply) == ("b", {"entries": [1]})


def test_all_failing_raises() -> None:
    with pytest.raises(AiUnavailableError):
        ScriptedChain({"a": http_error(503), "b": "no json here"}).extract("system", "user")


def test_order_and_keys_decide_the_chain(settings_factory: SettingsFactory) -> None:
    settings = settings_factory(
        ai_groq_api_key="g",
        ai_gemini_api_key="m",
        ai_provider_order=["gemini", "groq", "openrouter"],
        ai_gemini_models=["gem-1"],
        ai_groq_models=["groq-1", "groq-2"],
    )
    labels = [p.label for p in build_extractor(settings).providers]
    assert labels == ["gemini:gem-1", "groq:groq-1", "groq:groq-2"]  # no OpenRouter key: skipped
