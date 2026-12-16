import asyncio
import io
import json
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from personal_agent_memory.config.loader import load_summary_settings
from personal_agent_memory.config.models import Settings
from personal_agent_memory.providers import summaries
from personal_agent_memory.providers.summaries import CloudflareSummaryProvider, SummaryRateLimited
from personal_agent_memory.providers.usage import ledger
from personal_agent_memory.server.application import build_summary_provider

TEST_DATABASE_URL = "postgresql://localhost/test"


def test_cloudflare_summary_provider_posts_messages_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class Response:
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(
                {
                    "success": True,
                    "result": {"response": "Daily diary summary."},
                    "errors": [],
                    "messages": [],
                }
            ).encode("utf-8")

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> Response:
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["headers"] = dict(request.header_items())
        captured["payload"] = json.loads((request.data or b"").decode("utf-8"))
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    provider = CloudflareSummaryProvider(
        account_id="account-123",
        api_token="secret-token",
        model="@cf/meta/llama-3.1-8b-instruct-fp8",
        base_url="https://cloudflare.example.test/client/v4",
        timeout_seconds=4,
        max_tokens=900,
        temperature=0.1,
    )

    summary = asyncio.run(
        provider.summarize(
            system_prompt="Write a diary.",
            user_prompt="Summarize this day.",
        )
    )

    assert summary == "Daily diary summary."
    assert captured["url"] == (
        "https://cloudflare.example.test/client/v4/accounts/account-123"
        "/ai/run/@cf/meta/llama-3.1-8b-instruct-fp8"
    )
    assert captured["timeout"] == 4
    assert captured["payload"] == {
        "messages": [
            {"role": "system", "content": "Write a diary."},
            {"role": "user", "content": "Summarize this day."},
        ],
        "max_tokens": 900,
        "temperature": 0.1,
    }
    assert captured["headers"] == {
        "Authorization": "Bearer secret-token",
        "Content-type": "application/json",
    }


def test_groq_summary_provider_uses_config_and_records_usage(monkeypatch):
    monkeypatch.setenv("MEMORY_SUMMARY_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    summary_settings = load_summary_settings(
        {
            "summary": {
                "provider": "cloudflare",
                "groq": {"max_tokens": 2000, "timeout_seconds": 4},
            }
        }
    )
    settings = Settings(database_url=TEST_DATABASE_URL, **summary_settings)
    response_body = {
        "choices": [{"finish_reason": "stop", "message": {"content": '{"summary":"完成"}'}}],
        "usage": {"prompt_tokens": 21, "completion_tokens": 8, "total_tokens": 29},
    }

    def fake_urlopen(request, *, timeout):
        assert request.full_url == "https://api.groq.com/openai/v1/chat/completions"
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer test-key"
        assert request.get_header("User-agent") == "second-brain-groq-adapter/1.0"
        assert timeout == 4
        assert json.loads(request.data) == {
            "model": "openai/gpt-oss-120b",
            "messages": [
                {"role": "system", "content": "Return a JSON object."},
                {"role": "user", "content": "請摘要今天的成果。"},
            ],
            "max_completion_tokens": 2000,
            "response_format": {"type": "json_object"},
        }
        return io.BytesIO(json.dumps(response_body).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = build_summary_provider(settings)
    result = asyncio.run(
        provider.summarize(system_prompt="Return a JSON object.", user_prompt="請摘要今天的成果。")
    )
    assert json.loads(result) == {"summary": "完成"}
    with ledger() as conn:
        assert conn.execute(
            "select provider, status, input_tokens, output_tokens, total_tokens from model_calls"
        ).fetchall() == [("groq", "succeeded", 21, 8, 29)]


@pytest.mark.parametrize("status_code", [400, 401, 429, 503])
def test_groq_http_errors_only_expose_status(monkeypatch, status_code):
    def fake_urlopen(request, *, timeout):
        raise urllib.error.HTTPError(
            request.full_url, status_code, "private detail", {"retry-after": "3600"},
            io.BytesIO(b"private payload")
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    settings = Settings(
        database_url=TEST_DATABASE_URL, summary_provider="groq", groq_summary_api_key="key"
    )
    provider = build_summary_provider(settings)
    error_message = f"^Groq summary request failed with HTTP {status_code}$"
    with pytest.raises(RuntimeError, match=error_message):
        asyncio.run(provider.summarize(system_prompt="Return JSON.", user_prompt="A private note."))


@pytest.mark.parametrize(("retry_after", "expected_delay"), [("17", 17), ("invalid", 10)])
def test_groq_waits_and_retries_same_request(monkeypatch, retry_after, expected_delay):
    now = 100
    requests = []
    response = {"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}

    async def sleep(delay):
        nonlocal now
        assert delay == expected_delay
        now += delay

    def fake_urlopen(request, *, timeout):
        requests.append((now, request.data))
        if len(requests) == 1:
            raise urllib.error.HTTPError(
                request.full_url, 429, "", {"retry-after": retry_after}, io.BytesIO(b"{}")
            )
        return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(summaries, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = summaries.GroqSummaryProvider(
        api_key="test-key", model="test-model", timeout_seconds=4, max_tokens=100
    )
    result = asyncio.run(provider.summarize(system_prompt="Return JSON.", user_prompt="Summarize."))
    assert result == "{}"
    assert requests == [(100, requests[0][1]), (100 + expected_delay, requests[0][1])]
    with ledger() as conn:
        assert conn.execute("select status from model_calls order by started_at").fetchall() == [
            ("failed",), ("succeeded",)
        ]


def test_groq_long_cooldown_blocks_other_requests_until_reset(monkeypatch):
    now = 100
    attempts = []

    def fake_urlopen(request, *, timeout):
        attempts.append(now)
        if len(attempts) == 1:
            raise urllib.error.HTTPError(
                request.full_url, 429, "", {"retry-after": "600"}, io.BytesIO(b"{}")
            )
        return io.BytesIO(b'{"choices":[{"finish_reason":"stop","message":{"content":"{}"}}]}')

    monkeypatch.setattr(summaries, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = summaries.GroqSummaryProvider(
        api_key="test-key", model="test-model", timeout_seconds=4, max_tokens=100
    )

    async def exercise():
        nonlocal now
        for timestamp, remaining in [(100, 600), (200, 500)]:
            now = timestamp
            with pytest.raises(SummaryRateLimited) as error:
                await provider.summarize(system_prompt="Return JSON.", user_prompt="Summarize.")
            assert error.value.retry_after_seconds == remaining
        now = 700
        result = await provider.summarize(system_prompt="Return JSON.", user_prompt="Summarize.")
        assert result == "{}"

    asyncio.run(exercise())
    assert attempts == [100, 700]
