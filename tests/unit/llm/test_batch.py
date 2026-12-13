"""The batch adapter's wire behaviour (NEU-2560).

`respx` throughout, and **no test calls DeepInfra**. The responses are
**stubbed, not recorded**: the probe (NEU-2558) printed only a type-level line
shape and kept no raw response, by design, since a response holds a user's watch
history and the model's answer. The stubs are built from that line shape and
from DeepInfra's batch docs (read 2026-11-28). Three of them are not
measurements at all: the failed line's shape, the expired batch with requests in
neither file, and the 404 on a second `DELETE` come from the docs or from the
spec's rules (`docs/specs/NEU-2560-deepinfra-batch-adapter.md`).
"""

import json
import logging
from email import message_from_bytes
from email.message import Message

import httpx
import pytest
import respx

from tvbf.llm.batch import (
    BATCH_FILE_EXPIRY_SECONDS,
    MAX_BATCH_FILE_BYTES,
    MAX_BATCH_REQUESTS,
    OpenAICompatBatchClient,
)
from tvbf.llm.client import OpenAICompatClient, _to_wire
from tvbf.llm.registry import DEEPINFRA
from tvbf.llm.retry import RetryPolicy
from tvbf.llm.types import (
    BatchRequest,
    BatchState,
    BatchStatus,
    LLMModelNotFound,
    LLMRequestFailed,
    LLMResponse,
    LLMResponseInvalid,
    Prompt,
    StagedBatch,
    UnsupportedPromptError,
)
from tvbf.rate_budget import Budget, RateLimiter, get_rate_limiter

BASE = "https://api.deepinfra.com/v1/openai"
MODEL = "deepseek-ai/Some-Model"
PROMPT = Prompt(system="Answer as a json object.", user="what should I watch?")
SECRET = "THE PROVIDER'S MESSAGE QUOTING A WATCH HISTORY"


def _client(**overrides) -> OpenAICompatBatchClient:
    kwargs = {
        "provider": DEEPINFRA,
        "api_key": "test-key",
        "model": MODEL,
        "rate_calls": 5,
        "rate_window": 1,
        "limiter": RateLimiter(100, 1),
        "policy": RetryPolicy(max_retries=0),
    }
    return OpenAICompatBatchClient(**(kwargs | overrides))


def _batch(status: str = "validating", **fields) -> dict:
    return {
        "id": "batch_1",
        "object": "batch",
        "endpoint": "/v1/chat/completions",
        "status": status,
        "input_file_id": "file-in",
        "output_file_id": None,
        "error_file_id": None,
        "request_counts": {"total": 3, "completed": 0, "failed": 0},
        "usage": {"completion_tokens_details": {"reasoning_tokens": 0}},
    } | fields


def _state(status: BatchStatus = BatchStatus.COMPLETED, **fields) -> BatchState:
    defaults = {
        "id": "batch_1",
        "status": status,
        "raw_status": status.value,
        "input_file_id": "file-in",
        "output_file_id": "batch_1_output",
        "error_file_id": "batch_1_error",
    }
    return BatchState(**(defaults | fields))


def _answer_line(custom_id: str, content: str = '{"ok": true}', tokens=(11, 7)) -> dict:
    """An output-file line in the probe's shape, its body the real-time envelope."""
    return {
        "id": f"req-{custom_id}",
        "custom_id": custom_id,
        "response": {
            "status_code": 200,
            "request_id": f"r-{custom_id}",
            "endpoint": "/v1/chat/completions",
            "body": {
                "choices": [
                    {
                        "message": {"content": content, "reasoning_content": "thinking"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": tokens[0],
                    "completion_tokens": tokens[1],
                    "completion_tokens_details": {"reasoning_tokens": 5},
                },
            },
        },
        "error": None,
    }


def _error_line(custom_id: str, code: str = "batch_expired") -> dict:
    """An error-file line, in the OpenAI-compatible shape DeepInfra documents."""
    return {
        "id": f"req-{custom_id}",
        "custom_id": custom_id,
        "response": None,
        "error": {"code": code, "message": SECRET},
    }


def _jsonl(*lines: dict | str) -> bytes:
    return "".join(
        (line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines
    ).encode()


def _multipart(request: httpx.Request) -> dict[str, Message]:
    """The parts of a multipart request, by field name."""
    raw = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content
    message = message_from_bytes(raw)
    parts: dict[str, Message] = {}
    for part in message.get_payload():
        assert isinstance(part, Message)
        name = part.get_param("name", header="content-disposition")
        assert isinstance(name, str)
        parts[name] = part
    return parts


def _part_bytes(part: Message) -> bytes:
    payload = part.get_payload(decode=True)
    assert isinstance(payload, bytes)
    return payload


class TestUpload:
    @respx.mock
    async def test_it_sends_one_line_per_request_with_the_synchronous_body(self):
        route = respx.post(f"{BASE}/files").mock(
            return_value=httpx.Response(200, json={"id": "file-in", "object": "file"})
        )
        other = Prompt(system="json please", user="ünïcode payload", max_tokens=99)

        async with _client() as client:
            file_id = (
                await client.stage([BatchRequest("a", PROMPT), BatchRequest("b", other)])
            ).input_file_id

        assert file_id == "file-in"
        parts = _multipart(route.calls.last.request)
        assert _part_bytes(parts["purpose"]) == b"batch"
        assert parts["file"].get_filename() == "requests.jsonl"
        lines = [json.loads(line) for line in _part_bytes(parts["file"]).decode().splitlines()]
        assert lines == [
            {
                "custom_id": "a",
                "method": "POST",
                "url": "/v1/chat/completions",
                "body": _to_wire(MODEL, PROMPT),
            },
            {
                "custom_id": "b",
                "method": "POST",
                "url": "/v1/chat/completions",
                "body": _to_wire(MODEL, other),
            },
        ]
        # Written as UTF-8, not escaped: the payloads are titles in every script.
        assert "ünïcode".encode() in _part_bytes(parts["file"])

    @respx.mock
    async def test_the_upload_carries_the_short_expiry(self):
        route = respx.post(f"{BASE}/files").mock(
            return_value=httpx.Response(200, json={"id": "file-in"})
        )

        async with _client() as client:
            await client.stage([BatchRequest("a", PROMPT)])

        parts = _multipart(route.calls.last.request)
        assert _part_bytes(parts["expires_after[anchor]"]) == b"created_at"
        assert _part_bytes(parts["expires_after[seconds]"]) == b"172800"
        assert BATCH_FILE_EXPIRY_SECONDS == 48 * 3600

    @pytest.mark.parametrize(
        ("requests", "match"),
        [
            ([], "at least one"),
            ([BatchRequest("a", PROMPT), BatchRequest("a", PROMPT)], "its own custom_id"),
        ],
    )
    @respx.mock
    async def test_bad_input_is_refused_before_any_request(self, requests, match):
        route = respx.post(f"{BASE}/files")

        async with _client() as client:
            with pytest.raises(ValueError, match=match):
                await client.stage(requests)

        assert not route.called

    @respx.mock
    async def test_more_requests_than_a_batch_holds_is_refused(self, monkeypatch):
        monkeypatch.setattr("tvbf.llm.batch.MAX_BATCH_REQUESTS", 2)
        route = respx.post(f"{BASE}/files")
        too_many = [BatchRequest(str(n), PROMPT) for n in range(3)]

        async with _client() as client:
            with pytest.raises(ValueError, match="more than the 2"):
                await client.stage(too_many)

        assert not route.called
        assert MAX_BATCH_REQUESTS == 50_000

    @respx.mock
    async def test_a_file_past_the_size_limit_is_refused(self, monkeypatch):
        monkeypatch.setattr("tvbf.llm.batch.MAX_BATCH_FILE_BYTES", 100)
        route = respx.post(f"{BASE}/files")

        async with _client() as client:
            with pytest.raises(ValueError, match="bytes, more than the 100"):
                await client.stage([BatchRequest("a", PROMPT)])

        assert not route.called
        assert MAX_BATCH_FILE_BYTES == 200 * 1024 * 1024

    @respx.mock
    async def test_a_prompt_without_json_is_refused_before_anything_is_sent(self):
        route = respx.post(f"{BASE}/files")

        async with _client() as client:
            with pytest.raises(UnsupportedPromptError):
                await client.stage([BatchRequest("a", Prompt(system="no", user="x"))])

        assert not route.called

    @respx.mock
    async def test_a_refused_upload_names_the_code_and_not_the_message(self, caplog):
        respx.post(f"{BASE}/files").mock(
            return_value=httpx.Response(
                400, json={"error": {"code": "invalid_file", "message": SECRET}}
            )
        )

        with caplog.at_level(logging.INFO, logger="tvbf.llm"):
            async with _client() as client:
                with pytest.raises(LLMRequestFailed, match=r"400 .*\(invalid_file\)") as caught:
                    await client.stage([BatchRequest("a", PROMPT)])

        assert SECRET not in str(caught.value)
        assert SECRET not in caplog.text

    @respx.mock
    async def test_an_unreadable_answer_is_a_request_failure(self):
        respx.post(f"{BASE}/files").mock(return_value=httpx.Response(200, text="<html>"))

        async with _client() as client:
            with pytest.raises(LLMRequestFailed, match="was not readable"):
                await client.stage([BatchRequest("a", PROMPT)])


class TestCreate:
    @respx.mock
    async def test_it_sends_the_file_the_endpoint_the_window_and_the_short_expiry(self):
        route = respx.post(f"{BASE}/batches").mock(
            return_value=httpx.Response(200, json=_batch("validating"))
        )

        async with _client() as client:
            state = await client.create(StagedBatch("file-in"))

        assert json.loads(route.calls.last.request.content) == {
            "input_file_id": "file-in",
            "endpoint": "/v1/chat/completions",
            "completion_window": "24h",
            "output_expires_after": {"anchor": "created_at", "seconds": 172_800},
        }
        assert state.id == "batch_1"
        assert state.status is BatchStatus.VALIDATING
        assert not state.terminal

    @respx.mock
    async def test_a_body_without_a_batch_id_is_a_request_failure(self):
        """Not `LLMResponseInvalid`, whose rule is "retry once": a create whose
        answer could not be read may already have started a batch."""
        respx.post(f"{BASE}/batches").mock(
            return_value=httpx.Response(200, json={"status": "validating"})
        )

        async with _client() as client:
            with pytest.raises(LLMRequestFailed, match="the create was not readable"):
                await client.create(StagedBatch("file-in"))

    @respx.mock
    async def test_a_model_the_provider_does_not_serve_is_its_own_failure(self):
        respx.post(f"{BASE}/batches").mock(
            return_value=httpx.Response(
                404, json={"error": {"code": "model_not_found", "message": SECRET}}
            )
        )

        async with _client() as client:
            with pytest.raises(LLMModelNotFound) as caught:
                await client.create(StagedBatch("file-in"))

        assert SECRET not in str(caught.value)


class TestState:
    @respx.mock
    async def test_a_completed_batch(self):
        respx.get(f"{BASE}/batches/batch_1").mock(
            return_value=httpx.Response(
                200,
                json=_batch(
                    "completed",
                    output_file_id="batch_1_output",
                    error_file_id="batch_1_error",
                    request_counts={"total": 3, "completed": 3, "failed": 0},
                ),
            )
        )

        async with _client() as client:
            state = await client.state("batch_1")

        assert state.status is BatchStatus.COMPLETED
        assert state.terminal
        assert (state.total, state.completed, state.failed) == (3, 3, 0)
        assert state.file_ids == ("file-in", "batch_1_output", "batch_1_error")

    @respx.mock
    async def test_a_failed_batch_is_a_state_not_an_error(self):
        respx.get(f"{BASE}/batches/batch_1").mock(
            return_value=httpx.Response(
                200,
                json=_batch(
                    "failed",
                    request_counts=None,
                    errors={"data": [{"code": "invalid_json_line", "message": SECRET}]},
                ),
            )
        )

        async with _client() as client:
            state = await client.state("batch_1")

        assert state.status is BatchStatus.FAILED
        assert state.terminal
        assert (state.total, state.completed, state.failed) == (0, 0, 0)
        assert state.error_codes == ("invalid_json_line",)
        assert state.file_ids == ("file-in",)

    @respx.mock
    async def test_an_expired_batch_is_a_state_not_an_error(self):
        respx.get(f"{BASE}/batches/batch_1").mock(
            return_value=httpx.Response(
                200,
                json=_batch(
                    "expired",
                    output_file_id="batch_1_output",
                    error_file_id="batch_1_error",
                    request_counts={"total": 3, "completed": 1, "failed": 1},
                ),
            )
        )

        async with _client() as client:
            state = await client.state("batch_1")

        assert state.status is BatchStatus.EXPIRED
        assert state.terminal
        assert (state.completed, state.failed) == (1, 1)

    @respx.mock
    async def test_an_open_batch_has_no_output_files_yet(self):
        respx.get(f"{BASE}/batches/batch_1").mock(
            return_value=httpx.Response(200, json=_batch("in_progress"))
        )

        async with _client() as client:
            state = await client.state("batch_1")

        assert state.status is BatchStatus.IN_PROGRESS
        assert not state.terminal
        assert (state.output_file_id, state.error_file_id) == (None, None)

    @respx.mock
    async def test_an_unknown_status_is_open_and_warns(self, caplog):
        respx.get(f"{BASE}/batches/batch_1").mock(
            return_value=httpx.Response(200, json=_batch("paused"))
        )

        with caplog.at_level(logging.WARNING, logger="tvbf.llm.batch"):
            async with _client() as client:
                state = await client.state("batch_1")

        assert state.status is None
        assert state.raw_status == "paused"
        assert not state.terminal
        assert "'paused'" in caplog.text

    @respx.mock
    async def test_an_unknown_batch_id_is_a_request_failure(self):
        respx.get(f"{BASE}/batches/nope").mock(
            return_value=httpx.Response(404, json={"error": {"code": "not_found"}})
        )

        async with _client() as client:
            with pytest.raises(LLMRequestFailed, match=r"404 .*\(not_found\)") as caught:
                await client.state("nope")

        assert not isinstance(caught.value, LLMModelNotFound)


class TestDownload:
    @respx.mock
    async def test_a_completed_batch_returns_each_answer_with_its_own_token_counts(self):
        respx.get(f"{BASE}/files/batch_1_output/content").mock(
            return_value=httpx.Response(
                200,
                content=_jsonl(
                    _answer_line("a", '{"n": 1}', tokens=(100, 50)),
                    _answer_line("b", '{"n": 2}', tokens=(200, 70)),
                ),
            )
        )
        respx.get(f"{BASE}/files/batch_1_error/content").mock(
            return_value=httpx.Response(200, content=b"")
        )

        async with _client() as client:
            results = await client.download(_state())

        assert results == {
            "a": LLMResponse(parsed={"n": 1}, text='{"n": 1}', input_tokens=100, output_tokens=50),
            "b": LLMResponse(parsed={"n": 2}, text='{"n": 2}', input_tokens=200, output_tokens=70),
        }

    @respx.mock
    async def test_an_expired_batch_returns_answers_and_failures_and_leaves_out_the_rest(self):
        """`c` is in neither file: absence is how an unfinished request shows up."""
        respx.get(f"{BASE}/files/batch_1_output/content").mock(
            return_value=httpx.Response(200, content=_jsonl(_answer_line("a")))
        )
        respx.get(f"{BASE}/files/batch_1_error/content").mock(
            return_value=httpx.Response(200, content=_jsonl(_error_line("b")))
        )

        async with _client() as client:
            results = await client.download(_state(BatchStatus.EXPIRED))

        assert set(results) == {"a", "b"}
        assert isinstance(results["a"], LLMResponse)
        failure = results["b"]
        assert isinstance(failure, LLMRequestFailed)
        assert not isinstance(failure, LLMModelNotFound)
        assert "batch_expired" in str(failure)
        assert SECRET not in str(failure)

    @respx.mock
    async def test_a_line_that_cannot_be_believed_is_invalid_and_the_others_survive(self):
        respx.get(f"{BASE}/files/batch_1_output/content").mock(
            return_value=httpx.Response(
                200,
                content=_jsonl(_answer_line("a", "Sure! Here are some shows:"), _answer_line("b")),
            )
        )

        async with _client() as client:
            results = await client.download(_state(error_file_id=None))

        assert isinstance(results["a"], LLMResponseInvalid)
        assert isinstance(results["b"], LLMResponse)

    @respx.mock
    async def test_an_envelope_that_fails_validation_does_not_quote_the_answer(self):
        line = _answer_line("a")
        line["response"]["body"] = [SECRET]

        respx.get(f"{BASE}/files/batch_1_output/content").mock(
            return_value=httpx.Response(200, content=_jsonl(line))
        )

        async with _client() as client:
            results = await client.download(_state(error_file_id=None))

        assert isinstance(results["a"], LLMResponseInvalid)
        assert SECRET not in str(results["a"])
        # The tracker sends a chained cause too, and pydantic's quotes the input.
        assert results["a"].__cause__ is None
        assert results["a"].__suppress_context__

    @pytest.mark.parametrize(
        "line",
        [
            # A non-200 response, its code in the body's error envelope.
            {
                "custom_id": "a",
                "response": {"status_code": 429, "body": {"error": {"code": "rate_limited"}}},
                "error": None,
            },
            # No response and no error at all.
            {"custom_id": "a", "response": None, "error": None},
            # A response whose shape cannot be read.
            {"custom_id": "a", "response": "nope"},
        ],
    )
    @respx.mock
    async def test_an_unanswered_line_is_a_request_failure(self, line):
        respx.get(f"{BASE}/files/batch_1_error/content").mock(
            return_value=httpx.Response(200, content=_jsonl(line))
        )

        async with _client() as client:
            results = await client.download(_state(output_file_id=None))

        assert isinstance(results["a"], LLMRequestFailed)

    @respx.mock
    async def test_a_429_line_names_its_code(self):
        respx.get(f"{BASE}/files/batch_1_error/content").mock(
            return_value=httpx.Response(
                200,
                content=_jsonl(
                    {
                        "custom_id": "a",
                        "response": {"status_code": 429, "body": {"error": {"code": "slow"}}},
                    }
                ),
            )
        )

        async with _client() as client:
            results = await client.download(_state(output_file_id=None))

        assert "status 429, code slow" in str(results["a"])

    @respx.mock
    async def test_the_lines_own_error_code_is_read_before_the_bodys(self):
        respx.get(f"{BASE}/files/batch_1_error/content").mock(
            return_value=httpx.Response(
                200,
                content=_jsonl(
                    {
                        "custom_id": "a",
                        "response": {"status_code": 500, "body": {"error": {"code": "inner"}}},
                        "error": {"code": "outer"},
                    }
                ),
            )
        )

        async with _client() as client:
            results = await client.download(_state(output_file_id=None))

        assert "code outer" in str(results["a"])

    @respx.mock
    async def test_a_line_separator_inside_an_answer_does_not_split_the_line(self):
        """JSON allows U+2028 unescaped inside a string; `splitlines()` does not."""
        line = json.dumps(_answer_line("a", '{"title": "A\u2028B"}'), ensure_ascii=False)
        assert "\u2028" in line
        respx.get(f"{BASE}/files/batch_1_output/content").mock(
            return_value=httpx.Response(200, content=(line + "\n").encode())
        )

        async with _client() as client:
            results = await client.download(_state(error_file_id=None))

        assert isinstance(results["a"], LLMResponse)

    @respx.mock
    async def test_a_model_not_found_line_is_the_deployments_failure(self):
        respx.get(f"{BASE}/files/batch_1_error/content").mock(
            return_value=httpx.Response(200, content=_jsonl(_error_line("a", "model_not_found")))
        )

        async with _client() as client:
            results = await client.download(_state(output_file_id=None))

        assert isinstance(results["a"], LLMModelNotFound)

    @respx.mock
    async def test_unattributable_lines_are_skipped_with_a_count(self, caplog):
        respx.get(f"{BASE}/files/batch_1_output/content").mock(
            return_value=httpx.Response(
                200,
                content=_jsonl(
                    f"not json {SECRET}",
                    "[1, 2]",
                    {"response": {"status_code": 200, "body": SECRET}},
                    _answer_line("a"),
                ),
            )
        )

        with caplog.at_level(logging.WARNING, logger="tvbf.llm.batch"):
            async with _client() as client:
                results = await client.download(_state(error_file_id=None))

        assert set(results) == {"a"}
        assert "3 result line(s) could not be attributed" in caplog.text
        assert SECRET not in caplog.text

    @respx.mock
    async def test_an_answer_outranks_an_error_and_a_repeat_keeps_the_first(self, caplog):
        respx.get(f"{BASE}/files/batch_1_output/content").mock(
            return_value=httpx.Response(
                200,
                content=_jsonl(_answer_line("a", '{"n": 1}'), _answer_line("a", '{"n": 2}')),
            )
        )
        respx.get(f"{BASE}/files/batch_1_error/content").mock(
            return_value=httpx.Response(200, content=_jsonl(_error_line("a")))
        )

        with caplog.at_level(logging.WARNING, logger="tvbf.llm.batch"):
            async with _client() as client:
                results = await client.download(_state())

        answer = results["a"]
        assert isinstance(answer, LLMResponse)
        assert answer.parsed == {"n": 1}
        assert "1 result line(s) repeated a request" in caplog.text

    @respx.mock
    async def test_the_error_wins_nothing_when_it_comes_first_either(self):
        """The rule is answer-over-error, whichever file is read first."""
        respx.get(f"{BASE}/files/batch_1_output/content").mock(
            return_value=httpx.Response(200, content=_jsonl(_error_line("a"), _answer_line("a")))
        )

        async with _client() as client:
            results = await client.download(_state(error_file_id=None))

        assert isinstance(results["a"], LLMResponse)

    async def test_an_open_batch_cannot_be_downloaded(self):
        async with _client() as client:
            with pytest.raises(ValueError, match="not finished"):
                await client.download(_state(BatchStatus.IN_PROGRESS))

    async def test_a_batch_that_failed_validation_has_nothing_to_read(self):
        async with _client() as client:
            results = await client.download(
                _state(BatchStatus.FAILED, output_file_id=None, error_file_id=None)
            )

        assert results == {}

    @respx.mock
    async def test_a_file_that_cannot_be_fetched_raises(self):
        respx.get(f"{BASE}/files/batch_1_output/content").mock(
            return_value=httpx.Response(500, text=SECRET)
        )

        async with _client() as client:
            with pytest.raises(LLMRequestFailed, match="500") as caught:
                await client.download(_state(error_file_id=None))

        assert SECRET not in str(caught.value)


class TestDeleteFiles:
    @respx.mock
    async def test_it_deletes_the_input_the_output_and_the_error_file(self):
        routes = {
            file_id: respx.delete(f"{BASE}/files/{file_id}").mock(
                return_value=httpx.Response(200, json={"id": file_id, "deleted": True})
            )
            for file_id in ("file-in", "batch_1_output", "batch_1_error")
        }

        async with _client() as client:
            await client.delete(None, _state().file_ids)

        assert all(route.call_count == 1 for route in routes.values())

    @respx.mock
    async def test_a_404_means_the_file_is_already_gone(self):
        route = respx.delete(f"{BASE}/files/file-in").mock(
            return_value=httpx.Response(404, json={"error": {"code": "file_not_found"}})
        )

        async with _client() as client:
            await client.delete(None, ["file-in"])

        assert route.called

    @pytest.mark.parametrize(
        "refusal",
        [
            httpx.Response(500, json={"error": {"code": "internal", "message": SECRET}}),
            httpx.Response(200, json={"id": "batch_1_output", "deleted": False}),
            httpx.Response(200, json={"id": "batch_1_output"}),
        ],
    )
    @respx.mock
    async def test_a_refused_delete_is_reported_and_the_others_are_still_attempted(self, refusal):
        first = respx.delete(f"{BASE}/files/file-in").mock(
            return_value=httpx.Response(200, json={"deleted": True})
        )
        respx.delete(f"{BASE}/files/batch_1_output").mock(return_value=refusal)
        last = respx.delete(f"{BASE}/files/batch_1_error").mock(
            return_value=httpx.Response(200, json={"deleted": True})
        )

        async with _client() as client:
            with pytest.raises(LLMRequestFailed, match="1 of 3") as caught:
                await client.delete(None, _state().file_ids)

        assert first.called and last.called
        assert "batch_1_output" in str(caught.value)
        assert "file-in" not in str(caught.value)
        assert SECRET not in str(caught.value)

    @respx.mock
    async def test_a_transport_failure_on_a_delete_is_reported(self):
        respx.delete(f"{BASE}/files/file-in").mock(side_effect=httpx.ConnectError("refused"))

        async with _client() as client:
            with pytest.raises(LLMRequestFailed, match="still in place: file-in"):
                await client.delete(None, ["file-in"])


class TestRetries:
    @respx.mock
    async def test_a_read_timeout_on_create_is_not_retried(self):
        """The create may have landed: a second attempt could start a second batch."""
        route = respx.post(f"{BASE}/batches").mock(side_effect=httpx.ReadTimeout("slow"))

        async with _client(policy=RetryPolicy(max_retries=3, initial_backoff=0.0)) as client:
            with pytest.raises(LLMRequestFailed):
                await client.create(StagedBatch("file-in"))

        assert route.call_count == 1

    @respx.mock
    async def test_a_5xx_on_upload_is_not_retried(self):
        route = respx.post(f"{BASE}/files").mock(return_value=httpx.Response(502))

        async with _client(policy=RetryPolicy(max_retries=3, initial_backoff=0.0)) as client:
            with pytest.raises(LLMRequestFailed, match="502"):
                await client.stage([BatchRequest("a", PROMPT)])

        assert route.call_count == 1

    @pytest.mark.parametrize(
        "refusal",
        [httpx.Response(429), httpx.ConnectError("refused"), httpx.ConnectTimeout("slow")],
    )
    @respx.mock
    async def test_a_create_that_provably_did_not_land_is_retried(self, refusal):
        route = respx.post(f"{BASE}/batches")
        route.side_effect = [refusal, httpx.Response(200, json=_batch())]

        async with _client(policy=RetryPolicy(max_retries=1, initial_backoff=0.0)) as client:
            state = await client.create(StagedBatch("file-in"))

        assert state.id == "batch_1"
        assert route.call_count == 2

    @respx.mock
    async def test_a_state_read_keeps_the_ordinary_rule(self):
        route = respx.get(f"{BASE}/batches/batch_1")
        route.side_effect = [httpx.Response(503), httpx.Response(200, json=_batch())]

        async with _client(policy=RetryPolicy(max_retries=1, initial_backoff=0.0)) as client:
            await client.state("batch_1")

        assert route.call_count == 2


class TestTheSharedBudget:
    @respx.mock
    async def test_every_operation_acquires_the_limiter_before_its_request(self):
        acquired: list[int] = []
        sent: list[int] = []

        class _CountingLimiter:
            async def acquire(self, n: int = 1) -> None:
                acquired.append(len(sent))

        def _record(response: httpx.Response):
            def side_effect(request: httpx.Request) -> httpx.Response:
                sent.append(len(acquired))
                return response

            return side_effect

        respx.post(f"{BASE}/files").mock(
            side_effect=_record(httpx.Response(200, json={"id": "file-in"}))
        )
        respx.post(f"{BASE}/batches").mock(side_effect=_record(httpx.Response(200, json=_batch())))
        respx.get(f"{BASE}/batches/batch_1").mock(
            side_effect=_record(
                httpx.Response(200, json=_batch("completed", output_file_id="batch_1_output"))
            )
        )
        respx.get(f"{BASE}/files/batch_1_output/content").mock(
            side_effect=_record(httpx.Response(200, content=_jsonl(_answer_line("a"))))
        )
        respx.delete(f"{BASE}/files/file-in").mock(
            side_effect=_record(httpx.Response(200, json={"deleted": True}))
        )

        async with _client(limiter=_CountingLimiter()) as client:
            file_id = (await client.stage([BatchRequest("a", PROMPT)])).input_file_id
            await client.create(StagedBatch(file_id))
            state = await client.state("batch_1")
            await client.download(state)
            await client.delete(None, ["file-in"])

        # Five requests, each preceded by exactly one acquire.
        assert acquired == [0, 1, 2, 3, 4]
        assert sent == [1, 2, 3, 4, 5]

    def test_both_clients_share_the_deepinfra_budget_by_default(self):
        kwargs = {
            "provider": DEEPINFRA,
            "api_key": "k",
            "model": MODEL,
            "rate_calls": 5,
            "rate_window": 1,
        }
        batch = OpenAICompatBatchClient(**kwargs)
        chat = OpenAICompatClient(**kwargs)
        assert batch._limiter is chat._limiter
        assert batch._limiter is get_rate_limiter("deepinfra", Budget(5, 1))

    @respx.mock
    async def test_an_unreachable_budget_is_a_request_failure(self):
        class _ClosedBudget:
            async def acquire(self, n: int = 1) -> None:
                raise RuntimeError("bucket unreachable")

        route = respx.get(f"{BASE}/batches/batch_1")

        async with _client(limiter=_ClosedBudget()) as client:
            with pytest.raises(LLMRequestFailed, match="budget could not be reached"):
                await client.state("batch_1")

        assert not route.called


class TestConstruction:
    def test_a_missing_api_key_raises(self):
        with pytest.raises(ValueError, match="DEEPINFRA_API_KEY"):
            _client(api_key=None)

    def test_a_missing_model_raises(self):
        with pytest.raises(ValueError, match="RECOMMENDATION_MODEL"):
            _client(model="")

    def test_an_unregistered_provider_raises(self):
        with pytest.raises(KeyError):
            _client(provider="nobody")
