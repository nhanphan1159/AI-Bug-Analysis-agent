import json
import logging
import time
from typing import Protocol, TypeVar

from litellm import completion
from litellm.exceptions import (
    APIConnectionError, APIError, AuthenticationError, BadRequestError,
    NotFoundError, RateLimitError, ServiceUnavailableError, Timeout,
)
from litellm.types.utils import Choices, ModelResponse
from pydantic import BaseModel, ValidationError

from app.agents.prompts import SYSTEM_PROMPT
from app.config import Settings
from app.errors import ProviderError
from app.schemas.bug_report import Frame


T = TypeVar("T", bound=BaseModel)
logger = logging.getLogger(__name__)


class AnalysisLLM(Protocol):
    def generate(
        self, prompt: str, output_schema: type[T], frames: list[Frame]
    ) -> T: ...


class LiteLLMService:
    """Translate provider-independent requests into OpenAI/Gemini calls."""

    def __init__(self, config: Settings):
        self.config = config

    def generate(
        self, prompt: str, output_schema: type[T], frames: list[Frame]
    ) -> T:
        content: list[dict[str, object]] = [{
            "type": "text",
            "text": prompt + "\nOutput JSON schema:\n" + json.dumps(output_schema.model_json_schema()),
        }]
        for frame in frames:
            content.extend([
                {"type": "text", "text": f"Video timestamp: {frame.timestamp} seconds"},
                {"type": "image_url", "image_url": {"url": frame.image_url}},
            ])
        try:
            kwargs = {
                "model": self.config.ai_model,
                "api_key": self.config.ai_api_key.get_secret_value() or None,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": content},
                ],
                "response_format": {"type": "json_object"},
                "timeout": self.config.llm_timeout,
                "max_tokens": 8000,
                "num_retries": 0,
                "stream": False,
            }
            if self.config.ai_model != "gemini/gemini-3.5-flash-lite":
                kwargs["temperature"] = 0.1
            for attempt in range(3):
                try:
                    response = completion(**kwargs)
                    break
                except ServiceUnavailableError:
                    if attempt == 2:
                        raise
                    time.sleep(2 ** attempt)
        except (
            APIError, APIConnectionError, AuthenticationError, BadRequestError,
            NotFoundError, RateLimitError, ServiceUnavailableError, Timeout,
        ) as exc:
            status_code = getattr(exc, "status_code", None)
            logger.warning(
                "LLM provider request failed: %s (HTTP %s)",
                type(exc).__name__,
                status_code if status_code is not None else "unknown",
            )
            raise ProviderError("LLM request failed; check model, credentials, quota and connectivity") from exc
        if not isinstance(response, ModelResponse) or not response.choices:
            raise ProviderError("LLM returned no response")
        choice = response.choices[0]
        if not isinstance(choice, Choices) or choice.finish_reason != "stop":
            raise ProviderError("LLM response was incomplete or blocked")
        raw = choice.message.content
        if not isinstance(raw, str) or not raw.strip():
            raise ProviderError("LLM returned an empty response")
        try:
            return output_schema.model_validate_json(raw)
        except ValidationError as exc:
            logger.warning(
                "LLM response failed %s validation: %s",
                output_schema.__name__,
                exc.errors(include_url=False),
            )
            raise ProviderError("LLM response did not match the required JSON schema") from exc
