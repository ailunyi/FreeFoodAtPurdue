"""OpenAI client shared by the API and all pollers.

Every model call in the backend goes through `LLM`, so switching providers or
models only touches this file (and the environment).
"""

import logging
import os
from typing import Optional, Sequence

import openai

log = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-5.4-mini"
DEFAULT_EMBED_MODEL = "text-embedding-3-small"


class LLMQuotaError(Exception):
    """Raised when the provider rejects a call for rate limits, quota, or billing."""


def is_quota_error(e: Exception) -> bool:
    """True when the exception looks like a rate-limit / quota / billing-cap error."""
    if isinstance(e, openai.RateLimitError):
        return True
    s = str(e).lower()
    return "429" in s or "quota" in s or "spending cap" in s or "resource_exhausted" in s


class LLM:
    """Text generation (optionally with images and chat history) and embeddings."""

    def __init__(self, api_key: str, model: Optional[str] = None, embed_model: Optional[str] = None) -> None:
        self._client = openai.OpenAI(api_key=api_key, timeout=60.0, max_retries=2)
        # Read the environment here rather than at import time: callers load
        # .env after importing this module.
        self.model = model or os.getenv("OPENAI_MODEL") or DEFAULT_MODEL
        self.embed_model = embed_model or os.getenv("OPENAI_EMBED_MODEL") or DEFAULT_EMBED_MODEL

    def generate(
        self,
        prompt: str,
        images: Sequence[tuple[str, str]] = (),
        history: Sequence[dict] = (),
    ) -> str:
        """Return the model's reply to `prompt`, stripped.

        images:  (mime_type, base64_data) pairs sent alongside the prompt.
        history: earlier turns as {"role": "user" | "assistant", "content": str}.
        """
        if images:
            content: object = [{"type": "text", "text": prompt}] + [
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}
                for mime, data in images
            ]
        else:
            content = prompt
        resp = self._client.chat.completions.create(
            model=self.model,
            messages=[*history, {"role": "user", "content": content}],
        )
        return (resp.choices[0].message.content or "").strip()

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed each text; returns one vector per input, in order."""
        resp = self._client.embeddings.create(model=self.embed_model, input=list(texts))
        return [d.embedding for d in sorted(resp.data, key=lambda d: d.index)]


def from_env() -> Optional[LLM]:
    """An `LLM` built from OPENAI_API_KEY, or None when the key is unset."""
    key = os.getenv("OPENAI_API_KEY", "").strip()
    return LLM(key) if key else None
