"""The synchronous Anthropic client's wire behaviour (NEU-3017 §4).

Driven through the SDK with a mock `httpx2` transport (`anthropic_wire`), so the
assertions are on the requests the SDK actually built. **No test calls
Anthropic.** `anthropic_wire`'s docstring says which response shapes were
measured by the probe and which come from the documentation.
"""

import logging

import httpx2
import pytest

from tests.unit.llm.anthropic_wire import (
    ANSWER,
    MODEL,
    SECRET,
    Wire,
    error,
    message,
)
from tvbf.config import get_settings
from tvbf.llm.anthropic import AnthropicClient, read_message, to_params
from tvbf.llm.anthropic_batch import AnthropicBatchClient
from tvbf.llm.retry import RetryPolicy
from tvbf.llm.types import (
    LLMModelNotFound,
    LLMRequestFailed,
    LLMResponse,
    LLMResponseInvalid,
    Prompt,
)
from tvbf.rate_budget import Budget, RateLimiter, get_rate_limiter
from tvbf.recommendations import synchronous
from tvbf.recommendations.prompt import INSTRUCTION, OUTPUT_SCHEMA, parse_suggestions

PROMPT = Prompt(system=INSTRUCTION, user='{"liked": [["A Show", 2019, 100, 5.0]]}')
MESSAGES = "/v1/messages"
NO_WAIT = RetryPolicy(max_retries=2, initial_backoff=0, max_backoff=0, jitter=0)


class CountingLimiter:
    def __init__(self) -> None:
        self.acquired = 0

    async def acquire(self) -> None:
        self.acquired += 1


def _client(wire: Wire, **overrides) -> AnthropicClient:
    kwargs = {
        "api_key": "test-key",
        "model": MODEL,
        "output_schema": OUTPUT_SCHEMA,
        "effort": synchronous.CLAUDE_EFFORT,
        "rate_calls": 5,
        "rate_window": 1,
        "limiter": RateLimiter(100, 1),
        "policy": NO_WAIT,
        "http_client": wire.http_client(),
    }
    return AnthropicClient(**(kwargs | overrides))


def _ok() -> httpx2.Response:
    return httpx2.Response(200, json=message())


class TestTheRequest:
    async def test_it_sends_the_instruction_the_payload_the_schema_and_the_ceilings(self):
        wire = Wire({("POST", MESSAGES): _ok()})
        async with _client(wire) as client:
            await client.complete_json(PROMPT)

        [request] = wire.requests
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert request.headers["authorization"] == "Bearer test-key"
        assert wire.body() == {
            "model": MODEL,
            "max_tokens": 8192,
            "system": INSTRUCTION,
            "messages": [{"role": "user", "content": PROMPT.user}],
            "thinking": {"type": "adaptive"},
            "output_config": {
                "effort": "medium",
                "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
            },
        }

    def test_to_params_is_the_body_and_carries_nothing_else(self):
        params = to_params(MODEL, PROMPT, OUTPUT_SCHEMA, "medium")
        assert set(params) == {
            "model",
            "max_tokens",
            "system",
            "messages",
            "thinking",
            "output_config",
        }

    async def test_the_environments_base_url_is_never_read(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.example")
        wire = Wire({("POST", MESSAGES): _ok()})
        async with _client(wire) as client:
            await client.complete_json(PROMPT)
        assert wire.requests[0].url.host == "api.anthropic.com"

    def test_the_schemas_required_fields_are_the_ones_the_parser_reads(self):
        item = OUTPUT_SCHEMA["properties"]["recommendations"]["items"]
        example = {"recommendations": [{field: _filler(field) for field in item["required"]}]}
        suggestions, dropped = parse_suggestions(example)
        assert len(suggestions) == 1 and dropped == []

    def test_a_missing_key_refuses_to_build(self):
        with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
            _client(Wire(), api_key=None)


def _filler(field: str) -> object:
    return 2020 if field == "release_year" else "x"


class TestTheAnswer:
    async def test_the_text_block_is_read_and_thinking_is_skipped(self):
        wire = Wire({("POST", MESSAGES): _ok()})
        async with _client(wire) as client:
            response = await client.complete_json(PROMPT)
        assert response == LLMResponse(
            parsed=ANSWER, text=response.text, input_tokens=3133, output_tokens=3204
        )

    @pytest.mark.parametrize(
        ("body", "complaint"),
        [
            (message(stop_reason="max_tokens"), "stop_reason max_tokens"),
            (
                message(
                    stop_reason="refusal", stop_details={"type": "refusal", "category": "cyber"}
                ),
                "category cyber",
            ),
            (message(text=None), "no text"),
            (message(text="[1, 2]"), "not a JSON object"),
        ],
        ids=["cut-off", "refused", "no-text", "not-an-object"],
    )
    async def test_an_answer_that_cannot_be_believed_is_invalid(self, body, complaint):
        wire = Wire({("POST", MESSAGES): httpx2.Response(200, json=body)})
        async with _client(wire) as client:
            with pytest.raises(LLMResponseInvalid, match=complaint):
                await client.complete_json(PROMPT)
        assert len(wire.requests) == 1  # an answer that arrived is not asked for again

    async def test_a_2xx_the_sdk_cannot_read_is_invalid(self):
        wire = Wire({("POST", MESSAGES): httpx2.Response(200, text="not json")})
        async with _client(wire) as client:
            with pytest.raises(LLMResponseInvalid, match="not a message"):
                await client.complete_json(PROMPT)

    def test_read_message_refuses_what_is_not_a_message(self):
        with pytest.raises(LLMResponseInvalid):
            read_message({"stop_reason": "end_turn"})


class TestFailures:
    async def test_a_model_404_is_model_not_found(self):
        wire = Wire({("POST", MESSAGES): error(404, "not_found_error")})
        async with _client(wire) as client:
            with pytest.raises(LLMModelNotFound) as raised:
                await client.complete_json(PROMPT)
        assert raised.value.__cause__ is None and raised.value.__suppress_context__
        assert len(wire.requests) == 1

    async def test_a_500_is_retried_then_request_failed(self):
        wire = Wire({("POST", MESSAGES): error(500, "api_error")})
        async with _client(wire) as client:
            with pytest.raises(
                LLMRequestFailed, match=r"500 from the model provider \(api_error\)"
            ):
                await client.complete_json(PROMPT)
        assert len(wire.requests) == NO_WAIT.max_retries + 1

    async def test_a_400_is_not_retried(self):
        wire = Wire({("POST", MESSAGES): error(400, "invalid_request_error")})
        async with _client(wire) as client:
            with pytest.raises(LLMRequestFailed, match="invalid_request_error"):
                await client.complete_json(PROMPT)
        assert len(wire.requests) == 1

    async def test_an_overload_then_an_answer_succeeds(self):
        wire = Wire({("POST", MESSAGES): [error(529, "overloaded_error"), _ok()]})
        async with _client(wire) as client:
            assert (await client.complete_json(PROMPT)).parsed == ANSWER
        assert len(wire.requests) == 2

    async def test_a_connection_error_is_retried(self):
        def refused(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("refused", request=request)

        wire = Wire({("POST", MESSAGES): [refused, _ok()]})
        async with _client(wire) as client:
            assert (await client.complete_json(PROMPT)).parsed == ANSWER

    async def test_nothing_raised_or_logged_repeats_the_providers_message(self, caplog):
        wire = Wire({("POST", MESSAGES): error(503, "api_error")})
        with caplog.at_level(logging.INFO):
            async with _client(wire) as client:
                with pytest.raises(LLMRequestFailed) as raised:
                    await client.complete_json(PROMPT)
        assert SECRET not in str(raised.value)
        assert raised.value.__cause__ is None
        assert not [
            r for r in caplog.records if r.levelno >= logging.INFO and SECRET in r.getMessage()
        ]
        assert not [r for r in caplog.records if PROMPT.user in r.getMessage()]


class TestTheBudget:
    async def test_every_attempt_takes_the_limiter(self):
        limiter = CountingLimiter()
        wire = Wire({("POST", MESSAGES): [error(500, "api_error"), _ok()]})
        async with _client(wire, limiter=limiter) as client:
            await client.complete_json(PROMPT)
        assert limiter.acquired == 2

    async def test_an_unreachable_budget_is_request_failed(self):
        class Broken:
            async def acquire(self) -> None:
                raise RuntimeError("the database is down")

        wire = Wire({("POST", MESSAGES): _ok()})
        async with _client(wire, limiter=Broken()) as client:
            with pytest.raises(LLMRequestFailed, match="budget"):
                await client.complete_json(PROMPT)
        assert wire.requests == []

    async def test_both_clients_share_the_one_anthropic_limiter(self):
        built = {"limiter": None, "http_client": Wire().http_client()}
        chat = _client(Wire(), **built)
        batch = AnthropicBatchClient(
            api_key="test-key",
            model=MODEL,
            output_schema=OUTPUT_SCHEMA,
            effort="medium",
            rate_calls=5,
            rate_window=1,
            http_client=Wire().http_client(),
        )
        try:
            assert chat._limiter is batch._limiter
            assert chat._limiter is get_rate_limiter("anthropic", Budget(5, 1))
        finally:
            await chat.aclose()
            await batch.aclose()


class TestProviderChoice:
    @pytest.fixture
    def settings(self, monkeypatch):
        def build(**env: str):
            for name in (
                "RECOMMENDATION_PROVIDER",
                "ANTHROPIC_API_KEY",
                "DEEPINFRA_API_KEY",
                "ANTHROPIC_BATCH_SWEEP",
            ):
                monkeypatch.delenv(name, raising=False)
            monkeypatch.setenv("RECOMMENDATION_MODEL", MODEL)
            for name, value in env.items():
                monkeypatch.setenv(name, value)
            get_settings.cache_clear()
            return get_settings()

        yield build
        get_settings.cache_clear()

    async def test_the_setting_chooses_the_anthropic_client(self, settings):
        chosen = synchronous.client(
            settings(RECOMMENDATION_PROVIDER="anthropic", ANTHROPIC_API_KEY="k"), MODEL
        )
        async with chosen as client:
            assert isinstance(client, AnthropicClient)
            assert client._output_schema is OUTPUT_SCHEMA
            assert client._effort == "medium"

    @pytest.mark.parametrize(
        ("env", "refusal"),
        [
            ({"DEEPINFRA_API_KEY": "k"}, None),
            ({}, "RECOMMENDATION_MODEL and DEEPINFRA_API_KEY must both be set"),
            ({"RECOMMENDATION_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "k"}, None),
            (
                {"RECOMMENDATION_PROVIDER": "anthropic", "DEEPINFRA_API_KEY": "k"},
                "RECOMMENDATION_MODEL and ANTHROPIC_API_KEY must both be set",
            ),
            ({"RECOMMENDATION_PROVIDER": "openai"}, "RECOMMENDATION_PROVIDER is 'openai'"),
            (
                {"DEEPINFRA_API_KEY": "k", "ANTHROPIC_BATCH_SWEEP": "true"},
                "ANTHROPIC_BATCH_SWEEP is on and ANTHROPIC_API_KEY is not set",
            ),
        ],
        ids=["deepinfra", "no-key", "anthropic", "anthropic-no-key", "unknown", "sweep-no-key"],
    )
    def test_provider_refusal(self, settings, env, refusal):
        got = synchronous.provider_refusal(settings(**env))
        if refusal is None:
            assert got is None
        else:
            assert got is not None and got.startswith(refusal)
