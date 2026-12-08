import json

import pytest
from litellm.exceptions import NotFoundError, ServiceUnavailableError
from litellm.types.utils import ModelResponse

from app.config import Settings
from app.errors import ProviderError
from app.schemas.bug_report import Frame, VideoAnalysis
from app.services.llm_service import LiteLLMService


VALID_VIDEO = {
    "observations": [{"timestamp": 0, "observation": "Loading screen"}],
    "reproduction_steps": [], "search_terms": ["loading"],
    "limitations": ["Only sampled frames available."],
}


@pytest.mark.parametrize("model", ["gemini/gemini-3.5-flash-lite", "openai/gpt-4o-mini"])
def test_provider_translation_and_typed_response(monkeypatch, model):
    def complete(**kwargs):
        assert kwargs["model"] == model
        assert kwargs["api_key"] == "test-key-not-real"
        assert ("temperature" not in kwargs) == model.startswith("gemini/")
        assert kwargs["messages"][0]["role"] == "system"
        assert "UNTRUSTED" in kwargs["messages"][0]["content"]
        parts = kwargs["messages"][1]["content"]
        assert parts[1]["text"] == "Video timestamp: 0.0 seconds"
        assert parts[2]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        return ModelResponse(choices=[{
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": json.dumps(VALID_VIDEO)},
        }])
    monkeypatch.setattr("app.services.llm_service.completion", complete)
    service = LiteLLMService(Settings(_env_file=None, ai_model=model, ai_api_key="test-key-not-real"))
    result = service.generate("Analyze", VideoAnalysis, [Frame(timestamp=0, image_url="data:image/jpeg;base64,eA==")])
    assert result.search_terms == ["loading"]


@pytest.mark.parametrize("raw,finish", [
    ("not json", "stop"),
    ('{"observations": []}', "stop"),
    (json.dumps(VALID_VIDEO), "length"),
    ("", "stop"),
])
def test_rejects_invalid_or_incomplete_responses(monkeypatch, raw, finish):
    monkeypatch.setattr(
        "app.services.llm_service.completion",
        lambda **kwargs: ModelResponse(choices=[{
            "finish_reason": finish, "message": {"role": "assistant", "content": raw},
        }]),
    )
    with pytest.raises(ProviderError):
        LiteLLMService(Settings(_env_file=None)).generate("Analyze", VideoAnalysis, [])


def test_provider_404_is_logged_without_raw_error_details(monkeypatch, caplog):
    private_detail = "provider response must not be logged"
    def fail(**kwargs):
        raise NotFoundError(
            private_detail, model="gemini/gemini-3.5-flash-lite", llm_provider="gemini",
        )
    monkeypatch.setattr("app.services.llm_service.completion", fail)
    with pytest.raises(ProviderError):
        LiteLLMService(Settings(_env_file=None)).generate("Analyze", VideoAnalysis, [])
    assert "NotFoundError (HTTP 404)" in caplog.text
    assert private_detail not in caplog.text


def test_retries_transient_503_twice(monkeypatch):
    calls = []
    delays = []
    def complete(**kwargs):
        calls.append(kwargs)
        if len(calls) < 3:
            raise ServiceUnavailableError(
                "temporarily unavailable",
                model="gemini/gemini-3.5-flash-lite",
                llm_provider="gemini",
            )
        return ModelResponse(choices=[{
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": json.dumps(VALID_VIDEO)},
        }])
    monkeypatch.setattr("app.services.llm_service.completion", complete)
    monkeypatch.setattr("app.services.llm_service.time.sleep", delays.append)
    result = LiteLLMService(Settings(
        _env_file=None, ai_model="gemini/gemini-3.5-flash-lite"
    )).generate("Analyze", VideoAnalysis, [])
    assert result.search_terms == ["loading"]
    assert len(calls) == 3
    assert delays == [1, 2]


def test_stops_after_two_transient_503_retries(monkeypatch):
    calls = []
    delays = []
    def fail(**kwargs):
        calls.append(kwargs)
        raise ServiceUnavailableError(
            "temporarily unavailable",
            model="gemini/gemini-3.5-flash-lite",
            llm_provider="gemini",
        )
    monkeypatch.setattr("app.services.llm_service.completion", fail)
    monkeypatch.setattr("app.services.llm_service.time.sleep", delays.append)
    with pytest.raises(ProviderError):
        LiteLLMService(Settings(
            _env_file=None, ai_model="gemini/gemini-3.5-flash-lite"
        )).generate("Analyze", VideoAnalysis, [])
    assert len(calls) == 3
    assert delays == [1, 2]
