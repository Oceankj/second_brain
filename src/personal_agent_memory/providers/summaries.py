from __future__ import annotations

import asyncio
import http.client
import json
import logging
import math
import re
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Protocol

from personal_agent_memory.providers.usage import (
    current_usage_run_id,
    observe_usage,
    track_usage,
    usage_stage,
)

_LOGGER = logging.getLogger(__name__)
_GROQ_ERROR_CODES = {
    "capacity_exceeded",
    "context_length_exceeded",
    "invalid_api_key",
    "json_validate_failed",
    "model_decommissioned",
    "model_not_found",
    "rate_limit_exceeded",
}


class SummaryProviderError(RuntimeError):
    def __init__(self, message: str, *, provider: str, model: str, kind: str, **details):
        super().__init__(message)
        self.diagnostic = {"provider": provider, "model": model, "kind": kind, **details}


@contextmanager
def summary_stage(stage: str, failures: list[dict], *, day: str | None = None):
    """Record only diagnostic fields, even when the provider echoes the prompt in an error."""
    with usage_stage(stage):
        try:
            yield
        except (RuntimeError, OSError) as exc:
            if isinstance(exc, SummaryProviderError):
                diagnostic = exc.diagnostic
            else:
                diagnostic = {
                    "kind": "timeout" if isinstance(exc, TimeoutError) else "provider_error"
                }
            failure = {"stage": stage, **diagnostic}
            if day is not None:
                failure["date"] = day
            failures.append(failure)
            _LOGGER.warning(
                "Summary provider failure %s",
                json.dumps({"usage_run_id": current_usage_run_id(), **failure}, sort_keys=True),
            )
            raise


def _groq_http_error_details(exc: urllib.error.HTTPError) -> dict:
    details = {"http_status": exc.code}
    request_id = exc.headers.get("x-request-id") if exc.headers else None
    if request_id and re.fullmatch(r"req_[A-Za-z0-9]{10,64}", request_id):
        details["provider_request_id"] = request_id
    try:
        with exc:
            body = json.loads(exc.read(8192))
        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        if isinstance(code, str) and code in _GROQ_ERROR_CODES:
            details["provider_code"] = code
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        # Unreadable error bodies must not hide the HTTP status we already received.
        pass
    return details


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

    def _error(self, kind: str, message: str, **details) -> SummaryProviderError:
        return SummaryProviderError(
            message, provider="groq", model=self.model, kind=kind, **details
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
            raise self._error(
                "http_error",
                f"Groq summary request failed with HTTP {exc.code}",
                **_groq_http_error_details(exc),
            ) from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise self._error("timeout", "Groq summary request timed out") from None
            raise self._error("connection_error", "Groq summary connection failed") from None
        except TimeoutError:
            raise self._error("timeout", "Groq summary request timed out") from None
        except (OSError, http.client.HTTPException):
            raise self._error("connection_error", "Groq summary connection failed") from None
        except (ValueError, RecursionError):
            raise self._error("invalid_response", "Groq summary returned invalid JSON") from None
        observe_usage(body)
        try:
            choice = body["choices"][0]
            finish_reason = choice["finish_reason"]
            if finish_reason != "stop":
                details = (
                    {"finish_reason": finish_reason}
                    if finish_reason in ("length", "content_filter", "tool_calls")
                    else {}
                )
                raise self._error(
                    "incomplete_response", "Groq summary did not finish normally", **details
                )
            content = choice["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise self._error(
                "invalid_response", "Groq summary response did not contain text"
            ) from None
        if not isinstance(content, str) or not content.strip():
            raise self._error(
                "invalid_response", "Groq summary response contained empty or invalid text"
            )
        return content.strip()
