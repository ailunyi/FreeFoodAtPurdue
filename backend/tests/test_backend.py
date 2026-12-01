"""Tests for backend.py: LLM response parsing and message handling."""

import pytest


@pytest.fixture(scope="module")
def backend_module(scratch_dbs):
    import backend
    return backend


class FakeLLM:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def generate(self, prompt, images=(), history=()):
        self.calls.append({"prompt": prompt, "images": list(images), "history": list(history)})
        return self.reply


class QuotaLLM:
    def generate(self, prompt, images=(), history=()):
        raise RuntimeError("429 You exceeded your current quota")


def test_parse_llm_response_plain_json(backend_module):
    parsed = backend_module._parse_llm_response('{"name": "Pizza", "confidence": 0.8}')
    assert parsed["name"] == "Pizza"


def test_parse_llm_response_strips_markdown_fences(backend_module):
    raw = '```json\n{"name": "Pizza", "confidence": 0.8}\n```'
    parsed = backend_module._parse_llm_response(raw)
    assert parsed["name"] == "Pizza"


def test_parse_llm_response_rejects_low_confidence(backend_module):
    assert backend_module._parse_llm_response('{"name": "Pizza", "confidence": 0.3}') is None


def test_parse_llm_response_rejects_invalid_json(backend_module):
    assert backend_module._parse_llm_response("not json at all") is None


def test_parse_message_keeps_history_slim(backend_module):
    model = FakeLLM('{"name": "Pizza", "building": "WALC", "confidence": 0.9}')
    history = []
    message = {"text": "free pizza in WALC", "name": "Alan", "attachments": []}

    raw, event = backend_module.parse_message(model, message, history)

    assert event and event["name"] == "Pizza"
    # The live call included the extraction prompt...
    assert "food event extractor" in model.calls[0]["prompt"]
    # ...but the stored history contains only the plain message text.
    assert history[0] == {"role": "user", "content": "[From: Alan]\nfree pizza in WALC"}
    assert history[1]["role"] == "assistant"
    assert "food event extractor" not in str(history)


def test_parse_message_history_window_capped_at_ten(backend_module):
    model = FakeLLM('{"name": "Pizza", "confidence": 0.9}')
    history = []
    for i in range(8):
        message = {"text": f"message {i}", "name": "Alan", "attachments": []}
        backend_module.parse_message(model, message, history)
    assert len(history) == 10


def test_parse_message_raises_on_quota_error(backend_module):
    from llm import LLMQuotaError

    message = {"text": "free pizza", "name": "Alan", "attachments": []}
    with pytest.raises(LLMQuotaError):
        backend_module.parse_message(QuotaLLM(), message, [])


def test_parse_message_skips_empty_messages(backend_module):
    model = FakeLLM("null")
    raw, event = backend_module.parse_message(model, {"text": "", "attachments": []}, [])
    assert raw is None and event is None
    assert model.calls == []


def test_is_quota_error_detection():
    from llm import is_quota_error

    assert is_quota_error(RuntimeError("429 too many requests"))
    assert is_quota_error(RuntimeError("You exceeded your current quota"))
    assert is_quota_error(RuntimeError("Spending cap reached"))
    assert not is_quota_error(RuntimeError("connection reset by peer"))


def test_parse_message_passes_history_to_next_call(backend_module):
    model = FakeLLM('{"name": "Pizza", "confidence": 0.9}')
    history = []
    backend_module.parse_message(model, {"text": "first", "name": "A", "attachments": []}, history)
    backend_module.parse_message(model, {"text": "second", "name": "A", "attachments": []}, history)
    assert [h["content"] for h in model.calls[1]["history"]][0] == "[From: A]\nfirst"


def test_is_quota_error_recognizes_openai_rate_limit():
    import httpx
    import openai
    from llm import is_quota_error

    resp = httpx.Response(429, request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"))
    assert is_quota_error(openai.RateLimitError("Rate limit reached", response=resp, body=None))
