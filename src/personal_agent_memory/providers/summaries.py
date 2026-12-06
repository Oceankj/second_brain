from __future__ import annotations

import asyncio
import json
import math
import urllib.error
import urllib.request
from typing import Protocol

from personal_agent_memory.providers.usage import observe_usage, track_usage


class SummaryProvider(Protocol):
    async def summarize(self, *, system_prompt: str, user_prompt: str) -> str:
        """Return a generated summary for the supplied prompts."""


class CloudflareSummaryProvider:
    """Summary provider backed by Cloudflare Workers AI text generation."""

    def __init__(
        self,
        *,
        account_id: str,
        api_token: str,
        model: str = "@cf/meta/llama-3.1-8b-instruct-fp8",
        base_url: str = "https://api.cloudflare.com/client/v4",
        timeout_seconds: float = 60.0,
        max_tokens: int = 1200,
        temperature: float = 0.2,
    ) -> None:
        if not account_id:
            raise ValueError("account_id is required for CloudflareSummaryProvider")
        if not api_token:
            raise ValueError("api_token is required for CloudflareSummaryProvider")
        if not model:
            raise ValueError("model is required for CloudflareSummaryProvider")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        if not 0 <= temperature <= 5:
            raise ValueError("temperature must be between 0 and 5")

        self.account_id = account_id
        self.api_token = api_token
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_tokens = max_tokens
        self.temperature = temperature

    async def summarize(self, *, system_prompt: str, user_prompt: str) -> str:
        return await asyncio.to_thread(
            self._summarize_sync,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )

    @track_usage(provider="cloudflare", operation="summary")
    def _summarize_sync(self, *, system_prompt: str, user_prompt: str) -> str:
        payload: dict[str, object] = {
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
        }

        request = urllib.request.Request(
            f"{self.base_url}/accounts/{self.account_id}/ai/run/{self.model}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                body = json.loads(response.read().decode("utf-8"))
                observe_usage(body)
        except urllib.error.HTTPError as exc:
            error_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Cloudflare summary request failed with HTTP {exc.code}: {error_body}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Cloudflare summary request failed: {exc.reason}") from exc

        if isinstance(body, dict) and body.get("success") is False:
            errors = body.get("errors")
            raise RuntimeError(f"Cloudflare summary request failed: {errors}")

        try:
            result = body.get("result", body)
            summary = result["response"]
        except (AttributeError, KeyError, TypeError) as exc:
            raise RuntimeError("Cloudflare summary response did not contain text") from exc

        if not isinstance(summary, str) or not summary.strip():
            raise RuntimeError("Cloudflare summary response had an invalid text shape")

        return summary.strip()


class GroqSummaryProvider:
    """Generate the JSON objects expected by candidate review and diary preparation."""

    def __init__(
        self, *, api_key: str, model: str, timeout_seconds: float, max_tokens: int
    ) -> None:
        if not api_key.strip():
            raise ValueError("api_key is required for GroqSummaryProvider")
        if not model.strip():
            raise ValueError("groq summary model is required")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("groq summary timeout_seconds must be positive and finite")
        if max_tokens <= 0:
            raise ValueError("groq summary max_tokens must be positive")
        self.api_key = api_key.strip()
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.max_tokens = max_tokens

    async def summarize(self, *, system_prompt: str, user_prompt: str) -> str:
        return await asyncio.to_thread(
            self._summarize_sync, system_prompt=system_prompt, user_prompt=user_prompt
        )

    @track_usage(provider="groq", operation="summary")
    def _summarize_sync(self, *, system_prompt: str, user_prompt: str) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_completion_tokens": self.max_tokens,
            "response_format": {"type": "json_object"},
        }
        request = urllib.request.Request(
            "https://api.groq.com/openai/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "second-brain-groq-adapter/1.0",
            },
            method="POST",
        )
        request.add_unredirected_header("Authorization", f"Bearer {self.api_key}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                body = json.load(response)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise RuntimeError(f"Groq summary request failed with HTTP {exc.code}") from None
        except (OSError, ValueError):
            raise RuntimeError("Groq summary request failed or returned invalid JSON") from None
        observe_usage(body)
        try:
            choice = body["choices"][0]
            if choice["finish_reason"] != "stop":
                raise RuntimeError("Groq summary did not finish normally")
            content = choice["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise RuntimeError("Groq summary response did not contain text") from None
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("Groq summary response contained empty or invalid text")
        return content.strip()
