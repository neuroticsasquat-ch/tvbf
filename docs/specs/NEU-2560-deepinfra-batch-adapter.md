# NEU-2560 — A DeepInfra batch adapter

**Ticket:** [NEU-2560](https://linear.app/neuroticsasquatch/issue/NEU-2560/add-a-deepinfra-batch-adapter)
**Project:** tvbf: Prefect Adoption · M3, The batch · child of NEU-2550
**Blocked by:** [NEU-2558](https://linear.app/neuroticsasquatch/issue/NEU-2558/probe-a-deepinfra-batch-for-json-mode-and-answer-quality) (the probe; verdict pass, 2026-11-28)
**Blocks:** [NEU-2562](https://linear.app/neuroticsasquatch/issue/NEU-2562/submit-the-weekly-cohort-as-a-batch-and-collect-it) (submit and collect, the adapter's first caller)
**Repo:** `tvbf`, backend only. No migration, no route, no API model, no frontend half.
**Project spec:** `docs/specs/tvbf-prefect-adoption-project-spec.md` §4.14, item 2
**Written:** 2026-11-28

`src/tvbf/llm/` can make one synchronous chat-completions call. It cannot upload a
file, create a batch, read a batch's state, download its output or delete its files,
so the weekly pass cannot reach DeepInfra's batch price.

This spec adds those five operations as a **batch client** in `llm/batch.py`. It fixes
what the ticket left open: how failures map onto the package's error taxonomy, the
file expiry, and whether there is a cancel operation. Nothing calls the adapter yet;
NEU-2562 is the caller.

---

## 1. What is fixed elsewhere and not re-opened

From the ticket, the milestone and the project spec:

- Five operations: upload a file, create a batch, read its state, download its
  output, delete its files.
- Three provider files per batch: the input file, the output file and an error file.
  The provider creates the error file even when no request failed (the probe).
- Shapes are parsed in `llm/api_payloads.py`, as every upstream payload is.
- Token counts are read per line, never from the batch-level `usage`.
- Every call draws on the shared DeepInfra rate budget.
- The base URL stays a constant in `llm/registry.py`. The model id stays config.
- Both creates carry a short expiry, as a second line behind deletion.
- `httpx` only. No second provider client library.
- One user per request. A batch is a file of one-user requests.

The milestone's Shared contracts still say "Port, do not build first". The project
spec's amended D6 and the ticket replaced that on 2026-11-28: the adapter is built
here.

## 2. Decisions made in this spec

| # | Decision | Rejected |
| --- | --- | --- |
| A1 | **No cancel operation.** No caller in NEU-2562, 2563 or 2564 needs one. A batch ends by itself inside 24 hours. | Cancel with no caller; cancel plus list-batches for an orphan sweep. |
| A2 | **Retries are split by safety** (§5). Read, download and delete use the existing policy. Upload and create retry only when the request provably did not land. | One policy for all five: a retried upload or create can orphan a file or start a second batch. |
| A3 | **A batch's state is data, never an exception** (§4.3). `failed`, `expired` and `cancelled` are returned like `completed`. | Raising on a failed or non-completed batch: collect must still read an expired batch's output and delete files. |
| A4 | **An unknown status is "still open", with a warning.** | Raising: every poll would fail until a fix ships, with a healthy batch uncollected. |
| A5 | **Download classifies each line** (§4.4): an `LLMResponse`, or an `LLMError` that is returned, not raised. | Returning raw lines for the job to map; raising on the first bad line. |
| A6 | **Download reads the output file and the error file** and merges them by `custom_id`. | Output only: the reason a request failed would never be seen. |
| A7 | **A `DELETE` that answers 404 is a success** (§4.5). | 404 as a failure: a partly failed delete could never be finished by retrying. A confirming `GET` after each delete. |
| A8 | **Both expiries are 48 hours**, one constant, not a setting. | 72 hours, 7 days, a setting. |
| A9 | **Upload takes `(custom_id, Prompt)` pairs** and builds the JSONL itself through `_to_wire`. | Ready-made bytes from the caller; one combined submit operation. |
| A10 | **A separate client class in `llm/batch.py`**, on the same budget. | Five more methods on `OpenAICompatClient`; module-level functions. |
| A11 | **An unreadable 2xx body on a control call is `LLMRequestFailed`** (§6). `LLMResponseInvalid` keeps one meaning: a model's answer that cannot be believed. | `LLMResponseInvalid` (its "retry once" rule would repeat a create); a new `LLMBatchError`. |
| A12 | **"Batch" enters the glossary** (`CONTEXT.md`, Recommendations). | "Provider batch"; defining "cohort" here, which is NEU-2562's to define. |

## 3. Where the code lives

```
src/tvbf/llm/
  batch.py          # new: OpenAICompatBatchClient and its five operations
  api_payloads.py   # + the file, batch, deletion and output-line shapes
  types.py          # + BatchRequest, BatchStatus, BatchState
  client.py         # the read-a-completion steps become one shared function
  __init__.py       # re-exports, in the `x as x` form
tests/unit/llm/
  test_batch.py     # new
```

**The shared read-back.** `complete_json` reads an envelope in four steps:
`ChatCompletion` validation, `_message_content`, `_usage_or_zero`, `_parse_object`.
A batch line's `body` must be read by the same steps. Move them into one function in
`client.py` (for example `read_completion(body) -> LLMResponse`, raising
`LLMResponseInvalid`), and have `complete_json` call it. `batch.py` imports it.
`complete_json`'s behaviour and its existing tests must not change.

**The class.** `OpenAICompatBatchClient` is an async context manager, constructed as
`OpenAICompatClient` is: `provider`, `api_key`, `model`, `rate_calls`, `rate_window`,
optional `limiter`, optional `policy`. It refuses a missing key or model with the same
`ValueError`s. It builds its limiter through `client._budget` and `SOURCE`, so both
clients hold the same `get_rate_limiter` cache entry and therefore one lease on the
`deepinfra` row. The base URL comes from `base_url_for(provider)`.

The model is held by the client, as in the chat client. DeepInfra allows one model
per file, and every request line carries this one.

## 4. The five operations

Names below are the intended ones. The implementer may adjust a name, not a contract.

### 4.1 `upload(requests) -> str`

Takes a sequence of `BatchRequest(custom_id: str, prompt: Prompt)` and returns the
input file's id.

- Each line is
  `{"custom_id", "method": "POST", "url": "/v1/chat/completions", "body": _to_wire(model, prompt)}`,
  encoded with `ensure_ascii=False`, one line per request, UTF-8.
- Because the body comes from `_to_wire`, JSON mode, `max_tokens` and the `"json"`
  guard are the synchronous call's own. An `UnsupportedPromptError` propagates before
  anything is sent.
- **Refused before any request is made**, with a `ValueError`: an empty sequence; a
  repeated `custom_id`; more than 50,000 requests; a file over 200 MB. Both limits are
  DeepInfra's documented ones and are named constants.
- The request is multipart: `file` under a fixed, non-identifying filename
  (`requests.jsonl`), `purpose=batch`, `expires_after[anchor]=created_at`,
  `expires_after[seconds]=<expiry>`.
- `custom_id` is opaque to the adapter. What it holds is NEU-2562's decision.

### 4.2 `create(input_file_id) -> BatchState`

`POST /batches` with `input_file_id`, `endpoint: "/v1/chat/completions"`,
`completion_window: "24h"` and
`output_expires_after: {"anchor": "created_at", "seconds": <expiry>}`. No `metadata`.
Returns the new batch's state (§4.3), so the caller can record its id.

If `create` fails after `upload` succeeded, the input file is still at the provider.
Deleting it is the caller's job, with `delete_files([input_file_id])`. The adapter
does not combine the two calls (A9), so the caller can record the file id first.

### 4.3 `state(batch_id) -> BatchState`

`GET /batches/{batch_id}`. Returns a frozen dataclass in `llm/types.py`:

| Field | Meaning |
| --- | --- |
| `id` | The batch id. |
| `status` | A `BatchStatus` member, or `None` for a status the adapter does not know. |
| `raw_status` | The provider's status string, always. |
| `terminal` | True for `completed`, `failed`, `expired`, `cancelled`. |
| `input_file_id`, `output_file_id`, `error_file_id` | As the provider reports them. The last two are `None` until written. |
| `total`, `completed`, `failed` | `request_counts`, zero when absent. |
| `error_codes` | The `code` of each entry in `errors.data`, for a batch whose input failed validation. Codes only. |
| `file_ids` | A property: the non-null file ids, input first. This is what `delete_files` takes. |

`BatchStatus` has the eight documented values: `validating`, `in_progress`,
`finalizing`, `completed`, `failed`, `expired`, `cancelling`, `cancelled`.

- **No status raises** (A3). A `failed`, `expired` or `cancelled` batch is a state the
  caller reads. `state` raises only when the read itself failed (§6).
- **An unknown status** (A4) gives `status=None`, `terminal=False`, and one warning
  log line naming the raw status. The window ends the batch either way.
- File ids are read from the batch object. They are never derived as
  `<batch id>_output`; that naming is the probe's observation, not a contract.

### 4.4 `download(state) -> dict[str, LLMResponse | LLMError]`

Reads `state.output_file_id` and `state.error_file_id`, whichever are set, through
`GET /files/{id}/content`, and returns one result per `custom_id` (A5, A6).

- Calling it on a state that is not terminal is a programming error: `ValueError`.
- A terminal state with neither file (a batch that failed validation) returns `{}`.
- A `custom_id` that appears in neither file is **absent** from the result. The
  caller knows what it sent and treats absence as unanswered. This is how an expired
  batch's unfinished requests show up: DeepInfra's docs do not say where they go.

Each line is parsed through a `BatchLine` shape and classified:

| The line | The result |
| --- | --- |
| `error` is null, `response.status_code` is 200, `body` reads through the shared read-back | `LLMResponse`, with that line's own token counts |
| The same, but the read-back raises | that `LLMResponseInvalid` |
| `error` is set, or `response` is null, or `status_code` is not 200 | `LLMRequestFailed`, naming the status and the error code |
| The same, and the error code is `model_not_found` | `LLMModelNotFound` |

Errors are **returned in the mapping, not raised**, so one bad line never costs the
others. Collect then dispatches as the pass does today: `LLMResponseInvalid` is the
one-retry case, `LLMRequestFailed` is an unanswered request, `LLMModelNotFound` is
the deployment's.

Edge rules:

- A line that does not decode as JSON, is not an object, or has no `custom_id` cannot
  be attributed. It is skipped with a warning that carries a count and nothing else.
- If the same `custom_id` has both an answer and an error, the answer wins. If it has
  two of the same kind, the first wins and a warning is logged.
- A failed line's error code may sit in `error.code` or in `response.body.error.code`.
  Read both, `error` first.
- Files are read whole into memory. A cohort's file is kilobytes per user; the
  200 MB limit is not a real size here.

`download` itself raises only when a file could not be fetched (§6).

### 4.5 `delete_files(file_ids) -> None`

`DELETE /files/{id}` for each id given. The caller passes `state.file_ids`, which is
the input, output and error file once a batch is terminal, or a bare input file id
after a failed `create`.

- **Success for one file** is a 2xx whose body says `deleted: true`, **or a 404**
  (A7). A 404 means the file is already gone: an earlier attempt removed it, or it
  expired.
- **Failure** is any other status, a 2xx with `deleted` false or missing, or a
  transport error once the retries are spent.
- **Every file is attempted**, even after one fails. If any failed, the call raises
  one `LLMRequestFailed` naming the file ids still in place. File ids are not
  sensitive. Returning normally means every file is gone.
- No confirming `GET`. The probe measured that `deleted: true` is honest.
- What DeepInfra answers to a second `DELETE` of the same file is not documented, so
  the 404 rule is tested against a stubbed response. It is the rule that makes
  NEU-2562's "tried again on the next collect" able to finish.

## 5. Expiry, pacing, retries and timeouts

**Expiry.** `BATCH_FILE_EXPIRY_SECONDS = 172_800` (48 hours), a module constant used
for both `expires_after` and `output_expires_after`. It is the 24-hour window plus a
day for collect to be late. DeepInfra accepts 3,600 to 2,592,000 and defaults to 30
days. If collect is more than a day late on a batch that finished at the last minute,
the output is gone and those users go to the synchronous side: that costs money, not
correctness.

**Pacing.** Every HTTP attempt acquires the limiter first, a retry included, as
`OpenAICompatClient._post` does. A budget that cannot be reached is
`LLMRequestFailed`: `DatabaseRateLimiter` fails closed, and that must stay inside the
taxonomy.

**Retries** (A2), all through `retry.call_with_retry` and the client's `policy`:

| Operation | Retried on |
| --- | --- |
| `state`, `download`, `delete_files` | The existing rule: any transport error, and 408, 409, 429, 5xx. |
| `upload`, `create` | Only a failure that proves the request did not land: a 429, or a connection that never opened (`httpx.ConnectError`, `httpx.ConnectTimeout`). |

A read timeout or a 5xx on `upload` or `create` raises at once. The request may have
landed, and a second attempt could leave an orphan file or start a second batch. The
48-hour expiry is what covers an orphan.

**Timeouts.** `RetryPolicy.timeout` (150 s) was measured for a chat call and does not
apply. The adapter sets its own per call, as the probe did: 60 s for `create`, `state`
and a delete, 120 s for `upload` and a file download. Named constants.

## 6. Failures of a call

| What happened | Raised |
| --- | --- |
| A non-2xx status once retries are spent (a refused upload, a rejected create, an unknown batch id) | `LLMRequestFailed("<status> from the model provider (<code>)")` |
| A 404 whose error code is `model_not_found`, on any call | `LLMModelNotFound`, by the existing `_model_is_not_served` test |
| A transport error once retries are spent | `LLMRequestFailed` |
| The rate budget could not be reached | `LLMRequestFailed` |
| A 2xx whose body is not the expected shape: no file id, no batch id or status, not JSON (A11) | `LLMRequestFailed` |
| A prompt without the word "json" | `UnsupportedPromptError`, before anything is sent |
| Bad input to `upload`, or `download` on an open batch | `ValueError`, before anything is sent |

`LLMRequestFailed` carries the rule "the caller must not retry". That is the rule a
create needs when its answer was unreadable: a batch may exist. `LLMResponseInvalid`
is never raised by a control call. It appears only as a value in `download`'s result.

**What may be logged or put in an exception message.** Statuses, the provider's
error **codes**, file ids, batch ids and counts. Never the provider's error
**message** text, a request line, a response body or the model's answer. The text of
a 4xx on upload can quote a request line, which is a user's watch history, and a
`model_not_found` message names the model. An exception message reaches the error
tracker, and so does a log line at INFO or above (NEU-2545). A provider error body
may be logged at DEBUG, truncated, as `complete_json` does today.

## 7. Shapes in `llm/api_payloads.py`

All extend `_Upstream`, so unknown keys are ignored. Narrow on purpose.

- **File object:** `id`.
- **Batch:** `id`, `status`, `input_file_id`, `output_file_id`, `error_file_id`,
  `request_counts` (`total`, `completed`, `failed`, each defaulting to 0), `errors`
  (`data`: a list of the existing `ProviderError`, so `code` only). `id` and `status`
  are required: a body without them fails validation, which is A11's case.
- **File deletion:** `id`, `deleted` (defaulting to false).
- **Output line:** `custom_id` (optional, so a line without one reaches the skip
  rule), `response` (`status_code`, `body`; nullable), `error` (`ProviderError`,
  nullable). `body` is left untyped and handed to the shared read-back, which
  validates it as `ChatCompletion` unchanged.

The batch-level `usage` is not modelled. It reported zero reasoning tokens while each
line reported its own, so nothing may read it.

## 8. Tests

`tests/unit/llm/test_batch.py`, with `respx`, an in-process `RateLimiter` and
`RetryPolicy(max_retries=0)` unless a test is about retries, as `test_client.py`
does. No test calls DeepInfra.

**Stubbed, not recorded.** The probe printed only a type-level line shape and kept no
raw response, by design. Stubs are built from that shape and from DeepInfra's docs
(read 2026-11-28). The failed-line shape, the expired batch and the 404 on a second
delete come from the docs or from this spec's rules, not from a measurement. Say so in
the test module's docstring.

Each acceptance criterion in §9 has at least one test. Beyond those, pin:

- `complete_json`'s existing tests pass unchanged after the read-back is shared.
- Both clients built with the same rate arguments get the same limiter object.
- An unknown status is not terminal and logs a warning.
- `upload` refuses an empty list, a repeated `custom_id` and an over-limit file
  without making a request.
- A read timeout on `create` is not retried; a 429 is.
- No exception message or log line at INFO or above contains a provider error
  message or a request body.

## 9. Acceptance criteria

1. `upload` sends one JSONL line per request, each body equal to
   `_to_wire(model, prompt)`, with `purpose=batch`, and returns the file id.
2. `create` sends the input file id, the chat endpoint and the 24-hour window, and
   returns a `BatchState` carrying the new batch's id.
3. **The upload carries `expires_after` and the create carries
   `output_expires_after`, both `created_at` and 172,800 seconds.**
4. `state` returns a `BatchState` for each of `completed`, `failed`, `expired` and an
   open status, with the right `terminal`, file ids and counts, and raises for none of
   them.
5. `download` on a completed batch returns an `LLMResponse` per `custom_id`, with
   each line's own token counts.
6. **`download` on a batch that expired with some requests unanswered** returns the
   answered ones, returns an `LLMRequestFailed` for each one the error file names,
   and leaves out any `custom_id` in neither file.
7. A line whose body cannot be believed is an `LLMResponseInvalid` in the result, and
   the other lines are still returned.
8. **`delete_files` on a terminal batch's `file_ids` calls `DELETE` for the input, the
   output and the error file.**
9. **A `DELETE` the provider refuses raises `LLMRequestFailed`** naming that file, and
   the other files were still attempted. A `DELETE` that answers 404 is a success.
10. **Each of the five operations acquires the DeepInfra rate limiter** before its
    request, and the default limiter is the shared `deepinfra` one.
11. A refused upload (a 4xx) raises `LLMRequestFailed` without the provider's message
    text; a 404 `model_not_found` raises `LLMModelNotFound`.
12. A 2xx with an unreadable body on a control call raises `LLMRequestFailed`.
13. `.claude/docs/patterns-recommendations.md` describes the adapter: the five
    operations, the split retry rule, the error mapping, the 48-hour expiry, and what
    it takes from the probe script (the request-line shape, the multipart fields, the
    create body, the file-id fields, codes-never-text). `.claude/CLAUDE.md`'s module
    map lists `llm/batch.py`.
14. `ruff check`, `ruff format --check`, `pyright` and the full `pytest` suite pass.

## 10. Out of scope

- **Submit and collect**, the table of open batches, what a `custom_id` holds, and
  the `outstanding` line: NEU-2562.
- **The synchronous rescue** of unanswered requests and the one retry: NEU-2563.
- **The wait:** NEU-2564. The adapter has no polling loop; `state` is one read.
- **Cancel and list-batches** (A1). A cancel by hand is a `curl`.
- **A sweep for orphan files or batches** the app never recorded. The expiry is the
  only cover for those.
- **Reasoning-token and cached-token counts.** `ChatUsage` keeps two counts today and
  this ticket does not widen it.
- **A new setting.** The adapter reads no configuration beyond what the chat client
  already takes.
- **`scripts/probe_deepinfra_batch.py`.** It stays as the record of the probe and is
  not rewritten onto the adapter.

## 11. Notes for the implementation

- The probe script is the starting point for the wire calls: `upload`, `create_batch`,
  `file_text`, `files_of` and `deleted_flag` show each request and what came back.
  Its `refuse_unless_ok` and `provider_code` are the codes-never-text rule in
  miniature.
- `client._model_is_not_served`, `client._budget` and `client.SOURCE` are imported by
  `batch.py`. If importing private names across modules reads badly, make them public
  in `client.py`; do not copy them.
- `LLMRequestFailed`'s and `LLMResponseInvalid`'s docstrings in `types.py` describe a
  single call. Add a sentence to each for the batch case: the first is also what a
  failed line and an unreadable control answer are; the second can now arrive as a
  value from `download`.
- `llm/__init__.py`'s docstring says the package knows "how to ask a model for JSON".
  That stays true: a batch is the same question, asked later.
- No ADR. Nothing here is hard to reverse, and ADR-0016 with the project spec's D6
  already records why the batch is built in this repository.

References: `docs/specs/tvbf-prefect-adoption-project-spec.md` §4.14; the probe's
verdict in `.claude/docs/patterns-recommendations.md`; DeepInfra's batch docs at
`docs.deepinfra.com/batch/` (read 2026-11-28); the analysis comment on NEU-2411.
