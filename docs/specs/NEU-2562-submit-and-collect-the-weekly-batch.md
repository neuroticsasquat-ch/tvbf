# NEU-2562 — Submit the weekly cohort as a batch and collect it

**Ticket:** [NEU-2562](https://linear.app/neuroticsasquatch/issue/NEU-2562/submit-the-weekly-cohort-as-a-batch-and-collect-it)
**Project:** tvbf: Prefect Adoption · M3, The batch · child of NEU-2550
**Blocked by:** [NEU-2560](https://linear.app/neuroticsasquatch/issue/NEU-2560/add-a-deepinfra-batch-adapter) (the batch adapter; merged 2026-11-29)
**Blocks:** NEU-2563 (the synchronous side), NEU-2564 (the wait), NEU-2565 (the deadman and the privacy policy)
**Repo:** `tvbf`, backend only. One migration. No route, no API model, no frontend half.
**Project spec:** `docs/specs/tvbf-prefect-adoption-project-spec.md` §4.14, item 3
**Written:** 2026-11-28

The weekly pass calls the model once per user and waits for each answer, at the
real-time price. The batch adapter exists (`llm/batch.py`) and nothing calls it.

This spec adds three commands that use it:

- **submit** compiles a payload for each user who needs a call, sends them as one
  batch, and records the batch and its requests;
- **collect** reads a finished batch, writes each user's set through the path a
  synchronous call uses, and deletes the provider's files;
- **outstanding** prints one JSON line saying whether collect has work and when to
  look next.

**Merging this changes nothing in production.** The three commands are new modules
that nothing schedules. `python -m tvbf.jobs.weekly_recommendations` stays the
synchronous pass and stays the scheduled command until NEU-2564 changes the
deployments table.

---

## 1. What is fixed elsewhere and not re-opened

From the ticket, the milestone's shared contracts and the project spec:

- One user per request. A batch is a file of one-user requests.
- The hash gate and the generation floor decide who needs a call, as today.
- Collect reads each answer through the parse, resolve and write path the
  synchronous pass uses.
- Collect deletes the provider's input, output and error files once results are
  written, and records when. A delete that fails is tried again on the next collect.
- The advisory lock is held during submit and during collect, and not while a batch
  is out.
- `outstanding` is read-only, takes no lock, and prints one JSON line. A flow never
  reads the app's tables.
- `--user` and the admin trigger stay synchronous and do not submit.
- The adapter is NEU-2560's, as shipped: `upload`, `create`, `state`, `download`,
  `delete_files`, with a batch's status as data and a line's failure as a value.

Not in this ticket: any synchronous call from collect (NEU-2563); the Prefect wait
and the change to the deployments table (NEU-2564); every deadman ping and the
privacy policy (NEU-2565).

## 2. Decisions made in this spec

| # | Decision | Rejected |
| --- | --- | --- |
| B1 | **Three new no-argument job modules**, nothing scheduled changes at merge (§3). | The bare weekly command becoming submit at this merge: a batch would sit uncollected until NEU-2564. Subcommands on one module: the deployments table runs `python -m <module>` with no arguments. |
| B2 | **Two new tables, and no set while a request is out** (§4). Collect writes the set through `write_set`. | A `pending` set status: it breaks "superseded, never mutated" and adds a status every reader must ignore. One batch row with its users in JSONB: no per-user foreign key. |
| B3 | **A request row's `compiled_payload` is cleared when the request is settled** (§4.2). | Keeping it for good: two permanent copies of every payload. Deleting settled rows: nothing would say which batch a set came from. |
| B4 | **An answer that parses but cannot be believed is written as a set, and its request is marked `unbelievable`** (§6.4). NEU-2563's retry writes a newer set only if it is better. | Holding the answer on the request row; discarding it. |
| B5 | **At most one batch is open.** Submit that finds one logs and exits 0 (§5). | Exit 1: a false alarm for a second hand-run. Several open batches. |
| B6 | **A failed submit drops its requests and exits 1** (§5.3). No set is written; the hash gate picks the users up at the next submit. | Leaving the cohort for the synchronous side at the real-time price. A `failed` set per user. |
| B7 | **Collect gives up on a batch 48 hours after submit** (§6.2), the adapter's `BATCH_FILE_EXPIRY_SECONDS`. | The 24-hour window; never. |
| B8 | **The poll grid is 5, 15 and 30 minutes by the batch's age** (§7.2). | A flat 15 or 5 minutes. |
| B9 | **The `outstanding` line has four fields and no lock field** (§7.1). | `blocked_by`: a collect that finds the lock held already exits 0. A request count: a user count in Prefect's logs. |
| B10 | **A request whose user got a succeeded set after the batch was submitted is `superseded`** (§6.4). The synchronous pass does not look at open batches. | Writing the older answer anyway. Making a synchronous turn skip a user with a request out. |
| B11 | **Collect filters with the never-recommend set as it is at collect** (§6.4). | The set as of submit, stored on the request row. |
| B12 | **A request's `custom_id` is the request row's id**, a random UUID. The provider never holds a user id. | The user's id. |
| B13 | **A request whose reading raises gets a `failed` set and is settled** (§6.4). | Leaving it pending: one user would hold a cohort's files at the provider for two days. Marking it `unanswered`: a second paid call for an answer the batch gave. |
| B14 | **Collect exits 1 when a failure left work undone** (§6.6). The failure-fraction rule is NEU-2565's. | 1 only on a crash. |
| B15 | **The shared answer path moves to `recommendations/answer.py`** with no behaviour change (§3). | New code importing a job module's private names. Everything in the job module. |
| B16 | **Submit treats the users it does not send as the pass does** (§5.1). **Cohort** means the users one submit sends. | Cohort as every user walked. Writing below-floor rows at collect. |
| B17 | **A `submitting` row seen by a process that holds the lock is a dead submit** (§5.4). Submit and collect both clean it. | Only the next submit. An age heuristic. |

No ADR. Nothing here is hard to reverse, and ADR-0016 with the project spec's D6
already records why the batch is built in this repository.

## 3. Where the code lives

```
src/tvbf/recommendations/
  answer.py        # new: the shared read-an-answer path, moved from the job module
  cohort.py        # new: submit, collect, the outstanding read, the poll grid
src/tvbf/app/
  models.py        # + RecommendationBatch, RecommendationBatchRequest
  repos/recommendation_batch_repo.py   # new: both tables, both state vocabularies
src/tvbf/jobs/
  recommendations_submit.py       # new, thin: python -m tvbf.jobs.recommendations_submit
  recommendations_collect.py      # new, thin
  recommendations_outstanding.py  # new, thin
  weekly_recommendations.py       # imports from answer.py; otherwise unchanged
migrations/versions/<rev>_add_recommendation_batch.py
```

`push/delivery.py` and its two job modules are the precedent: the logic is in a
package module, and each job module parses nothing, sets up logging and the error
tracker, and returns an exit code.

**`recommendations/answer.py`** takes, with their docstrings:

- the believability thresholds (`UNBELIEVABLE_UNRESOLVED_FRACTION`,
  `IGNORED_EXCLUSION_FRACTION`, `MIN_JUDGED_SUGGESTIONS`);
- `_Attempt`, `_Resolved`, `_resolve_all`, `_unresolved_label`, under public names;
- a new function that is the tail of today's `_attempt`: an `LLMResponse` and a
  never-recommend set in, an attempt out (`parse_suggestions`, then resolution);
- a new function that is the tail of today's `_generate_for_user`: an attempt in,
  one `write_set` call and the two summary log lines out, returning the set's status.

Two changes of signature make the move possible, and neither changes behaviour:

- Resolution takes `excluded_show_ids: frozenset[int]`, not a `TastePayload`. The
  synchronous pass passes `payload.excluded_show_ids`, as it reads today.
- The write takes `payload_hash`, `compiled_payload`, `prompt_version` and `model` as
  arguments. The synchronous pass passes what it compiled; collect passes what the
  request and batch rows hold.

`weekly_recommendations.py` keeps `_ask`, the pass, the lock and the CLI. **Its
existing tests pass unchanged**; a test that imports a moved name is updated to the
new import and nothing else.

`ADVISORY_LOCK_KEY` and `_advisory_lock` stay in `weekly_recommendations.py`, where
`deploy_gate.py` imports the key from. `cohort.py`'s callers take the lock through
that same context manager (make it public rather than importing an underscore name).

## 4. The two tables

Both in the `app` schema. Every constraint and index is named in `app/models.py`,
so `create_all` and Alembic agree. `recommendation_batch_repo.py` owns the two
state vocabularies its check constraints mirror, as `connection_request_log_repo.py`
does for its outcomes.

### 4.1 `app.recommendation_batch`

One row per submit that got as far as recording itself.

| Column | Type | Meaning |
| --- | --- | --- |
| `id` | uuid, PK | Ours. |
| `status` | text, checked | `submitting`, `open`, `collected` or `failed`. |
| `model`, `prompt_version` | text, not null | What every request in the file was built with. Collect writes sets with these, not with what the code holds on the day it runs. |
| `request_count` | integer, not null | How many requests the file held. Kept because request rows can go (an account deletion, a failed submit). |
| `input_file_id` | text, null | Recorded as soon as the upload returns. |
| `provider_batch_id` | text, null | Recorded as soon as the create returns. |
| `output_file_id`, `error_file_id` | text, null | Recorded when collect first sees the batch terminal, before any download. |
| `provider_status` | text, null | The provider's raw status as last read. For a person; nothing branches on it. |
| `created_at` | timestamptz, default `now()` | When submit recorded the row. The clock for the poll grid, the give-up rule and `superseded`. |
| `submitted_at` | timestamptz, null | When the create returned. |
| `closed_at` | timestamptz, null | When the row left `submitting`/`open`. |
| `files_deleted_at` | timestamptz, null | When `delete_files` returned for every file this row names. |

- `ck_recommendation_batch_status` checks the four values.
- **`uq_recommendation_batch_one_open`**: a unique index on a constant expression,
  `WHERE status IN ('submitting', 'open')`. It is what makes "at most one open batch"
  (B5) a property of the table and not of the code that checks first.

The statuses:

- **`submitting`**: recorded, not yet created at the provider. Lives for seconds,
  inside a submit that holds the lock.
- **`open`**: created at the provider and not yet collected.
- **`collected`**: every request has been read. Files may still be waiting for a
  delete.
- **`failed`**: the submit did not produce a batch (§5.3, §5.4).

A row **has files to delete** when `status IN ('collected', 'failed')`,
`input_file_id IS NOT NULL` and `files_deleted_at IS NULL`.

### 4.2 `app.recommendation_batch_request`

One row per user in a batch.

| Column | Type | Meaning |
| --- | --- | --- |
| `id` | uuid, PK | The request's `custom_id` in the uploaded file (B12). |
| `batch_id` | uuid, FK `recommendation_batch.id`, `ON DELETE CASCADE` | |
| `user_id` | uuid, FK `app.user.id`, `ON DELETE CASCADE` | |
| `state` | text, checked, default `pending` | See below. |
| `payload_hash` | text, not null | The hash of the payload that was sent. |
| `compiled_payload` | jsonb, null | The payload that was sent, `json.loads(payload.json)`, as a set stores it. NULL once cleared (B3). |
| `set_id` | uuid, null, FK `user_recommendation_set.id`, `ON DELETE SET NULL` | The set collect wrote for this request, if it wrote one. |
| `read_at` | timestamptz, null | When the request left `pending`. |

- `ck_recommendation_batch_request_state` checks the six values.
- `uq_recommendation_batch_request_batch_user` on `(batch_id, user_id)`.
- `ix_recommendation_batch_request_user_id`, for the cascade from `app.user`.

The states:

| State | Meaning | Set written | Payload |
| --- | --- | --- | --- |
| `pending` | Out at the provider. | no | kept |
| `answered` | The batch answered and the answer was believed. **Settled.** | `succeeded` or `no_matches` | cleared |
| `superseded` | The user got a succeeded set after the batch was submitted (B10). **Settled.** | no | cleared |
| `failed` | Reading the answer raised (B13). **Settled.** | `failed` | cleared |
| `unanswered` | The batch ended without a usable line for this request. **Left for the synchronous side.** | no | kept |
| `unbelievable` | A line arrived that cannot be believed. **Left for the synchronous side.** | `succeeded` or `no_matches` if it parsed; none if it did not | kept |

**These six are NEU-2563's contract.** Its rescue acts on `unanswered` and
`unbelievable` rows, and adds whatever state it needs to say it has dealt with one.
Two facts it must know:

- `compiled_payload` is JSONB, so it does **not** hold the canonical bytes the hash
  was taken over. A retry that must send the same prompt recompiles or re-serialises
  through `payload.to_canonical_json`'s rules; it does not `json.dumps` this column.
- An `unbelievable` row with a `set_id` already has its first answer stored as that
  set. "Keep the better of the two" is then: write a second set only if it has more
  rows. A set is superseded, never mutated.

**Clearing (B3).** `compiled_payload` becomes NULL in the transaction that settles
the request. A row left for the synchronous side keeps it until NEU-2563 settles it.
As a backstop that holds without NEU-2563: when submit records a new batch, it
clears the payload of every `unanswered` or `unbelievable` row of earlier batches.
The new walk covers those users.

### 4.3 Around the tables

- **Account deletion** removes a user's request rows by the cascade. The copy of
  their payload in a file at the provider stays until collect deletes the batch's
  files, at most 48 hours after submit. NEU-2565 words the privacy policy.
- **`scripts/refresh_db.sh`** truncates both tables in its anonymisation step, with
  `user_recommendation_set`: a request row can hold a watch history, and a batch row
  restored locally would name a production batch.
- **No new schema**, so the five hand-maintained schema lists do not change.
- **No API model changes**, so `task fe:generate` has nothing to write.

## 5. Submit

`python -m tvbf.jobs.recommendations_submit` (`task recommend:submit`). No arguments.

Before the lock, in this order, each exiting 1: the revision check
(`refuse_on_revision_mismatch(None)`); `RECOMMENDATION_MODEL` and
`DEEPINFRA_API_KEY` both set. It pings nothing (NEU-2565).

Under the advisory lock. If the lock is held, log and exit 0.

1. **Clean a dead submit** if a `submitting` row exists (§5.4).
2. **If a batch is `open`, log that one is open and exit 0** (B5). Nothing is
   compiled and nothing is sent.
3. **Walk every user**, oldest account first (`user_repo.list_ids`), one session per
   user, sequentially. No model is called, so there is no pool (§5.1).
4. **If nobody needs a call**, log and exit 0. No batch row is written.
5. **Record**, in one transaction: a `submitting` batch row with `model`,
   `prompt_version` and `request_count`, and one `pending` request row per user with
   its hash and payload. Clear the payloads of earlier batches' left-over rows
   (§4.2). Commit.
6. **Upload** `BatchRequest(custom_id=str(request.id), prompt=build_prompt(payload.json))`
   for each request. Record `input_file_id`. Commit.
7. **Create** the batch. Record `provider_batch_id`, `provider_status`,
   `submitted_at`, and `status = 'open'`. Commit.
8. Log one summary line with counts, and exit 0.

The prompt is built from `payload.json`, the canonical bytes, held in memory from
step 3. It is never rebuilt from the JSONB column.

### 5.1 The users submit does not send (B16)

Each is what `_generate_for_user` does today, in the same order:

- **Unchanged** (the payload's hash equals the current set's): no row.
- **Below the generation floor**: an `insufficient_history` set, written and
  committed in that user's session.
- **The compile raised**: isolated. Log it, `record_handled_exception`, write a
  best-effort `failed` set (today's `_record_failure`), and go on to the next user.
  It does not change submit's exit code.

Everyone else is in the **cohort**.

### 5.2 Limits

A cohort above `MAX_BATCH_REQUESTS` (50,000) makes `upload` raise `ValueError`.
Submit lets that be a failed submit (§5.3). Splitting a cohort across files is not
built: it is 50,000 users away.

### 5.3 A failed submit (B6)

Any exception from step 6 or step 7:

1. If `input_file_id` is recorded, call `delete_files([input_file_id])`. If that
   returns, record `files_deleted_at`. If it raises, leave it NULL: the row then has
   files to delete, and collect retries (§6.5).
2. Delete the batch's request rows. Nothing was asked of the model on their behalf.
3. Set `status = 'failed'` and `closed_at`. Commit.
4. Log the failure by its type and the provider's code, never its message text.
   `record_handled_exception`. Exit 1.

No set is written for anyone. Last week's sets stand, and the hash gate sends every
one of those users at the next submit, by hand or the following Monday.

`LLMModelNotFound` from the upload or the create is the same path, and the log line
and the exit say so by name. `UnsupportedPromptError` is a programming error and is
also this path.

A create whose answer was lost (a read timeout) may have started a batch the app has
no id for. That batch's input file is deleted in step 1, and whatever it writes
expires in 48 hours. The adapter's spec accepts this (its §5).

### 5.4 A dead submit (B17)

Submit holds the lock from before step 1 until it exits. So a `submitting` row seen
by a process that holds the lock has no live submit behind it. Whoever sees it,
submit at step 1 or collect at its step 1, runs §5.3's steps 1 to 3 on it and logs
that it cleaned a dead submit. It is not an error of the process that found it and
does not change that process's exit code, unless the delete fails (§6.6).

## 6. Collect

`python -m tvbf.jobs.recommendations_collect` (`task recommend:collect`). No arguments.

The same checks as submit before the lock. Under the advisory lock; if it is held,
log and exit 0.

1. Clean a dead submit, if there is one (§5.4).
2. If a batch is `open`, collect it (§6.1 to §6.4).
3. Retry the delete for every row that has files to delete (§6.5).
4. Exit by §6.6.

With nothing open and nothing to delete, collect makes no provider call, writes
nothing and exits 0. That is what makes a second run on a collected batch a no-op.

### 6.1 Read the state

`state(provider_batch_id)`. Record `provider_status`.

- **Not terminal, and younger than 48 hours:** log the status and the counts, and
  stop. The batch is still running. This is not a failure.
- **Terminal:** record `output_file_id` and `error_file_id` from the state, commit,
  and go to §6.3.
- **The read raised:** before 48 hours, log and stop; collect will exit 1. From 48
  hours, give up (§6.2).

### 6.2 Give up at 48 hours (B7)

`now - created_at >= BATCH_FILE_EXPIRY_SECONDS`, imported from `llm/batch.py`, not
restated. From then on, a batch that is not terminal, cannot be read, or cannot be
downloaded is given up:

- every `pending` request becomes `unanswered`;
- the batch becomes `collected`, with `closed_at`;
- the delete in §6.5 runs on whatever file ids the row holds. A file that already
  expired answers 404, which the adapter counts as gone.

Log it as a warning with the batch's age and the count of requests given up.

### 6.3 Download

`download(state)` returns one result per `custom_id`: an `LLMResponse`, or an
`LLMError` as a value. If it raises (a file could not be fetched): before 48 hours,
stop and exit 1, leaving the batch `open` for the next poll; from 48 hours, §6.2.

A `custom_id` in the result that matches no `pending` request of this batch is
dropped, and the count is logged. This is an account deleted while the batch was
out, or a request an earlier, interrupted collect already read.

### 6.4 Read each request

For each `pending` request of the batch, oldest account first, one session and one
commit per request, one after another. Collect calls no model, so there is
no pool here; NEU-2563 adds one for its calls.

| What the download holds for the request | State | What is written |
| --- | --- | --- |
| The user has a succeeded set with `generated_at` after the batch's `created_at` | `superseded` | Nothing. Checked first, whatever the line says. |
| An `LLMResponse` whose attempt is believable | `answered` | The set, by the shared path: `succeeded` if any row survived, else `no_matches`. |
| An `LLMResponse` whose attempt is not believable | `unbelievable` | The same set, and `set_id` (B4). |
| An `LLMResponseInvalid` | `unbelievable` | Nothing. |
| An `LLMRequestFailed`, an `LLMModelNotFound`, or no entry at all | `unanswered` | Nothing. |
| Reading it raised anything else | `failed` | A `failed` set, on a fresh session, from the request row's hash and payload (B13). |

Rules for the shared path as collect uses it:

- **The attempt** is built from the line's `LLMResponse` by `answer.py`, with the
  never-recommend set loaded at that moment by
  `exclusion.load_show_ids_never_to_recommend` (B11).
- **The set** is written with the request's `payload_hash` and `compiled_payload`,
  the batch's `model` and `prompt_version`, the response's `parsed` as
  `raw_response`, and **that line's own token counts**.
- **The request's state, `set_id`, `read_at` and cleared payload commit with its
  set**, in one transaction. A crash between two requests leaves the first read and
  the second `pending`, and the next collect reads only the second.
- **A raise is isolated**, as a turn's is in the pass: log it,
  `record_handled_exception`, write the `failed` set and the `failed` state on a
  fresh session. If that write raises too, log it and leave the request `pending`;
  the next collect tries it again, and the 48-hour rule ends it.
- **Believability** is `Attempt.believable`, unchanged. Collect makes no second
  call: an answer that cannot be believed is written and marked, and the retry is
  NEU-2563's.

When no request of the batch is `pending`, the batch becomes `collected`, with
`closed_at`. Commit. Log one summary line: counts per state, and the titles that
resolved to nothing in total.

A batch that is terminal with no files (it failed validation) reaches this point
with an empty download: every request becomes `unanswered`, and the batch's
`error_codes` are logged.

### 6.5 Delete the files

For each row that has files to delete (§4.1), which now includes the batch just
collected:

- call `delete_files` with the row's non-null file ids, input first;
- if it returns, record `files_deleted_at` and commit;
- if it raises, record nothing. The row still has files to delete, `outstanding`
  still says so, and the next collect tries again. A 404 on a retried delete is a
  success in the adapter, so a half-finished delete can finish.

Deletion comes after every result is committed, never before.

### 6.6 The exit code (B14)

**1** when a failure left work undone:

- the state or the download could not be read (before 48 hours);
- a delete failed, here or in a dead submit's cleanup;
- any line was an `LLMModelNotFound`. Collect still marks those requests
  `unanswered`, closes the batch and deletes its files, then reports the withdrawn
  model once: one log line and one `record_handled_exception`, with a new exception
  that carries no frame of a user's request, as the pass does (NEU-2542);
- collect crashed outside a request's turn.

**0** otherwise: the batch is still running, nothing is outstanding, the lock is
held, or the batch was collected and its files deleted, whatever the per-request
states were. The rule that more than a fifth of a cohort failing is an exit 1
belongs to NEU-2565, with its ping.

## 7. Outstanding

`python -m tvbf.jobs.recommendations_outstanding` (`task recommend:outstanding`,
`silent:`). No arguments.

It runs the revision check, then reads the two tables. **It takes no lock, makes no
provider call and writes nothing.** It needs no `DEEPINFRA_API_KEY`.

### 7.1 The line (B9)

One JSON object, on the last line of stdout, and nothing else on stdout. Logs go to
stderr. Exit 0.

```json
{"outstanding": true, "open_batches": 1, "undeleted_batches": 0, "next_poll_at": "2026-12-07T12:20:00+00:00"}
{"outstanding": false, "open_batches": 0, "undeleted_batches": 0, "next_poll_at": null}
```

| Field | Meaning |
| --- | --- |
| `open_batches` | Rows in `submitting` or `open`. 0 or 1, by the unique index. |
| `undeleted_batches` | Rows that have files to delete (§4.1). |
| `outstanding` | `open_batches + undeleted_batches > 0`. |
| `next_poll_at` | An ISO-8601 UTC time when `outstanding`, else `null`. |

**`outstanding` is true exactly when a collect run would have work.** Both
directions are tested: when it is false, a collect run makes no provider call and
changes nothing; after a submit it is true, and after a full collect it is false.

> **2026-11-29, NEU-2563:** narrowed. `outstanding` is true exactly when a collect
> run has work **on a batch**: one to read, or files to delete. Requests left
> rescuable are work collect does when it runs, not a reason to run it, and are
> not counted. See `docs/specs/NEU-2563-run-the-synchronous-side-through-the-bounded-pool.md` §6.1.

A `submitting` row counts as open. During a live submit that is true for seconds,
and a collect started then finds the lock held and exits 0. After a dead submit it
is what gets a collect run to clean it.

The line holds counts and a time. It never holds a user id, a batch id or a file id.

There is no "due" field. A run of the wait that finds `outstanding` true runs
collect; the cost of an early look is one `GET`.

A non-zero exit (the revision check, a database that does not answer) prints no
line. NEU-2564 treats that as a failed run.

### 7.2 The poll grid (B8)

`next_poll(now, *, open_batch_created_at, has_undeleted) -> datetime | None`, a pure
function in `cohort.py`. It returns the first clock-aligned grid point strictly
after `now`, in UTC:

| Condition | Grid |
| --- | --- |
| A batch is open and under 1 hour old | minutes divisible by 5 |
| A batch is open and 1 to 6 hours old | minutes divisible by 15 |
| A batch is open and older than 6 hours | minutes divisible by 30 |
| No batch is open, and a row has files to delete | minutes divisible by 30 |
| Neither | `None` |

Age is `now - created_at`. The grid is aligned to the clock, so two callers in the
same slot name the same instant, which is what NEU-2564's idempotency key rests on.

The grid is ss.fm's (its spec §4.11), kept so NEU-2564 can port that flow's
scheduling unchanged. The fields are tvbf's.

## 8. The lock

Submit and collect take `ADVISORY_LOCK_KEY` for their whole run, through the pass's
own context manager, so the three writers (the synchronous pass, submit, collect)
exclude each other. `outstanding` never touches it.

Between a submit and the collect that follows, **the lock is free**. So
`deploy_gate` refuses a deploy during a submit or a collect, and never because a
batch is waiting.

A synchronous pass run while a batch is out does not look at the batch tables. It
calls the model for whoever its own hash gate lets through, and B10 is what stops
the later batch answer from replacing the newer set.

## 9. Tests

The seam is the batch client. `cohort.py`'s submit and collect take a batch client
as an argument, and tests pass a fake with the five operations that records its
calls and returns scripted states and results. No test calls DeepInfra, and no test
goes through `respx` here: the adapter's own tests cover the wire.

Integration tests, in `tests/integration/recommendations/` (or beside the existing
pass tests in `tests/integration/jobs/`), seeded as
`test_weekly_recommendations_pass.py` seeds its users. Share the seeded catalog and
users through a module-scoped fixture where the tests only read them.

Each acceptance criterion in §10 has at least one test. Beyond those, pin:

- `weekly_recommendations`'s existing tests pass after the move to `answer.py`.
- Submit with an open batch sends nothing and exits 0.
- A second open row is refused by `uq_recommendation_batch_one_open`.
- A failed create deletes the input file, deletes the request rows, marks the batch
  `failed` and exits 1; with the delete also failing, the row has files to delete
  and the next collect deletes them.
- A dead `submitting` row is cleaned by collect and by the next submit.
- Each row of §6.4's table: `superseded`, `answered`, `unbelievable` with a set,
  `unbelievable` without one, `unanswered` for a failed line and for an absent one,
  `failed`.
- A set written by collect carries the request's hash and payload, the batch's
  model and prompt version, and the line's token counts.
- A show added to the never-recommend set after submit is not written as a
  recommendation.
- An answer for a deleted account's request is dropped and nothing is written.
- A batch not terminal before 48 hours is left open with exit 0; at 48 hours it is
  given up and its requests are `unanswered`.
- An `LLMModelNotFound` line: requests `unanswered`, batch collected, files deleted,
  exit 1.
- `next_poll` at each age boundary, on and off a grid point, and with only an
  undeleted row.
- `compiled_payload` is NULL on settled requests and kept on the two left for the
  synchronous side; the next submit clears those.
- The `outstanding` line is the only thing on stdout and holds no id.

After the commit, read the hook's slowest-tests list. A new test near its top is a
defect to fix before shipping.

## 10. Acceptance criteria

1. **Submit** for three users who need a call and one whose hash is unchanged
   uploads a file of three requests, creates one batch, and records an `open` batch
   row with three `pending` requests. The chat client is never called.
2. Each uploaded request's `custom_id` is its request row's id, and no request line
   or `custom_id` contains a user id.
3. **Collect** on a finished batch writes a `succeeded` set for each answered user
   through `answer.py`, the same functions the synchronous pass calls, and leaves an
   unanswered user's request `unanswered` with no set.
4. An answer that cannot be believed but parses is written as a set and its request
   is `unbelievable` with that `set_id`.
5. **After collect**, the adapter's `delete_files` was called with the input, the
   output and the error file ids, and `files_deleted_at` is set. With a delete that
   raises, `files_deleted_at` stays NULL, collect exits 1, and the next collect
   calls the delete again and records it.
6. **Collect run twice** on the same batch makes no provider call and writes nothing
   the second time.
7. **`outstanding`** prints one JSON line with the four fields of §7.1. It reports
   an open batch after submit and nothing outstanding after collect. It takes no
   lock (it succeeds while another connection holds `ADVISORY_LOCK_KEY`) and leaves
   every table unchanged.
8. **The advisory lock is free between submit and collect**, and
   `deploy_gate.obstacles` is empty while a batch is open.
9. `python -m tvbf.jobs.weekly_recommendations`, with and without `--user`, and
   `POST /admin/recommendations` create no batch row. The deployments table is
   unchanged.
10. A migration adds the two tables with the named constraints and indexes of §4.
    `alembic upgrade head && alembic check` is clean. `openapi.json` and
    `schema.d.ts` do not change.
11. `scripts/refresh_db.sh` truncates both tables in its anonymisation step.
12. Docs:
    - `.claude/docs/patterns-recommendations.md` describes submit, collect,
      `outstanding`, the six request states, what is stored where and when a payload
      is cleared, the 48-hour rule and the poll grid.
    - `.claude/CLAUDE.md`: the three commands under *Recommendations operations*,
      the module map (`recommendations/answer.py`, `recommendations/cohort.py`, the
      three jobs, the repo), and the two tables in the database topology.
    - `.claude/docs/architecture-database.md`: the two tables, with the reason each
      exists.
    - `Taskfile.yml`: `recommend:submit`, `recommend:collect`,
      `recommend:outstanding`.
    - `CONTEXT.md` has **Cohort** (added with this spec).
13. `ruff check`, `ruff format --check`, `pyright` and the full `pytest` suite pass.

## 11. Out of scope

- **Any synchronous call from collect**: the rescue of `unanswered` requests and
  the one retry of an `unbelievable` one. NEU-2563.
- **The wait flow, the `tvbf-batch-wait` row and switching the weekly row to
  submit.** NEU-2564. Until then a batch is submitted and collected only by hand.
- **Every deadman ping**, the failure-fraction exit rule for collect, and the
  privacy policy. NEU-2565. The three commands ping nothing in this ticket, and the
  scheduled synchronous pass keeps feeding `tvbf/recommendations`.
- **More than one batch per cohort**, a cancel, and a sweep for a batch or file the
  app never recorded. The 48-hour expiry covers an orphan.
- **A new setting.** The grid, the give-up age and the one-open-batch rule are
  constants. The worker needs no new variable.
- **A pool in collect.** Reading an answer is database work.
- **Changing what makes a user regenerate**, which the story rules out.

## 12. Notes for the implementation

- Until NEU-2564, running `task recommend:submit` in production by hand leaves a
  batch that only `task recommend:collect` by hand will collect. Say so in the
  commands' notes in `.claude/CLAUDE.md`.
- `generated_at` on a set is `now()`, the transaction's start. `created_at` on a
  batch row is the same. Submit holds the lock, so no synchronous turn overlaps it,
  and "a succeeded set generated after the batch's `created_at`" (B10) is exactly a
  set a later synchronous run wrote.
- The batch client is built as `_client` builds the chat client: `DEEPINFRA`, the
  key, the model, and the two rate settings, so both hold one lease on the
  `deepinfra` budget row. Collect builds it with the **batch row's** model.
- What may be logged at INFO or above: statuses, provider error codes, batch and
  file ids, counts, user ids (as the pass logs them today). Never a payload, a
  request line, an answer, or a provider's error message text (NEU-2545).
- `init_sentry(job=…)` and `job_span(…)` in each `main()`, with the module's name,
  as `scheduled_main` and the weekly pass do.
- `tests/unit/test_orchestration_deployments.py` is unaffected: no row is added.
- The unique index on a constant is
  `Index("uq_recommendation_batch_one_open", text("(true)"), unique=True, postgresql_where=text("status IN ('submitting', 'open')"))`
  or its equivalent. Check that `alembic check` sees the model and the migration
  agree; if autogenerate cannot compare the expression, add it to
  `MIGRATION_ONLY_INDEXES` in `migrations/env.py` and say why there.

References: `docs/specs/tvbf-prefect-adoption-project-spec.md` §4.14;
`docs/specs/NEU-2560-deepinfra-batch-adapter.md`; the probe's verdict and the
adapter's notes in `.claude/docs/patterns-recommendations.md`; ss.fm's
`docs/specs/ss-fm-prefect-adoption-project-spec.md` §4.11 (prior art for the line
and the grid); the analysis comments on NEU-2411 and NEU-2410.
