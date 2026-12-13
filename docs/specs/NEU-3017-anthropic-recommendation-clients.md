# NEU-3017 — Anthropic clients for the weekly recommendations

**Ticket:** [NEU-3017](https://linear.app/neuroticsasquatch/issue/NEU-3017)
**Project:** tvbf: Maintenance · child of NEU-3015
**Blocked by:** NEU-3016 (the benchmark; Claude Opus 5.5 chosen, 2026-12-12)
**Blocks:** NEU-3018 (production routing and the privacy page), which NEU-3019 validates
**Repo:** `tvbf`, backend only. One migration. No route, no API model, no frontend half.
**Related specs:** `docs/specs/NEU-2560-deepinfra-batch-adapter.md`,
`docs/specs/NEU-2562-submit-and-collect-the-weekly-batch.md`
**Written:** 2026-12-12

The weekly recommendations can call one provider, DeepInfra, through two clients in
`src/tvbf/llm/`. NEU-3016 measured that Claude answers the weekly prompt better.
Nothing in the app can call Claude.

This spec adds a synchronous client and a batch client for the Anthropic API, a
setting that chooses the provider, and what the cohort code needs to run a batch at
a provider that has no files. With the setting unset, production behaves as it does
today. NEU-3018 turns the setting on.

The work ships as **two pull requests** (N4): a probe that proves a real Claude
batch, then the clients.

---

## 1. What is fixed elsewhere and not re-opened

From the ticket and from NEU-3016:

- The official `anthropic` SDK. The OpenAI-compatible endpoint was rejected: it has
  no batch API and no structured output.
- The request, as the benchmark measured it: the instruction as `system`, the taste
  payload as the one user message, adaptive thinking, `effort: medium`, a JSON-schema
  output format, `max_tokens` 8,192 (`Prompt`'s default).
- SDK retries are off. `retry.call_with_retry` drives retries, so each attempt takes
  the rate budget first.
- An `anthropic` source in `rate_budget.BUCKETS`, with its own two settings, shared
  by both clients. No migration seeds its row.
- One user per request. A batch changes when and at what price the model answers,
  never what it is asked.
- The model id stays config (`RECOMMENDATION_MODEL`). The base URL is never config.
- `INSTRUCTION` does not change, so `PROMPT_VERSION` does not change.
- Error-tracker rules (NEU-2544, NEU-2545): an exception message or a log line at
  INFO or above holds statuses, codes, ids and counts. Never a provider's message
  text, a request, a payload or an answer.

Facts about the Anthropic API this spec rests on, read from its documentation on
2026-12-12. The probe measures the ones marked *(probe)*.

- A batch has no files. It has an id, a `processing_status` (`in_progress`,
  `canceling`, `ended`) and five request counts.
- A batch ends within 24 hours. Its results stay readable for 29 days.
- Request parameters are validated when the batch runs, not when it is created. A
  bad parameter is an `errored` result line. *(probe: a model the provider does not
  serve.)*
- A batch can be deleted only after it has ended. An in-progress batch must be
  cancelled first. A deleted batch answers 404. *(probe)*
- Batches are scoped to a workspace. A key lists every batch in its workspace.
- Structured output works in a batch. *(probe)*
- With `stop_reason` `refusal` or `max_tokens`, the output may not match the schema.

## 2. Decisions made in this spec

| # | Decision | Rejected |
| --- | --- | --- |
| N1 | **A batch row records its provider.** `app.recommendation_batch.provider`, existing rows `deepinfra`. Collect and the delete retry build each batch's client from its own row. Submit uses the setting. | Reading the setting everywhere: a batch open across a provider switch would be collected with the wrong client. Refusing a switch while a batch is open. |
| N2 | **One protocol, reshaped: stage, create, state, download, delete** (§5). `stage` returns a handle. `delete` takes the batch id and the file ids the row recorded. | Two protocols and a branch in cohort. Keeping `upload` and `delete_files` with an Anthropic client that fakes a file id. |
| N3 | **A sweep for unrecorded batches**, in submit and collect, **off unless `ANTHROPIC_BATCH_SWEEP` is true** (§7). | No sweep: a create whose answer was lost leaves every user's payload at the provider for 29 days. Always on: a local run with a key from a shared workspace would cancel another project's batches. On in production only: not testable locally. |
| N4 | **A probe first, as its own pull request** (§9). It sends the nine benchmark requests as one batch through the raw SDK. If any answer fails to parse, the work stops and is replanned. The second pull request adds the clients and reruns the probe through the batch client. | Building the client first and finding out in NEU-3019 that structured output behaves differently in a batch. |
| N5 | **A refusal is `LLMResponseInvalid`. No fallback model.** The pass asks once more, then records the user `failed`. | The API's `fallbacks` parameter: a batch cannot set it, so batch and synchronous would differ, and a set's `model` could name a model that did not answer. |
| N6 | **`RECOMMENDATION_PROVIDER` is a plain string, checked when a job starts.** One function names what is wrong (§3). | A `Literal` type: a typo would stop the API from booting. |
| N7 | **The output schema is `prompt.OUTPUT_SCHEMA`**, passed to the Anthropic clients when they are built. `Prompt` gains no field. | A `Prompt.schema` field: it would change the DeepInfra request for no reason. Leaving the schema in the probe script. |
| N8 | **Effort is a constant, `medium`**, not a setting. Thinking is `adaptive`, written out. | A setting: the value is a measurement, and changing it is a new benchmark. |
| N9 | **One read-back for a Claude message** (§4.3), used by the synchronous call and by each batch result line. Only `stop_reason` `end_turn` is believed. | Two read-backs that can disagree on what a cut-off answer is. |
| N10 | **A model the provider does not serve** is `LLMModelNotFound`: raised by the synchronous call, a value on a batch line (§6.4). | Treating a batch's `not_found_error` lines as ordinary failures: three users would be blamed for a withdrawn model, as before NEU-2542. |
| N11 | **Anthropic's `delete` means "gone, or on its way"** (§6.5): 404 is success, an in-progress batch is cancelled and the call fails so the caller retries. | A separate `cancel` in the protocol that cohort must sequence. Parsing the provider's refusal text to learn that a batch is still running. |
| N12 | **SDK tracing is off** (`open_telemetry=False`), and **Sentry's Anthropic integration is disabled** (§8). | Leaving both at their defaults: each turns itself on once the SDK is in the image. |
| N13 | **`anthropic` moves from the dev dependency group to the main one.** | Importing it lazily and leaving it out of the prod image. |
| N14 | **No streaming.** One `messages.create` with a 150-second timeout. The benchmark's slowest call was 40.6 seconds. | Streaming: it buys nothing at this length and makes the read-back harder to share with a batch line. |
| N15 | **"Batch" is reworded in the glossary, and "unrecorded batch" enters it** (`CONTEXT.md`). | "Orphan batch": the glossary already lists "orphan" as a word to avoid, under two catalog terms. |

## 3. Settings and the refusal

Five settings in `config.py`, each in `.env.example`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `RECOMMENDATION_PROVIDER` | `deepinfra` | Which provider a new call or a new batch goes to. |
| `ANTHROPIC_API_KEY` | empty | Typed as `deepinfra_api_key` is. |
| `ANTHROPIC_RATE_LIMIT_REQUESTS` | 5 | Our ceiling, not the provider's. |
| `ANTHROPIC_RATE_LIMIT_WINDOW_SECONDS` | 1 | |
| `ANTHROPIC_BATCH_SWEEP` | false | §7. |

`llm/registry.py` gains `ANTHROPIC = "anthropic"`, a tuple of the two provider
names, and the Anthropic base URL as a constant. The clients pass `api_key` and
`base_url` to the SDK explicitly. The SDK would otherwise read `ANTHROPIC_BASE_URL`
and other variables from the environment.

`synchronous.provider_refusal(settings) -> str | None` sits beside
`concurrency_refusal`. It answers a message when:

- `RECOMMENDATION_PROVIDER` is not one of the two names;
- `RECOMMENDATION_MODEL` is unset;
- the chosen provider's API key is unset;
- `ANTHROPIC_BATCH_SWEEP` is true and `ANTHROPIC_API_KEY` is unset.

The four places that check `DEEPINFRA_API_KEY` today call it instead: the weekly
pass, submit, collect, and the admin trigger's 503. Each keeps its present exit
code, ping and status. `--dry-run` still needs only `RECOMMENDATION_MODEL`.
`outstanding` still needs no key.

A batch row whose provider has no key (a switch back, with the old key removed) is
not a start-up refusal. The factory raises `LLMRequestFailed` when asked for that
client, and collect's existing paths handle it: an unreadable batch before 48 hours,
a failed delete.

## 4. The synchronous client

`llm/anthropic.py`, class `AnthropicClient`. It satisfies a new `ChatClient`
protocol in `llm/types.py` (`complete_json`, and use as an async context manager).
`synchronous.py`'s `client`, `attempt`, `ask` and `run_pool` are typed on the
protocol and no longer name `OpenAICompatClient`.

### 4.1 Construction

`AnthropicClient(api_key, model, output_schema, effort, rate_calls, rate_window,
limiter=None, policy=DEFAULT_RETRY_POLICY, http_client=None)`.

It builds `anthropic.AsyncAnthropic(api_key=…, base_url=…, max_retries=0,
timeout=policy.timeout, open_telemetry=False, http_client=http_client)`.
`http_client` exists for tests (§10).

`synchronous.client(settings, model)` returns the client for
`settings.recommendation_provider`. For Anthropic it passes `prompt.OUTPUT_SCHEMA`
and `synchronous.CLAUDE_EFFORT` (`"medium"`).

### 4.2 The request

One function builds the parameters, and both clients use it:

```python
def to_params(model: str, prompt: Prompt, output_schema: dict, effort: str) -> dict:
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
```

No sampling parameter, no `stream`, no `fallbacks`, no `speed`, no cache control.

The client does not require the word "json" in `system`. That is JSON mode's rule at
DeepInfra, and `_to_wire` keeps it.

These parameters suit the current Claude models. A model that rejects adaptive
thinking answers 400, which is `LLMRequestFailed`.

`OUTPUT_SCHEMA` moves from `scripts/probe_claude_recommendations.py` to
`recommendations/prompt.py`, beside `parse_suggestions`, and the script imports it.
The schema cannot fix the count at 25 (the API supports no `minItems` above 1). The
instruction asks for the count, as today.

### 4.3 The read-back

`read_message(message) -> LLMResponse`, raising `LLMResponseInvalid`:

1. `stop_reason` is not `end_turn`: invalid. The message names the stop reason, and
   for a refusal the `stop_details` category, which is a code.
2. No `text` block in the content: invalid. Thinking blocks are skipped.
3. The first `text` block goes through `client._parse_object` (made public).
4. Token counts are `usage.input_tokens` and `usage.output_tokens`.

### 4.4 Retries and the budget

`call_with_retry(operation, policy, classify)`, as `OpenAICompatClient` uses it.
`operation` acquires the limiter, then calls `messages.create`. A limiter failure
becomes `LLMRequestFailed`, as today.

`classify`:

- `anthropic.APIStatusError`: `retry_for_status(status, headers)`. So 408, 409, 429
  and 5xx (529 included) are retried, and `retry-after` is honoured.
- `anthropic.APIConnectionError`, timeouts included: retried.
- Anything else: not retried.

### 4.5 Failures

| What happened | Raised |
| --- | --- |
| 404 whose error type is `not_found_error` | `LLMModelNotFound` |
| Any other status, after retries | `LLMRequestFailed` (status, error type) |
| Connection error or timeout, after retries | `LLMRequestFailed` |
| A 2xx the SDK cannot read | `LLMResponseInvalid` |
| Cut off, refused, no text, not a JSON object | `LLMResponseInvalid` (§4.3) |

Every raise is `from None`. The SDK's exception message can quote the provider's
message, which can quote the request. Our message holds the status and the error
type, read from the exception's parsed body, never from its text.

A refusal that survives the pass's one retry records the user `failed` (N5).

## 5. The reshaped protocol

`cohort.BatchOperations` becomes:

```python
class BatchOperations(Protocol):
    async def stage(self, requests: Sequence[BatchRequest]) -> StagedBatch: ...
    async def create(self, staged: StagedBatch) -> BatchState: ...
    async def state(self, batch_id: str) -> BatchState: ...
    async def download(self, state: BatchState) -> dict[str, LLMResponse | LLMError]: ...
    async def delete(self, batch_id: str | None, file_ids: Iterable[str]) -> None: ...
```

`StagedBatch` is a frozen dataclass in `llm/types.py`: `input_file_id: str | None`
and `requests: tuple[BatchRequest, ...]`.

`ClientFactory` becomes `Callable[[str, str], …]`: provider, then model.

**DeepInfra** (`OpenAICompatBatchClient`), behaviour unchanged:

- `stage` is today's `upload`, returning a handle with the file id and no requests.
- `create(staged)` sends `staged.input_file_id`.
- `delete(batch_id, file_ids)` is today's `delete_files(file_ids)`. It ignores the
  batch id.

**Cohort:**

- `submit` records the row with `provider=settings.recommendation_provider`. It
  stages, records `input_file_id` when the handle has one, creates, then records the
  batch id. It sets `provider_batch_id` on the in-memory row before the commit, as
  it does for `input_file_id`, so `_abandon` knows the batch if that commit fails.
- `_abandon` calls `delete(batch.provider_batch_id, [input file id, if any])` when
  either is known. If that fails, the failed row keeps both ids and no
  `files_deleted_at`.
- `_collect_batch` builds its client from `row.provider` and `row.model`.
- `_delete_files` passes `row.provider_batch_id` and the row's file ids to `delete`.
- The repo's "has something to delete" rule becomes: closed, `files_deleted_at`
  null, and `input_file_id` **or** `provider_batch_id` set. Every DeepInfra row with
  a batch id also has an input file, so no DeepInfra row changes sides.
- `files_deleted_at` keeps its name. For an Anthropic row it is when the batch was
  deleted.
- `GIVE_UP_AFTER` stays 48 hours for both providers. An Anthropic batch has ended by
  24 hours, so the give-up is reached only when its state cannot be read.
- Sets are written with `batch.model`, as today. The rescue uses the current
  provider and model, as today.

`tests/integration/recommendations/test_cohort.py`'s `FakeBatchClient` renames two
methods and takes the new arguments. Its assertions do not change.

## 6. The batch client

`llm/anthropic_batch.py`, class `AnthropicBatchClient`, built with the same
arguments as `AnthropicClient` and on the same limiter. `cohort.client_factory`
builds it for `anthropic`.

Each SDK call takes one token from the `anthropic` budget.

### 6.1 `stage(requests) -> StagedBatch`

No request to the provider. It refuses an empty list, a repeated `custom_id`, more
than 100,000 requests, and a body over 256 MB, with a `ValueError`, as `upload`
does. It returns a handle holding the requests and no file id.

### 6.2 `create(staged) -> BatchState`

One `messages.batches.create`. Each request is
`{"custom_id": …, "params": to_params(…)}`: the same parameters the synchronous
call sends.

Retried only when the request provably did not land: a 429, or a connection that
never opened (the SDK's connection error whose cause is the transport's connect
error or connect timeout). A read timeout or a 5xx is not retried, because a second
create could start a second batch. This is `batch._classify_unlanded`'s rule.

### 6.3 `state(batch_id) -> BatchState`

One `retrieve`. The mapping:

| `processing_status` | `BatchStatus` | terminal |
| --- | --- | --- |
| `in_progress` | `IN_PROGRESS` | no |
| `canceling` | `CANCELLING` | no |
| `ended` | `COMPLETED` | yes |
| anything else | still open, with a warning (NEU-2560 A4) | no |

`raw_status` is the provider's word. `total` is the sum of the five counts,
`completed` is `succeeded`, `failed` is `errored + expired + canceled`. The three
file ids are `None` and `error_codes` is empty.

A status is data, never an exception. A 404 is `LLMRequestFailed`.

### 6.4 `download(state) -> dict[str, LLMResponse | LLMError]`

One `results(state.id)`, read to the end. Per line, by `result.type`:

| Result | Value |
| --- | --- |
| `succeeded` | `read_message(result.message)`: an `LLMResponse`, or the `LLMResponseInvalid` it raised |
| `errored`, error type `not_found_error` | `LLMModelNotFound` |
| `errored`, any other type | `LLMRequestFailed` naming the error type |
| `expired`, `canceled` | `LLMRequestFailed` naming the result type |

A `custom_id` with no line is left out. Values are returned, not raised.

A state that is not terminal raises `LLMRequestFailed` without a request: the
provider has no results until a batch ends.

Collect needs no change for N10. `_settle` marks an `LLMModelNotFound` line
`unanswered`. The rescue's first real-time call then raises `LLMModelNotFound`, and
collect ends as it does for a withdrawn model: one `status=down`, exit 1.

### 6.5 `delete(batch_id, file_ids) -> None`

`file_ids` is ignored. With no `batch_id` there is nothing to do.

1. `retrieve(batch_id)`. A 404 is success: the batch is gone.
2. `ended`: `delete(batch_id)`. A 404 here is success too.
3. `in_progress`: `cancel(batch_id)`, then raise `LLMRequestFailed` ("still
   ending"). The caller retries: collect's delete retry runs every 30 minutes.
4. `canceling`: raise the same error.

### 6.6 `list_batches() -> list[BatchState]`

For the sweep only, and not in `BatchOperations`. One page of
`messages.batches.list(limit=100)`, newest first.

### 6.7 Timeouts and retries

`state`, `delete`, `cancel` and `list` use `CONTROL_TIMEOUT` (60 s) and the normal
retry policy. `create` and `download` use `TRANSFER_TIMEOUT` (120 s). `download` is
a read and is retried whole. A 2xx the SDK cannot read on any of these is
`LLMRequestFailed` (NEU-2560 A11).

## 7. The sweep for unrecorded batches

**An unrecorded batch** is a batch at the provider that no
`app.recommendation_batch` row names. It comes from a create whose answer never
arrived, or from a submit that died between the create and the commit. It holds
every user's taste payload for up to 29 days.

`cohort.sweep(make_sweeper)` runs when `ANTHROPIC_BATCH_SWEEP` is true, whatever the
current provider, so it still runs after a switch back. The jobs build `make_sweeper`
from settings, or pass `None`.

Where it runs, always with the advisory lock held, so no submit is between its
create and its commit:

- in submit, after `_clean_dead_submit`, and again after a failed create;
- in collect, before the open batch is read.

What it does:

1. List one page of the workspace's batches.
2. Drop every id that some row records, whatever the row's status.
3. **More than 3 left: touch nothing.** Log an error with the count, record one
   error-tracker event, and mark the run failed. This is the guard against a key
   from a shared workspace, in the manner of the tombstone floor.
4. Otherwise, for each: call `delete(id, [])` once (§6.5), then insert a `failed`
   row with the provider, the batch id, `request_count` from the provider's counts,
   `model` and `prompt_version` set to `unknown`, and `files_deleted_at` set only if
   the delete succeeded.

A row without `files_deleted_at` makes `outstanding` true, so the batch wait runs
collect every 30 minutes until the delete succeeds. Nothing else is new.

A failed list, a failed insert or the guard in step 3 sets `sweep_failed` on the
result. The run exits 1. Like a failed delete, it holds back no ping and stops
nothing else in the run.

An adopted row has no requests. A collect whose only work is that row's delete
finishes no cohort and pings nothing.

**The constraint the sweep puts on keys.** The key in an environment where the sweep
is on must come from a workspace only tvbf uses. NEU-3018 creates that workspace and
turns the sweep on. A probe run uses a key from another workspace.

**What the sweep does not cover.** A batch that appears at the provider after
submit's second sweep is found by the next submit, up to a week later.

## 8. What the error tracker and the traces see

- `init_sentry` adds `AnthropicIntegration` to `disabled_integrations`. Sentry
  enables it by itself once the SDK is installed, and it reports every exception a
  `messages.create` raises. A user's failed call is deliberately not an event.
- Sentry's `httpx2` integration also enables itself and records a breadcrumb per SDK
  request. `_before_breadcrumb` must cut it to method, status and host, as it does
  for `httpx`.
- SDK tracing is off (N12). The worker runs every job under
  `opentelemetry-instrument`, so a tracer provider is registered and the SDK's beta
  spans would turn themselves on. A Claude call therefore has no span of its own.
  The job's root span stays.
- Logs name batch ids, statuses, error types and counts. `httpx2` logs each
  request's URL at INFO, as `httpx` does. An Anthropic URL holds a batch id at most.

## 9. The probe

`scripts/probe_claude_batch.py`, in the dev container, on the raw SDK. It follows
`scripts/probe_claude_recommendations.py`: the same `--payload <path>:<user uuid>`
arguments, payloads compiled locally with `--dry-run`, nothing written to disk, no
title printed.

Two commands, because a batch ends when the provider ends it and nothing ends it
sooner. No process is held open between them.

- `submit` sends each payload `--runs` times (default 3) as one batch, with UUID
  `custom_id`s derived from the payload's label and the run number. It prints the
  batch id.
- `collect <batch id>` takes the same `--payload` arguments. If the batch has not
  ended it prints the status and counts and exits 2. Once it has ended it prints,
  per request: the result type, the stop reason, whether `parse_suggestions`
  accepted it, the stored-row count as NEU-3016 counted it, and tokens in and out.
  Then totals and the time from creation to end. Then it deletes the batch,
  retrieves it and its results (expecting 404 for both), and says whether the
  deleted id is still listed.
- `submit --bad-model` sends one request naming a model that does not exist, as its
  own batch. It costs nothing. `collect` on it shows how a withdrawn model appears.

**The verdict (first pull request).** Pass: all nine requests `succeeded`, all nine
parse, none cut off, none refused, and both 404s after the delete. On a fail, stop:
write what happened on the ticket and replan. The second pull request does not
start.

**What the bad-model batch decides.** If the create is refused, `create` maps that
refusal to `LLMModelNotFound`. If the line is `errored` with another error type,
§6.4's table takes that type. Record which in the patterns file.

**Second pull request.** The script gains `--via-client`: the same nine requests go
through `AnthropicBatchClient` (stage, create, state, download, delete, then 404).

All real calls in this ticket cost under $1.

## 10. Tests

The SDK is built on `httpx2`, so `respx` does not see its calls. Client tests pass
`http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))`
and assert on the requests the handler received. No test calls Anthropic.

Stubs are built from the SDK's response types and from what the probe printed. Say
in each test module's docstring which shapes were measured and which come from the
documentation.

Each acceptance criterion in §11 that names a test has at least one. Beyond those,
pin:

- `to_params` output is what `create` puts in each batch request.
- `OUTPUT_SCHEMA`'s required fields are the ones `parse_suggestions` reads.
- Both Anthropic clients built with the same rate arguments get one limiter.
- A read timeout on `create` is not retried. A 429 is.
- An unknown `processing_status` is not terminal and logs a warning.
- `stage` refuses an empty list, a repeated `custom_id` and an over-limit list
  without a request.
- No exception message or log line at INFO or above holds a provider's message text
  or a request body. The stubbed error bodies carry a marker string to assert on.
- After `init_sentry`, a `messages.create` that raises produces no Sentry event, and
  an `httpx2` breadcrumb keeps only its host.
- `tests/conftest.py`'s limiter swap covers the two new clients.

Cohort tests, with the fake client and a fake sweeper:

- A submitted row's provider is the setting's. Collect asks the factory for the
  row's provider, not the setting's.
- An Anthropic-shaped batch (no file ids) is submitted, collected and deleted, and
  `files_deleted_at` is set.
- A create that succeeded and a commit that failed leaves a failed row holding the
  batch id, which the delete retry then removes.
- The sweep: nothing unrecorded does nothing; one unrecorded ended batch is deleted
  and adopted with `files_deleted_at`; one in progress is adopted without it and
  `outstanding` turns true; four unrecorded touch nothing and fail the run; with the
  setting off no list call is made.

## 11. Acceptance criteria

Each is checked by the named test, or by the command given.

**First pull request**

1. `scripts/probe_claude_batch.py` exists and `prompt.OUTPUT_SCHEMA` is where both
   probe scripts import the schema from. *Check: `task lint`, `task typecheck`.*
2. One real batch of the nine benchmark requests passes §9's verdict, and the
   bad-model batch's outcome is recorded. *Check: the two `collect` outputs, pasted
   on the pull request. They contain no title.*

**Second pull request**

3. `complete_json` sends the instruction as `system`, the payload as the user
   message, the schema, adaptive thinking, effort `medium` and `max_tokens` 8,192.
   *Test.*
4. The limiter is acquired once per attempt, and the default limiter is the shared
   `anthropic` one. *Test.*
5. A model 404 raises `LLMModelNotFound`. A 500 raises `LLMRequestFailed` after the
   policy's retries. An answer cut off at `max_tokens`, a refusal and an answer with
   no text each raise `LLMResponseInvalid`. *Tests.*
6. `download` returns a result per `custom_id`: an `LLMResponse` for a good line, an
   `LLMResponseInvalid` for a cut-off one, an `LLMRequestFailed` for an errored or
   expired one, an `LLMModelNotFound` for a `not_found_error` one. *Tests.*
7. `delete` treats a 404 as success, deletes an ended batch, and cancels an
   in-progress one and raises. *Tests.*
8. The migration adds `provider` to `app.recommendation_batch`, existing rows read
   `deepinfra`, and `alembic check` is clean. *Check: `task migrate`, then CI's
   `alembic upgrade head && alembic check`.*
9. With `RECOMMENDATION_PROVIDER` unset, the existing pass, submit, collect and
   rescue tests pass with no assertion changed. The only edits are the fake's two
   method names, the factory's arguments and `record_batch`'s provider. *Check: the
   diff of those test files.*
10. The cohort and sweep tests of §10 pass. *Tests.*
11. Locally, with `RECOMMENDATION_PROVIDER=anthropic`:
    `task recommend:weekly -- --user <uuid>` writes a `succeeded` set whose `model`
    is the Claude id. *Check: a query on `app.user_recommendation_set`.*
12. Locally, with the same settings, `task recommend:submit` then
    `task recommend:collect` leave a batch row with `provider = 'anthropic'`,
    `status = 'collected'` and `files_deleted_at` set, a set for each user sent, and
    the batch answering 404 at the provider. *Check: a query, and
    `probe_claude_batch.py collect <id>` reporting 404.*
13. Locally, with `ANTHROPIC_BATCH_SWEEP=true` and a key from a workspace made for
    tvbf: a one-request batch made by the probe (`submit --runs 1`, one payload) is
    adopted by `task recommend:collect`, and after a later collect its row has
    `files_deleted_at` and the batch answers 404. *Check: the collect log, a query,
    the probe.*
14. The probe's `--via-client` run passes §9's verdict. *Check: its output, pasted on
    the pull request.*
15. The documentation is current (§13). *Check: read it.*
16. `task lint`, `task typecheck` and pre-commit pass, and CI is green.

Criteria 2, 11, 12, 13 and 14 need a real key and are done by hand. Criteria 2, 12,
13 and 14 each wait for a batch to end, usually minutes and at most a day. That wait
cannot be removed: no call ends a batch early with its answers. The alternative
weighed was a synchronous call, which NEU-3016 already measured and which says
nothing about a batch.

## 12. Out of scope

- **Production routing, the Coolify variables, the tvbf workspace's production key
  and the privacy page:** NEU-3018.
- **The first production cohort on Claude**, including `files_deleted_at` and the
  404 at the provider for a real cohort: NEU-3019, which validates NEU-3018. No
  validation ticket is needed for this one: every criterion above is checked in one
  sitting.
- **Removing the DeepInfra clients.** Both providers stay, and `DEEPINFRA_API_KEY`
  stays set.
- **Prompt caching.**
- **A fallback model** (N5), **streaming** (N14), **fast mode**.
- **SDK tracing at metadata only.** It would give each Claude call a span with its
  token counts. It is a beta, and is left for a ticket of its own.
- **Reasoning-token and cache-token counts.** `LLMResponse` keeps two counts.
- **The batch wait, `outstanding` and `next_poll`.** Unchanged.
- **Rewriting `scripts/probe_claude_recommendations.py`** beyond the import.

## 13. Documentation

- `.claude/docs/patterns-recommendations.md`: the two clients, the request, the
  read-back, the error mapping, the reshaped protocol, the provider column, the
  sweep and its key constraint, and what the batch probe measured (verdict, time to
  end, tokens, how a withdrawn model appears, whether a deleted batch is listed).
- `.claude/CLAUDE.md`: the module map (`llm/anthropic.py`, `llm/anthropic_batch.py`,
  the changed lines for `llm/batch.py`, `cohort.py`, `synchronous.py`, `prompt.py`,
  `telemetry.py`); the rate-limiter paragraph (three sources; the conftest swap);
  the commands section where it names `DEEPINFRA_API_KEY` or says collect makes no
  provider call when idle (with the sweep on it makes one list call); the `app`
  table list.
- `.claude/docs/architecture-database.md`: the `provider` column.
- `.env.example`: the five variables.
- `CONTEXT.md`: done with this spec (N15).

## 14. Notes for the implementation

- **Order.** Pull request 1 is the probe and the schema move. Run the probe and
  record the verdict before starting pull request 2. Linear will mark the ticket
  Merged when the first one merges; that is expected.
- **Before merging pull request 2**, check that the Prefect UI shows no `tvbf-` run
  `Running`. The worker's revision check refuses any run between the API's migration
  and the worker's redeploy.
- **Read the SDK, do not guess.** The installed version is 2.20.0. Take every
  method, parameter and exception attribute from its source or its documentation:
  the error type on an `APIStatusError`'s body, the shape of a batch result line,
  the paginator's first page.
- **The migration** adds the column with a default to fill existing rows, makes it
  `NOT NULL`, adds `ck_recommendation_batch_provider`, then drops the default.
  `recommendation_batch_repo` owns the vocabulary, as it owns the other two, and
  `record_batch` takes the provider as a required argument.
- `client._parse_object`, `batch._classify_unlanded`'s rule, `CONTROL_TIMEOUT` and
  `TRANSFER_TIMEOUT` are shared. Make them public or move them; do not copy them.
- `LLMRequestFailed`, `LLMResponseInvalid` and `LLMModelNotFound` have docstrings
  written for DeepInfra. Add a sentence to each for the Anthropic case.
- **Dependencies.** `task deps:remove -- anthropic` from the dev group,
  `task deps:add -- anthropic`, then `task build`.
- **Keys.** A key never goes into the chat or the shell history. It goes in the
  gitignored local env file, and is revoked when the checks are done.
