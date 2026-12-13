"""The Anthropic batch client's wire behaviour (NEU-3017 §6).

Same harness as `test_anthropic.py`: the SDK on a mock `httpx2` transport, the
assertions on the requests it built. **No test calls Anthropic.**
"""

import logging

import httpx2
import pytest

from tests.unit.llm.anthropic_wire import (
    ANSWER,
    MODEL,
    SECRET,
    Wire,
    batch,
    error,
    errored,
    line,
    succeeded,
)
from tvbf.llm import anthropic_batch
from tvbf.llm.anthropic import to_params
from tvbf.llm.anthropic_batch import AnthropicBatchClient
from tvbf.llm.retry import RetryPolicy
from tvbf.llm.types import (
    BatchRequest,
    BatchStatus,
    BatchStillEnding,
    LLMModelNotFound,
    LLMRequestFailed,
    LLMResponse,
    LLMResponseInvalid,
    Prompt,
    StagedBatch,
)
from tvbf.rate_budget import RateLimiter
from tvbf.recommendations.prompt import OUTPUT_SCHEMA

BATCHES = "/v1/messages/batches"
ONE = f"{BATCHES}/msgbatch_1"
RESULTS = f"{ONE}/results"
CANCEL = f"{ONE}/cancel"
NO_WAIT = RetryPolicy(max_retries=2, initial_backoff=0, max_backoff=0, jitter=0)


def _request(custom_id: str, user: str = '{"liked": []}') -> BatchRequest:
    return BatchRequest(custom_id=custom_id, prompt=Prompt(system="be brief", user=user))


REQUESTS = [_request("u-1"), _request("u-2")]


def _client(wire: Wire) -> AnthropicBatchClient:
    return AnthropicBatchClient(
        api_key="test-key",
        model=MODEL,
        output_schema=OUTPUT_SCHEMA,
        effort="medium",
        rate_calls=5,
        rate_window=1,
        limiter=RateLimiter(100, 1),
        policy=NO_WAIT,
        http_client=wire.http_client(),
    )


def _ok(body: object) -> httpx2.Response:
    return httpx2.Response(200, json=body)


def _jsonl(*lines: str) -> httpx2.Response:
    return httpx2.Response(200, text="\n".join(lines) + "\n")


def _raises(exc_type: type[httpx2.TransportError]):
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise exc_type("no", request=request)

    return handler


class TestStage:
    async def test_it_holds_the_requests_and_sends_nothing(self):
        wire = Wire()
        async with _client(wire) as client:
            staged = await client.stage(REQUESTS)
        assert staged == StagedBatch(input_file_id=None, requests=tuple(REQUESTS))
        assert wire.requests == []

    @pytest.mark.parametrize(
        ("requests", "complaint"),
        [
            ([], "at least one"),
            ([_request("u-1"), _request("u-1")], "its own custom_id"),
        ],
        ids=["empty", "repeated-id"],
    )
    async def test_a_batch_that_cannot_be_sent_is_refused(self, requests, complaint):
        async with _client(Wire()) as client:
            with pytest.raises(ValueError, match=complaint):
                await client.stage(requests)

    async def test_the_ceilings_are_anthropics(self, monkeypatch):
        monkeypatch.setattr(anthropic_batch, "MAX_BATCH_REQUESTS", 1)
        async with _client(Wire()) as client:
            with pytest.raises(ValueError, match="more than the 1"):
                await client.stage(REQUESTS)
        monkeypatch.setattr(anthropic_batch, "MAX_BATCH_REQUESTS", 10)
        monkeypatch.setattr(anthropic_batch, "MAX_BATCH_BYTES", 100)
        async with _client(Wire()) as client:
            with pytest.raises(ValueError, match="bytes"):
                await client.stage(REQUESTS)


class TestCreate:
    async def test_each_request_is_exactly_the_synchronous_call(self):
        wire = Wire({("POST", BATCHES): _ok(batch(processing=2))})
        async with _client(wire) as client:
            state = await client.create(await client.stage(REQUESTS))

        assert wire.body() == {
            "requests": [
                {
                    "custom_id": r.custom_id,
                    "params": to_params(MODEL, r.prompt, OUTPUT_SCHEMA, "medium"),
                }
                for r in REQUESTS
            ]
        }
        assert (state.id, state.status, state.total) == ("msgbatch_1", BatchStatus.IN_PROGRESS, 2)

    async def test_an_unstaged_handle_is_refused(self):
        async with _client(Wire()) as client:
            with pytest.raises(ValueError, match="stage them first"):
                await client.create(StagedBatch(input_file_id="file-1"))

    @pytest.mark.parametrize(
        "first",
        [error(429, "rate_limit_error"), _raises(httpx2.ConnectError)],
        ids=["429", "never-connected"],
    )
    async def test_a_create_that_provably_did_not_land_is_retried(self, first):
        wire = Wire({("POST", BATCHES): [first, _ok(batch())]})
        async with _client(wire) as client:
            await client.create(await client.stage(REQUESTS))
        assert len(wire.requests) == 2

    @pytest.mark.parametrize(
        "answer",
        [error(500, "api_error"), _raises(httpx2.ReadTimeout)],
        ids=["5xx", "read-timeout"],
    )
    async def test_a_create_that_may_have_landed_is_not_retried(self, answer):
        wire = Wire({("POST", BATCHES): answer})
        async with _client(wire) as client:
            with pytest.raises(LLMRequestFailed):
                await client.create(await client.stage(REQUESTS))
        assert len(wire.requests) == 1

    async def test_an_unreadable_answer_to_a_create_is_request_failed(self):
        wire = Wire({("POST", BATCHES): httpx2.Response(200, text="not json")})
        async with _client(wire) as client:
            with pytest.raises(LLMRequestFailed, match="not readable"):
                await client.create(await client.stage(REQUESTS))


class TestState:
    @pytest.mark.parametrize(
        ("raw", "status", "terminal"),
        [
            ("in_progress", BatchStatus.IN_PROGRESS, False),
            ("canceling", BatchStatus.CANCELLING, False),
            ("ended", BatchStatus.COMPLETED, True),
        ],
    )
    async def test_the_providers_status_is_mapped(self, raw, status, terminal):
        wire = Wire({("GET", ONE): _ok(batch(raw))})
        async with _client(wire) as client:
            state = await client.state("msgbatch_1")
        assert (state.status, state.terminal) == (status, terminal)
        assert (state.input_file_id, state.output_file_id, state.error_file_id) == (None,) * 3

    async def test_the_counts_add_up(self):
        counts = {"succeeded": 5, "errored": 1, "expired": 2, "canceled": 1, "processing": 0}
        wire = Wire({("GET", ONE): _ok(batch("ended", **counts))})
        async with _client(wire) as client:
            state = await client.state("msgbatch_1")
        assert (state.total, state.completed, state.failed) == (9, 5, 4)

    async def test_an_unknown_status_stays_open_and_says_so(self, caplog):
        wire = Wire({("GET", ONE): _ok(batch("pondering"))})
        async with _client(wire) as client:
            state = await client.state("msgbatch_1")
        assert state.status is None and not state.terminal
        assert "pondering" in caplog.text

    @pytest.mark.parametrize(
        "answer",
        [error(404, "not_found_error"), httpx2.Response(200, text="not json")],
        ids=["404", "unreadable"],
    )
    async def test_a_state_that_cannot_be_read_is_request_failed(self, answer):
        wire = Wire({("GET", ONE): answer})
        async with _client(wire) as client:
            with pytest.raises(LLMRequestFailed) as raised:
                await client.state("msgbatch_1")
        assert SECRET not in str(raised.value)


class TestDownload:
    async def _download(self, *lines: str):
        wire = Wire({("GET", ONE): _ok(batch("ended")), ("GET", RESULTS): _jsonl(*lines)})
        async with _client(wire) as client:
            ended = await client.state("msgbatch_1")
            return await client.download(ended), wire

    async def test_each_line_is_read_as_the_synchronous_call_would_be(self):
        results, _ = await self._download(
            line("good", succeeded()),
            line("cut", succeeded(stop_reason="max_tokens")),
            line("refused", errored("invalid_request_error")),
            line("gone-model", errored("not_found_error")),
            line("late", {"type": "expired"}),
            line("stopped", {"type": "canceled"}),
        )
        assert isinstance(results["good"], LLMResponse) and results["good"].parsed == ANSWER
        assert isinstance(results["cut"], LLMResponseInvalid)
        assert isinstance(results["refused"], LLMRequestFailed)
        assert "invalid_request_error" in str(results["refused"])
        assert isinstance(results["gone-model"], LLMModelNotFound)
        assert isinstance(results["late"], LLMRequestFailed) and "expired" in str(results["late"])
        assert isinstance(results["stopped"], LLMRequestFailed)
        assert "missing" not in results
        assert not [r for r in results.values() if SECRET in str(r)]

    async def test_an_answer_outranks_an_error_for_one_request(self):
        results, _ = await self._download(
            line("u-1", errored("api_error")), line("u-1", succeeded())
        )
        assert isinstance(results["u-1"], LLMResponse)

    async def test_a_batch_not_ended_is_refused_without_a_request(self):
        wire = Wire({("GET", ONE): _ok(batch("in_progress"))})
        async with _client(wire) as client:
            running = await client.state("msgbatch_1")
            with pytest.raises(LLMRequestFailed, match="not ended"):
                await client.download(running)
        assert len(wire.requests) == 1

    async def test_an_ended_batch_the_sdk_cannot_read_is_request_failed(self):
        """The SDK raises a bare `AnthropicError`, not an `APIError`, for an ended
        batch with no `results_url` (§6.7)."""
        no_url = batch("ended") | {"results_url": None}
        wire = Wire({("GET", ONE): _ok(no_url)})
        async with _client(wire) as client:
            ended = await client.state("msgbatch_1")
            with pytest.raises(LLMRequestFailed, match="not readable") as raised:
                await client.download(ended)
        assert raised.value.__cause__ is None


class TestDelete:
    async def test_an_ended_batch_is_deleted(self):
        wire = Wire({("GET", ONE): _ok(batch("ended")), ("DELETE", ONE): _ok({"id": "msgbatch_1"})})
        async with _client(wire) as client:
            await client.delete("msgbatch_1", ["ignored"])
        assert wire.paths() == [f"GET {ONE}", f"DELETE {ONE}"]

    @pytest.mark.parametrize("gone_at", ["GET", "DELETE"])
    async def test_a_404_is_success(self, gone_at):
        routes = {("GET", ONE): _ok(batch("ended")), ("DELETE", ONE): _ok({})}
        routes[(gone_at, ONE)] = error(404, "not_found_error")
        async with _client(Wire(routes)) as client:
            await client.delete("msgbatch_1", [])

    async def test_an_in_progress_batch_is_cancelled_and_the_delete_waits(self):
        wire = Wire(
            {("GET", ONE): _ok(batch("in_progress")), ("POST", CANCEL): _ok(batch("canceling"))}
        )
        async with _client(wire) as client:
            with pytest.raises(BatchStillEnding, match="cancelled") as raised:
                await client.delete("msgbatch_1", [])
        assert isinstance(raised.value, LLMRequestFailed)
        assert wire.paths() == [f"GET {ONE}", f"POST {CANCEL}"]

    async def test_a_canceling_batch_waits(self):
        wire = Wire({("GET", ONE): _ok(batch("canceling"))})
        async with _client(wire) as client:
            with pytest.raises(BatchStillEnding, match="still ending") as raised:
                await client.delete("msgbatch_1", [])
        assert isinstance(raised.value, LLMRequestFailed)
        assert len(wire.requests) == 1

    async def test_a_status_not_known_is_a_failed_delete_not_one_still_ending(self):
        wire = Wire({("GET", ONE): _ok(batch("archiving"))})
        async with _client(wire) as client:
            with pytest.raises(LLMRequestFailed, match="archiving") as raised:
                await client.delete("msgbatch_1", [])
        assert not isinstance(raised.value, BatchStillEnding)

    async def test_no_batch_id_is_nothing_to_delete(self):
        wire = Wire()
        async with _client(wire) as client:
            await client.delete(None, ["file-1"])
        assert wire.requests == []


class TestList:
    async def test_one_page_of_a_hundred(self):
        wire = Wire(
            {
                ("GET", BATCHES): _ok(
                    {
                        "data": [batch("ended", "b-2"), batch("in_progress")],
                        "has_more": False,
                        "first_id": "b-2",
                        "last_id": "msgbatch_1",
                    }
                )
            }
        )
        async with _client(wire) as client:
            listed = await client.list_batches()
        assert [state.id for state in listed] == ["b-2", "msgbatch_1"]
        assert wire.requests[0].url.params["limit"] == "100"


async def test_no_message_or_log_line_repeats_the_provider(caplog):
    wire = Wire({("GET", ONE): error(500, "api_error")})
    with caplog.at_level(logging.INFO):
        async with _client(wire) as client:
            with pytest.raises(LLMRequestFailed) as raised:
                await client.state("msgbatch_1")
    assert len(wire.requests) == NO_WAIT.max_retries + 1
    assert SECRET not in str(raised.value) and raised.value.__cause__ is None
    assert not [r for r in caplog.records if r.levelno >= logging.INFO and SECRET in r.getMessage()]
