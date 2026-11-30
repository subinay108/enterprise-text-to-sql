"""
LLM integration: a thin wrapper around an OpenAI-compatible chat API.

The service knows nothing about SQL or workflows. It sends messages,
returns text, and translates provider errors into two categories the
caller can act on:

    LLMTransientError  -> worth retrying (rate limit, timeout, 5xx)
    LLMRequestError    -> retrying won't help (bad key, unknown model)

SDK-level retries are disabled: the workflow executor owns retries, so
they show up in job progress instead of happening invisibly.
"""

import logging
from dataclasses import dataclass
from functools import lru_cache

import openai
from openai import OpenAI

from app.core.config import get_settings

logger = logging.getLogger(__name__)


class LLMError(Exception):
    pass


class LLMTransientError(LLMError):
    pass


class LLMRequestError(LLMError):
    pass


class LLMConfigurationError(LLMRequestError):
    pass


@dataclass(frozen=True)
class LLMResponse:
    content: str
    model: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    @property
    def total_tokens(self) -> int | None:
        if self.prompt_tokens is None or self.completion_tokens is None:
            return None
        return self.prompt_tokens + self.completion_tokens


type Message = dict[str, str]


class LLMService:
    def __init__(self, client: OpenAI, model: str):
        self.client = client
        self.model = model

    def complete(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.0,
    ) -> LLMResponse:
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=temperature,
            )

        except (
            openai.APIConnectionError,  # includes APITimeoutError
            openai.RateLimitError,
            openai.InternalServerError,
        ) as exc:
            raise LLMTransientError(f"{type(exc).__name__}: {exc}") from exc

        except openai.APIStatusError as exc:
            # 408/409 and unknown 5xx are worth another try; other 4xx
            # (bad key, unknown model, invalid request) are not.
            if exc.status_code in (408, 409) or exc.status_code >= 500:
                raise LLMTransientError(f"HTTP {exc.status_code}: {exc}") from exc
            raise LLMRequestError(f"HTTP {exc.status_code}: {exc}") from exc

        if not response.choices:
            raise LLMTransientError("LLM returned no choices")

        content = response.choices[0].message.content

        if not content or not content.strip():
            # Free-tier models occasionally return empty completions
            raise LLMTransientError("LLM returned an empty response")

        usage = response.usage

        return LLMResponse(
            content=content,
            model=response.model or self.model,
            prompt_tokens=usage.prompt_tokens if usage else None,
            completion_tokens=usage.completion_tokens if usage else None,
        )


@lru_cache
def get_llm_service() -> LLMService:
    settings = get_settings()

    if not settings.llm_api_key:
        raise LLMConfigurationError("TOKENHARBOR_API_KEY is not set")

    client = OpenAI(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        timeout=settings.llm_timeout_seconds,
        max_retries=0,
    )

    return LLMService(client, settings.llm_model)
