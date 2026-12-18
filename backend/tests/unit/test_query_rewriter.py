"""Query rewriting for follow-ups, with a fake LLM client (no network)."""
import asyncio
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.rag.query_rewriter import QueryRewriter, _clean, needs_rewrite

HISTORY = [
    {"role": "user", "content": "What does comprehensive motor insurance cover?"},
    {"role": "assistant", "content": "It covers own damage, theft and fire."},
]


class FakeClient:
    """Records calls and returns a canned completion (or raises / hangs)."""

    def __init__(self, reply="What does third-party motor insurance cover?", error=None, delay=0.0):
        self.calls = []
        self._reply, self._error, self._delay = reply, error, delay
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error:
            raise self._error
        message = SimpleNamespace(content=self._reply)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _rewriter(client):
    return QueryRewriter(client_provider=lambda: client)


def _run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ #
# needs_rewrite heuristic
# ------------------------------------------------------------------ #
@pytest.mark.parametrize("message", [
    "and for third party?",
    "What about theft?",
    "how much is it",
    "Does that include fire cover?",
    "Why?",
])
def test_follow_ups_need_rewriting(message):
    assert needs_rewrite(message) is True


@pytest.mark.parametrize("message", [
    "What documents are required to file a motor insurance claim?",
    "Explain the difference between term life and whole life insurance",
])
def test_standalone_questions_do_not(message):
    assert needs_rewrite(message) is False


def test_empty_message_does_not_need_rewriting():
    assert needs_rewrite("   ") is False


# ------------------------------------------------------------------ #
# rewrite()
# ------------------------------------------------------------------ #
def test_no_history_means_no_llm_call():
    client = FakeClient()
    assert _run(_rewriter(client).rewrite("and for third party?", [])) == "and for third party?"
    assert client.calls == []


def test_standalone_question_skips_the_llm():
    client = FakeClient()
    question = "What documents are required to file a motor insurance claim?"
    assert _run(_rewriter(client).rewrite(question, HISTORY)) == question
    assert client.calls == []


def test_follow_up_is_rewritten_using_history():
    client = FakeClient()

    result = _run(_rewriter(client).rewrite("and for third party?", HISTORY))

    assert result == "What does third-party motor insurance cover?"
    assert len(client.calls) == 1
    prompt = client.calls[0]["messages"][1]["content"]
    assert "comprehensive motor insurance" in prompt
    assert "Latest message: and for third party?" in prompt
    assert client.calls[0]["temperature"] == 0


def test_llm_error_falls_back_to_previous_user_message_plus_follow_up():
    client = FakeClient(error=RuntimeError("boom"))

    result = _run(_rewriter(client).rewrite("and for third party?", HISTORY))

    assert result == "What does comprehensive motor insurance cover? and for third party?"


def test_timeout_falls_back(monkeypatch):
    monkeypatch.setattr(settings, "rewrite_timeout", 0.05)
    client = FakeClient(delay=1.0)

    result = _run(_rewriter(client).rewrite("and for third party?", HISTORY))

    assert "and for third party?" in result
    assert "comprehensive motor insurance" in result


def test_missing_client_falls_back():
    result = _run(_rewriter(None).rewrite("what about theft?", HISTORY))
    assert result.endswith("what about theft?")


def test_empty_llm_output_falls_back():
    result = _run(_rewriter(FakeClient(reply="  ")).rewrite("what about theft?", HISTORY))
    assert result.endswith("what about theft?")
    assert "comprehensive" in result


def test_disabled_setting_returns_message_untouched(monkeypatch):
    monkeypatch.setattr(settings, "query_rewrite_enabled", False)
    client = FakeClient()
    assert _run(_rewriter(client).rewrite("and for third party?", HISTORY)) == "and for third party?"
    assert client.calls == []


def test_rewrite_model_defaults_to_first_fallback_and_is_overridable(monkeypatch):
    monkeypatch.setattr(settings, "rewrite_model", None)
    monkeypatch.setattr(settings, "llm_fallback_models", ["small-model", "other"])
    assert QueryRewriter._model() == "small-model"

    monkeypatch.setattr(settings, "rewrite_model", "custom")
    assert QueryRewriter._model() == "custom"


# ------------------------------------------------------------------ #
# Output cleaning
# ------------------------------------------------------------------ #
@pytest.mark.parametrize("raw, expected", [
    ('"What is a deductible?"', "What is a deductible?"),
    ("Query: What is a deductible?", "What is a deductible?"),
    ("What is a deductible?\nExtra explanation line", "What is a deductible?"),
    ("", ""),
])
def test_clean_normalizes_model_output(raw, expected):
    assert _clean(raw) == expected


def test_clean_caps_length():
    assert len(_clean("x" * 1000)) == 300
