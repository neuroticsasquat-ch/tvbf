"""A scripted Anthropic API behind the SDK's own transport (NEU-3017 §10).

The SDK is built on `httpx2`, so `respx` does not see its calls. A test hands the
client `anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(...))`
and asserts on the requests the handler received. **No test calls Anthropic.**

**Which shapes are measured and which are not.** The message, the batch and the
result-line shapes are the SDK's own response types (`anthropic.types`, 2.20.0),
filled in with what the NEU-3017 probe printed on 2026-12-13: `end_turn`, a
thinking block before the text, the token counts' magnitude, an `errored` line
of type `not_found_error` for a model the provider does not serve, and 404 for a
deleted batch. The error envelope (`{"type": "error", "error": {...}}`), the
`expired` and `canceled` lines, `canceling` and the refusal's `stop_details`
come from Anthropic's documentation, not from a measurement. Every error body
carries `SECRET`, so a test can assert that no message or log line repeats what
the provider said.
"""

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2

MODEL = "claude-opus-5-5"
BASE = "https://api.anthropic.com"
SECRET = "THE PROVIDER'S MESSAGE QUOTING A WATCH HISTORY"

ANSWER = {"recommendations": [{"title": "A Show", "release_year": 2020, "reason": "because"}]}


def message(
    *,
    stop_reason: str | None = "end_turn",
    text: str | None = json.dumps(ANSWER),
    thinking: bool = True,
    input_tokens: int = 3133,
    output_tokens: int = 3204,
    **extra: Any,
) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    if thinking:
        content.append({"type": "thinking", "thinking": "weighing it", "signature": "sig"})
    if text is not None:
        content.append({"type": "text", "text": text})
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    } | extra


def error(status: int, error_type: str, headers: dict[str, str] | None = None) -> httpx2.Response:
    return httpx2.Response(
        status,
        headers=headers,
        json={"type": "error", "error": {"type": error_type, "message": SECRET}},
    )


def batch(status: str = "in_progress", batch_id: str = "msgbatch_1", /, **counts: int) -> dict:
    tallies = {"processing": 0, "succeeded": 0, "errored": 0, "canceled": 0, "expired": 0}
    tallies |= counts
    ended = status == "ended"
    return {
        "id": batch_id,
        "type": "message_batch",
        "processing_status": status,
        "request_counts": tallies,
        "created_at": "2026-12-13T00:00:00Z",
        "expires_at": "2026-12-14T00:00:00Z",
        "ended_at": "2026-12-13T00:01:18Z" if ended else None,
        "results_url": f"{BASE}/v1/messages/batches/{batch_id}/results" if ended else None,
    }


def line(custom_id: str, result: dict[str, Any]) -> str:
    return json.dumps({"custom_id": custom_id, "result": result})


def succeeded(**kwargs: Any) -> dict[str, Any]:
    return {"type": "succeeded", "message": message(**kwargs)}


def errored(error_type: str) -> dict[str, Any]:
    return {
        "type": "errored",
        "error": {"type": "error", "error": {"type": error_type, "message": SECRET}},
    }


Handler = Callable[[httpx2.Request], httpx2.Response]


class Wire:
    """A handler that records every request and answers from a script.

    `routes` maps `(method, path)` to a response, or to a list of responses taken
    in order with the last repeating, or to a callable. Anything unrouted answers
    a 599, which no test expects.
    """

    def __init__(self, routes: dict[tuple[str, str], Any] | None = None) -> None:
        self.routes = dict(routes or {})
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        answer = self.routes.get((request.method, request.url.path))
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if callable(answer) and not isinstance(answer, httpx2.Response):
            answer = answer(request)
        if isinstance(answer, BaseException):
            raise answer
        if answer is None:
            return httpx2.Response(599, text="unrouted")
        assert isinstance(answer, httpx2.Response), answer
        return answer

    def http_client(self) -> httpx2.AsyncClient:
        return anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(self))

    def paths(self) -> list[str]:
        return [f"{request.method} {request.url.path}" for request in self.requests]

    def body(self, index: int = -1) -> dict[str, Any]:
        return json.loads(self.requests[index].content)
