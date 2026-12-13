"""Anthropic's Messages API: the weekly question, asked of Claude (NEU-3017).

`docs/specs/NEU-3017-anthropic-recommendation-clients.md` is the design; the
section and N-numbers below are its own.

**On the official `anthropic` SDK**, not on the OpenAI-compatible endpoint the
DeepInfra client uses: that endpoint has no batch API and no structured output,
and the error codes the taxonomy below reads are Anthropic's own.

What both Anthropic clients share lives here, so the synchronous call and a
batch line cannot disagree:

- **`to_params`**, the request (§4.2): the instruction as `system`, the payload
  as the one user message, adaptive thinking, an effort, the output schema as a
  JSON-schema format, and `Prompt.max_tokens`. No sampling parameter, no stream,
  no fallback model (N5), no cache control.
- **`read_message`**, the read-back (§4.3, N9): only `stop_reason` `end_turn` is
  believed, the first `text` block goes through `client.parse_object`, thinking
  blocks are skipped.
- **The error mapping** (§4.5): a status and an error type, read from the
  exception's parsed body. **Never the exception's text**, which quotes the
  provider's message, which can quote the request: a user's watch history.
  Every raise is `from None` for the same reason, since the error tracker sends
  a cause.
- **The two retry classifiers**: `classify` for any call worth asking again,
  `classify_unlanded` for a batch create, which must not happen twice.

**The SDK's own retries are off** (`max_retries=0`). `retry.call_with_retry`
drives them, so every attempt takes a token from the `anthropic` budget first.
**Its tracing is off too** (`open_telemetry=False`, N12): the worker runs every
job under `opentelemetry-instrument`, and the SDK's spans would turn themselves
on. The base URL and the key are passed explicitly, so the environment's
`ANTHROPIC_BASE_URL` and friends are never read (§3).
"""

import logging
from typing import Any

import anthropic
import httpx2

from tvbf.llm.client import _budget, parse_object
from tvbf.llm.registry import ANTHROPIC, ANTHROPIC_BASE_URL
from tvbf.llm.retry import (
    DEFAULT_RETRY_POLICY,
    Retry,
    RetryPolicy,
    call_with_retry,
    retry_for_status,
    retry_if_unlanded,
)
from tvbf.llm.types import (
    LLMModelNotFound,
    LLMRequestFailed,
    LLMResponse,
    LLMResponseInvalid,
    Prompt,
)
from tvbf.rate_budget import Limiter, get_rate_limiter

log = logging.getLogger(__name__)

SOURCE = ANTHROPIC
"""The source the two clients' budget is registered under in `rate_budget.BUCKETS`."""

END_TURN = "end_turn"
"""The one stop reason believed. `max_tokens` is a cut-off answer, `refusal` a
refused one, and either may not match the schema (§1)."""

NOT_FOUND_ERROR = "not_found_error"
"""The error type of a 404 for a model the provider does not serve, and of a batch
line naming one (measured by the probe's bad-model batch, 2026-12-13)."""


def to_params(
    model: str, prompt: Prompt, output_schema: dict[str, Any], effort: str
) -> dict[str, Any]:
    """One request's parameters: what `messages.create` and each batch request carry.

    The same dict for both, so a batch request is exactly the synchronous call
    (N2's "a batch changes when and at what price the model answers, never what
    it is asked"). `output_schema` is `prompt.OUTPUT_SCHEMA` (N7).
    """
    return {
        "model": model,
        "max_tokens": prompt.max_tokens,
        "system": prompt.system,
        "messages": [{"role": "user", "content": prompt.user}],
        "thinking": {"type": "adaptive"},
        "output_config": {
            "effort": effort,
            "format": {"type": "json_schema", "schema": output_schema},
        },
    }


def read_message(message: object) -> LLMResponse:
    """Read one Claude message into an `LLMResponse`, or raise `LLMResponseInvalid`.

    Every attribute is read with a default: the SDK builds a response without
    validating it, so a field the provider left out is absent rather than
    `None`, and an answer missing one is an answer that cannot be believed. A 2xx
    whose body is not JSON at all comes back from the SDK as a bare `str`, with no
    exception: that is not a message either.
    """
    if not isinstance(message, anthropic.types.Message):
        raise LLMResponseInvalid(
            f"the provider's answer was not a message ({type(message).__name__})"
        )
    stop_reason = getattr(message, "stop_reason", None)
    if stop_reason != END_TURN:
        detail = ""
        if stop_reason == "refusal":
            # The category is a code (`cyber`, `bio`, …); the explanation beside it
            # is prose and is never read.
            category = getattr(getattr(message, "stop_details", None), "category", None)
            detail = f", category {category}"
        raise LLMResponseInvalid(
            f"the answer did not end on its own (stop_reason {stop_reason}{detail})"
        )
    text = next(
        (
            block_text
            for block in getattr(message, "content", None) or []
            if getattr(block, "type", None) == "text"
            and isinstance(block_text := getattr(block, "text", None), str)
        ),
        None,
    )
    if not text:
        raise LLMResponseInvalid("the answer carried no text")
    usage = getattr(message, "usage", None)
    if usage is None:
        log.warning("the model provider returned no usage block — token counts recorded as 0")
    return LLMResponse(
        parsed=parse_object(text),
        text=text,
        input_tokens=getattr(usage, "input_tokens", None) or 0,
        output_tokens=getattr(usage, "output_tokens", None) or 0,
    )


def error_type(exc: anthropic.APIStatusError) -> str:
    """The provider's error type, from the parsed body. Never its message."""
    return str(exc.type) if exc.type else "no error type"


def model_not_served(exc: anthropic.APIStatusError) -> bool:
    """A 404 **and** the `not_found_error` type: a bare 404 says nothing about the model."""
    return exc.status_code == 404 and exc.type == NOT_FOUND_ERROR


def request_failed(exc: anthropic.APIError, step: str = "the request") -> LLMRequestFailed:
    """An SDK failure as `LLMRequestFailed`, named by status, type or class only.

    The provider's error body is logged at DEBUG, as the chat client logs it: an
    exception's message reaches the error tracker, and so does a log line at INFO
    or above (NEU-2545).
    """
    if isinstance(exc, anthropic.APIStatusError):
        log.debug("model provider http %s body=%s", exc.status_code, str(exc.body)[:500])
        return LLMRequestFailed(f"{exc.status_code} from the model provider ({error_type(exc)})")
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMRequestFailed(f"{step} to the model provider failed: {type(exc).__name__}")
    return LLMRequestFailed(
        f"the provider's answer to {step} was not readable ({type(exc).__name__})"
    )


def _log_retry(exc: BaseException, verdict: Retry | None) -> Retry | None:
    if verdict is not None:
        log.warning(
            "retrying the model provider after %s (status %s, retry_after=%s)",
            type(exc).__name__,
            getattr(exc, "status_code", None),
            verdict.retry_after,
        )
    return verdict


def classify(exc: BaseException) -> Retry | None:
    """Which failures are worth another attempt: the chat client's rule (§4.4).

    408, 409, 429 and every 5xx (529, overloaded, included), with `retry-after`
    honoured; and a connection error or a timeout. Anything else came off an
    answer that did arrive, or is not the provider's at all.
    """
    verdict: Retry | None = None
    if isinstance(exc, anthropic.APIStatusError):
        verdict = retry_for_status(exc.status_code, exc.response.headers)
    elif isinstance(exc, anthropic.APIConnectionError):
        verdict = Retry()
    return _log_retry(exc, verdict)


def classify_unlanded(exc: BaseException) -> Retry | None:
    """`retry.retry_if_unlanded` for a batch create (§6.2): a 429, or a connection
    that never opened. The SDK raises `APIConnectionError` from the transport's
    own exception, so the cause says which."""
    status = headers = None
    if isinstance(exc, anthropic.APIStatusError):
        status, headers = exc.status_code, exc.response.headers
    never_connected = isinstance(exc, anthropic.APIConnectionError) and isinstance(
        exc.__cause__, httpx2.ConnectError | httpx2.ConnectTimeout
    )
    return _log_retry(
        exc, retry_if_unlanded(status=status, headers=headers, never_connected=never_connected)
    )


def limiter_for(rate_calls: int, rate_window: float) -> Limiter:
    """The shared `anthropic` budget: one `get_rate_limiter` entry for both clients."""
    return get_rate_limiter(SOURCE, _budget(rate_calls, rate_window))


def build_sdk(
    api_key: str | None, timeout: float, http_client: httpx2.AsyncClient | None
) -> anthropic.AsyncAnthropic:
    """The SDK client both Anthropic clients wrap: no SDK retries, no SDK tracing."""
    if not api_key:
        raise ValueError("ANTHROPIC_API_KEY is not set — LLM requests cannot be authenticated")
    return anthropic.AsyncAnthropic(
        api_key=api_key,
        base_url=ANTHROPIC_BASE_URL,
        max_retries=0,
        timeout=timeout,
        open_telemetry=False,
        http_client=http_client,
    )


def require_model(model: str | None) -> str:
    if not model:
        raise ValueError(
            "RECOMMENDATION_MODEL is not set — there is no model to call. It is "
            "deliberately not defaulted (see OpenAICompatClient)."
        )
    return model


class AnthropicClient:
    """Async context manager over the Messages API, for one model (§4).

    Satisfies `types.ChatClient`, as `OpenAICompatClient` does. Built once for a
    whole pass or rescue and shared by every turn in flight. `http_client` exists
    for the tests, which pass the SDK a mock transport.
    """

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str | None,
        output_schema: dict[str, Any],
        effort: str,
        rate_calls: int,
        rate_window: float,
        limiter: Limiter | None = None,
        policy: RetryPolicy = DEFAULT_RETRY_POLICY,
        http_client: httpx2.AsyncClient | None = None,
    ):
        self._model = require_model(model)
        self._output_schema = output_schema
        self._effort = effort
        self._limiter = limiter if limiter is not None else limiter_for(rate_calls, rate_window)
        self._policy = policy
        self._client = build_sdk(api_key, policy.timeout, http_client)

    async def __aenter__(self) -> "AnthropicClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.close()

    async def _create(self, params: dict[str, Any]) -> object:
        """One paced attempt. The limiter is taken here, inside the retry, because a
        retry is a request the provider sees. A budget that cannot be reached is
        `LLMRequestFailed`, as in `OpenAICompatClient._post`."""
        try:
            await self._limiter.acquire()
        except Exception as exc:
            raise LLMRequestFailed(f"the request budget could not be reached: {exc}") from exc
        return await self._client.messages.create(**params)

    async def complete_json(self, prompt: Prompt) -> LLMResponse:
        """Ask the model for a JSON object (§4.5).

        Raises `LLMModelNotFound` for a model the provider does not serve,
        `LLMRequestFailed` for any other refused or failed request once the
        retries are spent, and `LLMResponseInvalid` for an answer that arrived and
        cannot be believed: one cut off, refused, carrying no text or not a JSON
        object, or a 2xx the SDK could not read.
        """
        params = to_params(self._model, prompt, self._output_schema, self._effort)
        try:
            message = await call_with_retry(
                lambda: self._create(params), policy=self._policy, classify=classify
            )
        except anthropic.APIStatusError as exc:
            if model_not_served(exc):
                raise LLMModelNotFound(
                    f"the provider does not serve the model {self._model!r}"
                ) from None
            raise request_failed(exc) from None
        except anthropic.APIConnectionError as exc:
            raise request_failed(exc) from None
        except anthropic.APIError as exc:
            # A 2xx the SDK could not read: an answer arrived, so `LLMResponseInvalid`.
            raise LLMResponseInvalid(
                f"the provider's answer was not readable ({type(exc).__name__})"
            ) from None
        except anthropic.AnthropicError as exc:
            # Not an `APIError`: the SDK refused before or after the request (§6.7).
            raise LLMRequestFailed(
                f"the request could not be made ({type(exc).__name__})"
            ) from None
        return read_message(message)
