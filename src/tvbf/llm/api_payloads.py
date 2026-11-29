"""Pydantic shapes for parsing DeepInfra's OpenAI-compatible chat-completions
response (NEU-1098).

Its own module because CLAUDE.md's vocabulary rule says so — **a new upstream gets
its own `api_payloads`** — and DeepInfra is one. The rule earns its keep here
rather than merely being obeyed: the same shapes that keep upstream parsing out of
`schemas.py` are what make a malformed envelope a *typed* failure. Reading the
envelope with `payload.get("choices")` chains parses a body that decoded to a list
or a string right up to an `AttributeError`, which is neither `LLMRequestFailed`
nor `LLMResponseInvalid` and so escapes the taxonomy M4's failure semantics
dispatch on. One `model_validate` closes that, including a `prompt_tokens` that
arrives as something other than a number.

Narrow on purpose, the way `airdates/api_payloads.py` is: four fields survive a
call, and nothing here models the streaming deltas, tool calls, log-probs or the
`prompt_tokens_details` cache split that the endpoint can also carry. upmovies
maps that split because its `pricing.py` must keep four token counts disjoint;
`pricing.py` is not ported, so the split has no reader (see `types.LLMResponse`).

No `OptionalDate` alias here, unlike both sibling parsers — this payload carries
no dates at all.
"""

from pydantic import BaseModel, ConfigDict


class _Upstream(BaseModel):
    """Ignore fields nobody here reads, rather than forbidding them: a provider
    adding a key is not a reason to fail a call that otherwise came back fine."""

    model_config = ConfigDict(extra="ignore")


class ChatMessage(_Upstream):
    """`content` is optional because the provider genuinely omits it — a reply cut
    off at `max_tokens` arrives with the key present and empty. `client` is what
    decides that is unusable, so this only has to represent it."""

    content: str | None = None


class ChatChoice(_Upstream):
    """`finish_reason` is kept for one reason: it is what makes an empty `content`
    actionable. `"length"` means the reply hit `max_tokens` and the fix is a
    higher ceiling; anything else means the model produced nothing and the fix is
    a different prompt or model. The two are indistinguishable from the text, and
    it matters more than it looks — DeepSeek is a reasoning model, so its
    reasoning tokens count against the ceiling while never appearing in what
    comes back."""

    message: ChatMessage | None = None
    finish_reason: str | None = None


class ChatUsage(_Upstream):
    """What the call cost, in the provider's own numbers.

    Defaulting to 0 rather than `None`: `LLMResponse` promises two ints and M4
    stores them directly, so optionality here would only move the same question
    downstream into a nullable column. A provider that omits the block entirely
    is logged by `client` instead — see `_usage_or_zero`."""

    prompt_tokens: int = 0
    completion_tokens: int = 0


class ProviderError(_Upstream):
    """The one field of an error envelope anything here reads.

    `message` is not modelled: the client quotes the whole body in its
    `LLMRequestFailed`, so nothing needs it apart from that."""

    code: str | None = None


class ErrorEnvelope(_Upstream):
    """The body of a 4xx, as far as `client` needs to read it (NEU-2542).

    `error` is optional so that a body without one reaches the client's own
    verdict. A body whose `error` is not an object fails validation, and the
    client reads that as "no code", which is what it is."""

    error: ProviderError | None = None


class ChatCompletion(_Upstream):
    """One chat-completions response.

    `choices` defaults to empty and `usage` to `None` so that a *structurally*
    valid envelope missing either one reaches the client's own verdict, which can
    say which is missing. A body that is not an object at all fails validation
    here, which is the point of the module.
    """

    choices: list[ChatChoice] = []
    usage: ChatUsage | None = None


# --- The batch API (NEU-2560) ----------------------------------------------------
#
# Shapes for DeepInfra's OpenAI-compatible files and batches endpoints, as
# `llm/batch.py` reads them. Narrow for the reason the chat shapes are: each
# models only what the adapter reads. Measured against the production model by
# `scripts/probe_deepinfra_batch.py` (NEU-2558) and DeepInfra's docs (read
# 2026-11-28).
#
# The batch-level `usage` is deliberately not modelled. The probe saw it report
# zero reasoning tokens while every line reported its own, so a line's counts are
# the only ones to read and nothing may read the batch's.


class FileObject(_Upstream):
    """An uploaded file. The id is the one thing an upload answers that is read."""

    id: str


class BatchRequestCounts(_Upstream):
    total: int = 0
    completed: int = 0
    failed: int = 0


class BatchErrors(_Upstream):
    """Why a batch's input failed validation. Codes only, through `ProviderError`:
    a message here could quote a request line, which is a user's watch history."""

    data: list[ProviderError] = []


class Batch(_Upstream):
    """One batch, as `create` and a read of its state return it.

    `id` and `status` are required, so a 2xx body without them fails validation
    and the adapter reports an unreadable answer rather than inventing a state.
    The output and error file ids are `None` until the provider writes them.
    """

    id: str
    status: str
    input_file_id: str | None = None
    output_file_id: str | None = None
    error_file_id: str | None = None
    request_counts: BatchRequestCounts | None = None
    errors: BatchErrors | None = None


class FileDeletion(_Upstream):
    """The answer to a `DELETE` of a file. `deleted` defaults to false, so an
    answer that does not say the file is gone is read as one that is not."""

    id: str | None = None
    deleted: bool = False


class BatchLineResponse(_Upstream):
    """A result line's `response`: the status the request got, and its body.

    `body` is left untyped on purpose. On a 200 it is the chat-completions
    envelope, and the shared read-back (`client.read_completion`) validates it as
    `ChatCompletion` unchanged, so the batch path has no verdict of its own on
    what an answer is. On a failure it may be an error envelope.
    """

    status_code: int | None = None
    body: object = None


class BatchLine(_Upstream):
    """One line of a batch's output or error file.

    `{"id", "custom_id", "response": {"status_code", "request_id", "endpoint",
    "body"}, "error"}` by the probe. `custom_id` is required: the adapter checks
    for it before validating, since a line it cannot attribute is skipped rather
    than read.
    """

    custom_id: str
    response: BatchLineResponse | None = None
    error: ProviderError | None = None
