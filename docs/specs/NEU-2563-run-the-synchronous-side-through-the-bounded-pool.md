# NEU-2563 — Run the synchronous side through the bounded pool

**Ticket:** [NEU-2563](https://linear.app/neuroticsasquatch/issue/NEU-2563/run-the-synchronous-side-through-the-bounded-pool)
**Project:** tvbf: Prefect Adoption · M3, The batch · child of NEU-2550
**Blocked by:** [NEU-2562](https://linear.app/neuroticsasquatch/issue/NEU-2562/submit-the-weekly-cohort-as-a-batch-and-collect-it) (submit and collect; merged 2026-11-29)
**Related:** NEU-2546 (the bounded pool), NEU-2564 (the wait), NEU-2565 (the deadman)
**Repo:** `tvbf`, backend only. One migration. No route, no API model, no frontend half.
**Project spec:** `docs/specs/tvbf-prefect-adoption-project-spec.md` §4.14, item 4
**Written:** 2026-11-28

A batch does not settle every request. It can end with a request unanswered, and
it can return an answer that cannot be believed. NEU-2562's collect marks those
requests `unanswered` and `unbelievable` and stops there. Nothing calls the model
for them, so those users get no new recommendations that week.

This spec adds the **rescue**: after collect has read the batch and deleted the
provider's files, it makes one real-time call for each such request, through the
bounded pool NEU-2546 added to the weekly pass.

To do that, the pool and the call move out of the job module into a module both
callers use. The weekly pass, `--user` and the admin trigger behave as they do
today.

**Merging this changes nothing that is scheduled.** Collect is still run only by
hand until NEU-2564. A collect run by hand after this merge also rescues.

---

## 1. What is fixed elsewhere and not re-opened

From the ticket, the milestone's shared contracts and NEU-2562 as shipped:

- Batch is the scheduled path. The rescue, the admin trigger and `--user` are
  synchronous, through NEU-2546's pool, at the real-time price.
- One user per request.
- **Two calls a user is the ceiling, and a batch request counts as the first.**
- The failure rules are the pass's: a failed user gets a `failed` set and is tried
  again next week; a withdrawn model ends the work at once and is nobody's failure;
  three failures in a row abandon the rest.
- Collect marks a request `unanswered` or `unbelievable` by NEU-2562's §6.4 table.
  An `unbelievable` answer that parsed is already stored as a set, and the
  request's `set_id` names it (B4).
- No second batch for the requests left over, and no retry queue.
- The pool's size and its cap, the batch adapter and the wait do not change.

**One reading of the ticket's Definition of done.** It says "a second
unbelievable answer makes that user `failed`". Under the pass's rules, which the
ticket keeps, that holds when the first answer did not parse: there is nothing to
keep. When the first answer parsed and was stored, a second that is no better
keeps the first, and nobody is `failed` (NEU-2562's B4, and `_ask` today). §5.3
and the tests follow that reading.

## 2. Decisions made in this spec

| # | Decision | Rejected |
| --- | --- | --- |
| S1 | **A rescue compiles the user's payload afresh**, with the model and prompt version the code holds that day (§5). | The payload stored at submit: it needs a rule for a model or prompt version that changed since, and a check that re-serialised JSONB still hashes to `payload_hash`. |
| S2 | **Collect makes at most one synchronous call per request** (§5). An unanswered request's rescue gets no retry of its own. | The rescue treated as a first answer with its own retry (ss.fm's NEU-2372): up to two synchronous calls on top of the batch request. |
| S3 | **Collect deletes the provider's files before it rescues** (§4). | Deleting last: a crash would resume on its own, but the files would stay at the provider for as long as the calls take. |
| S4 | **A request the rescue did not reach keeps its state, and any later collect run tries it again. Nothing schedules that run** (§6). `outstanding` does not change. | `outstanding` reporting them, so the wait polls: it needs a cutoff, and it changes the line NEU-2564 reads. One shot: a crash mid-rescue would cost those users their week. |
| S5 | **One new request state, `rescued`** (§3). A failed rescue ends in the existing `failed`, and a user who no longer needs a call in the existing `superseded`. | Two states, `rescued` and `retried`: two words for one step. No new state: the table could no longer say which sets were paid for at which price. |
| S6 | **The pool and the call move to `recommendations/synchronous.py`** (§7). The pass and the rescue are its two callers. | `cohort.py` importing the job module's private names (NEU-2562's B15 already rejects that). A second copy of the pool. |
| S7 | **A request is rescuable while it is `unanswered` or `unbelievable` and still holds `compiled_payload`** (§3). The payload is the marker only; S1 means it is never sent. | A new column or state to mark it: the next submit already clears that payload, which is exactly when the request stops being rescuable. |
| S8 | **Collect exits 1 when any request is still rescuable as it ends** (§6.2). | 1 only on an abandoned rescue: a failure that could not be recorded would then pass as success. |
| S9 | **A retry whose call fails keeps the stored first answer, and is not counted as a failure** (§5.3). | Counting it toward three-in-a-row: the user has a set, and the pass's `_ask` does not count it either. |
| S10 | **A run that read an `LLMModelNotFound` line for the model it would call does not start the rescue** (§5.5). | Calling once to hear the same 404. |

No ADR. Nothing here is hard to reverse. `CONTEXT.md` has **Rescue**, added with
this spec.

## 3. The states

`app.recommendation_batch_request.state` gains one value, `rescued`. The check
constraint `ck_recommendation_batch_request_state` is widened in a migration, in
`app/models.py` and in `recommendation_batch_repo.REQUEST_STATES`. Edit all three
together; `tests/unit/recommendations/test_cohort_poll_grid.py` holds the model
and the repo to each other.

| State | Meaning after this ticket | Payload |
| --- | --- | --- |
| `pending` | Out at the provider. | kept |
| `answered` | The batch answered and the answer was believed. **Settled.** | cleared |
| `superseded` | The user no longer needs this request's answer: a newer set exists (B10, or §5). **Settled.** | cleared |
| `failed` | A `failed` set is this request's outcome: reading the batch's line raised (B13), or the rescue's call failed (§5.4). **Settled.** | cleared |
| `unanswered` | The batch ended without a usable line. **Rescuable** while the payload is kept. | kept |
| `unbelievable` | A line arrived that cannot be believed. **Rescuable** while the payload is kept. | kept |
| `rescued` | **New.** A rescue dealt with it. `set_id` names the set that stands for it, if there is one. **Settled.** | cleared |

**Rescuable** means `state IN ('unanswered', 'unbelievable') AND compiled_payload IS NOT NULL` (S7).
Defined once, in the repo, as `_HAS_FILES_TO_DELETE` is.

A row in `unanswered` or `unbelievable` with a NULL payload is one the rescue
never settled and a later submit cleared. It stays as it is. Its user was walked
by that submit.

The migration's downgrade maps `rescued` to `answered` before it narrows the
constraint.

No new table and no new column. `read_at` keeps its meaning: when the request
left `pending`.

## 4. Where the rescue sits in collect

`cohort.collect` does, in order:

1. Clean a dead submit (unchanged).
2. Read the open batch, if there is one (unchanged, NEU-2562 §6.1 to §6.4).
3. Delete the provider's files for every row that has some (unchanged, §6.5).
4. **Rescue** every rescuable request (§5). New.
5. Report a withdrawn model once, and return (§5.5).

Step 3 comes before step 4 (S3). The files leave the provider's disk as soon as
the batch's own results are committed. The rescue reads nothing from them.

Step 4 is driven by the rows' state, not by which batch this run read. So it
also runs when no batch is open and nothing is left to delete, which is how a
collect run by hand finishes a rescue that stopped early (§6).

Collect holds the advisory lock for all five steps, as today. `deploy_gate`
therefore refuses a deploy during a rescue. A rescue of a whole cohort given up
at 48 hours takes as long as a synchronous pass over those users.

With no rescuable request, step 4 builds no chat client and makes no call.

## 5. One request's rescue

The rescue calls the model `settings.recommendation_model` names that day, with
`PROMPT_VERSION` as the code holds it (S1). It does not read the batch row's
`model` or `prompt_version`.

Requests are taken oldest account first, up to `RECOMMENDATION_CONCURRENCY` at
once, through the pool (§7). Each request's turn has its own session and its own
commit. **The request's new state, its `set_id` and its cleared payload commit
with the set**, in one transaction, as in NEU-2562's §6.4.

A turn first re-reads its row. A row that is gone (its account was deleted) or
no longer rescuable is skipped.

Then one of two paths, by whether the batch's first answer was stored.

### 5.1 No stored answer (`set_id IS NULL`)

An `unanswered` request, or an `unbelievable` one whose line did not parse.

| Step | Outcome |
| --- | --- |
| `answer.gate` says `UNCHANGED` | `superseded`. No call. A synchronous run already gave this user a set for these exact bytes. |
| `answer.gate` wrote `insufficient_history` | `rescued`. No call. The user dropped below the floor since submit. |
| The one call returns an answer that parses | `rescued`, with the set `answer.write_answer` wrote (`succeeded` or `no_matches`) as `set_id`. The answer is **not judged for believability**: there is no call left to spend on it (S2). |
| The call or its reading raises | §5.4. |

### 5.2 A stored answer (`set_id` set)

An `unbelievable` request whose first answer parsed. Collect stored it as a set.

| Step | Outcome |
| --- | --- |
| The user has a succeeded set generated after the stored one | `superseded`. No call. |
| The fresh payload is below the floor | `rescued`. No call. The stored answer stands. |
| The one call returns an answer with **more rows** than the stored set has | `rescued`. The new set is written and `set_id` moves to it. |
| The call returns an answer with no more rows | `rescued`. Nothing is written. The stored answer stands. |
| The call raises an `LLMError` other than `LLMModelNotFound`, or its answer does not parse | `rescued`. Nothing is written. The stored answer stands (S9). |
| Anything else raises | §5.4. |

This path does **not** go through `answer.gate`. The stored answer may be the
user's current set, written with this payload's hash, so the gate would say
`UNCHANGED` for the one user the retry exists for. It calls
`payload.build_payload` and reads `meets_floor` itself.

"More rows" is the pass's rule in `_ask`: the better of the two answers is kept.
A set is superseded, never mutated.

### 5.3 What the ceiling means here

- The batch request was the first call. The rescue's call is the second and last.
- So the rescue never uses the pass's `ask`, which may call twice. It uses the
  single call under it (§7).
- A first answer that did not parse, then a second that does not parse: the user
  is `failed` (§5.4). This is the Definition of done's "second unbelievable
  answer".
- A first answer that parsed and was stored, then a second that is no better or
  does not arrive: the first stands.

### 5.4 A turn that fails

Anything a turn raises, other than the two errors of §5.5, is that user's
failure, as in the pass:

- log it and `record_handled_exception`;
- count it, and count it toward three-in-a-row;
- on a fresh session, compile the payload, write a `failed` set, and settle the
  request `failed` with that `set_id` and a cleared payload, in one transaction.

If that write raises too, log it. The request stays rescuable, a later collect
tries it again, and this run exits 1 (S8).

Their set is `failed`, so the hash gate sends them again at the next submit.

### 5.5 The two errors that end the rescue

As in `run_pass`:

- **`LLMModelNotFound`.** No new turn starts, turns in flight are cancelled, and
  no `failed` set is written. The requests it did not settle stay rescuable.
  Collect reports it once, with a new exception that carries no frame of a
  user's turn (NEU-2542), and exits 1.
- **`UnsupportedPromptError`.** A programming error. It leaves `collect` as an
  exception, and the job module's handler logs the crash and exits 1.

Collect already reports an `LLMModelNotFound` **line** in the batch (NEU-2562
§6.6). A run reports a withdrawn model at most once, whichever side heard it.

**S10.** If this run's batch read saw an `LLMModelNotFound` line and the batch's
model is the model the rescue would call, the rescue does not start. Every call
would get the same 404. If the configured model has since changed, the rescue
runs with the new one.

### 5.6 What resets three-in-a-row

A turn in which the model answered and the answer parsed. A request settled with
no call (`superseded`, below the floor) says nothing about the provider, and
neither does a retry that kept its stored answer (S9). Batch answers read in
step 2 are not turns of the pool and do not count either way.

## 6. A rescue that stops early

Three failures in a row, a withdrawn model, or a crash can leave rescuable
requests behind (S4).

### 6.1 What happens to them

- They keep their state and their payload.
- **Any later collect run rescues them**, because step 4 is driven by state. Run
  `task recommend:collect` by hand once the provider is back.
- **`outstanding` does not report them**, and the wait does not poll for them.
  Its four fields and their meaning are unchanged.
- The next submit clears their payloads, as it does today. From then they are not
  rescuable, and that submit's walk sends those users again.

A collect run that is started for another reason, such as a delete that failed,
also retries them. That is harmless: a withdrawn model costs one 404 a run.

**One sentence of NEU-2562 is narrowed.** Its §7.1 says `outstanding` is true
exactly when a collect run would have work. It now reads: `outstanding` is true
exactly when a collect run has work **on a batch**: one to read, or files to
delete. Rescuable requests are work collect does when it runs, and not a reason
to run it. The repo's module docstring says the same and is updated.

### 6.2 The exit code (S8)

Collect exits **1** on NEU-2562's conditions, and also when **any request is
still rescuable as it ends**. That one rule covers an abandoned rescue, a
withdrawn model, and a failure that could not be recorded.

It exits **0** when every rescuable request was settled, whatever their states.
A user who ended `failed` does not make it 1. The rule that more than a fifth of
a cohort failing is an exit 1 stays NEU-2565's, with its ping.

### 6.3 What collect reports

`CollectResult` gains the rescue's counts, so NEU-2565 adds pings and no
counting:

- `rescue_called`: turns that made, or tried to make, a call;
- `rescue_failed`: turns that ended in §5.4;
- `rescue_aborted`: three failures in a row stopped it;
- `left_rescuable`: requests still rescuable as collect ends.

`states` is filled from the table after the rescue, so it includes `rescued`.

One summary line at INFO after the rescue: how many were rescuable, called,
rescued, superseded, failed, and left. What may be logged is NEU-2562's rule
(NEU-2545): counts, states, ids. Never a payload or an answer.

## 7. Where the code lives

```
src/tvbf/recommendations/
  synchronous.py   # new: the chat client, the call and its one retry, the pool
  cohort.py        # + the rescue step in collect
  answer.py        # unchanged
src/tvbf/app/
  models.py        # the widened check constraint
  repos/recommendation_batch_repo.py   # + RESCUED, the rescuable predicate and its two reads
src/tvbf/jobs/
  weekly_recommendations.py   # run_pass calls the pool; imports the moved names
  recommendations_collect.py  # + the concurrency check before the lock; passes settings
migrations/versions/<rev>_add_rescued_request_state.py
```

**`recommendations/synchronous.py`** takes from the job module, with their
docstrings and no change of behaviour:

- `CONSECUTIVE_FAILURE_LIMIT`, `MAX_CONCURRENCY` and `concurrency_refusal`;
- `_client`, as a public function that builds the chat client on the shared
  `deepinfra` budget row;
- `_attempt`, public: one call, read through `answer.read_response`;
- `_ask`, public: the call and its one retry. Only the pass calls it;
- **the pool**: the body of `run_pass`'s `turn` and its task group.

The pool takes a work list, a bound, and what differs between its two callers:
what one item's turn does, whether a finished turn means the model answered, and
how a failure is recorded. It owns everything else:

- the semaphore, and starting turns in the work list's order;
- the `aborted` and `ending` flags, checked by a turn that waited for a slot;
- the consecutive-failure count, in completion order;
- re-raising `UnsupportedPromptError`, and raising a **new** `LLMModelNotFound`
  `from None`;
- unwrapping the task group's exception group to the first error;
- the "user … failed" log line and `record_handled_exception`.

Each work item names its user, for that log line. The exact signature is the
implementation's; the split above is the contract.

**`jobs/weekly_recommendations.py`** keeps `PassResult`, `UserOutcome`,
`_generate_for_user`, `run_pass`, `run_pass_if_free`, the lock, the pings and the
CLI. `run_pass` becomes a caller of the pool. The names other modules and tests
import from it today stay importable from it: `ADVISORY_LOCK_KEY`,
`advisory_lock`, `CONSECUTIVE_FAILURE_LIMIT`, `MAX_CONCURRENCY`,
`concurrency_refusal`, `run_pass_if_free`, `BYTES_PER_TOKEN`. `config.py`'s
comment that points at `jobs.weekly_recommendations.MAX_CONCURRENCY` is updated
to the new home.

**Its existing tests pass unchanged.** That is the check that the move changed
nothing.

**`cohort.collect`** takes `settings` beside `make_client`. The rescue builds its
chat client from `settings` through `synchronous`, once for the whole step, and
shares it between turns as the pass does.

**`recommendations_collect.run`** runs `concurrency_refusal(settings)` before the
lock, after the two-variable check, and exits 1 with the refusal logged. As in
the pass, a setting above the cap refuses to start and is never clamped.

**Connections.** A rescue turn holds one pooled connection through its call, the
lock holds one, and the limiter takes at most one more. That is the pass's
budget, so `MAX_CONCURRENCY` stays 10.

## 8. Tests

Two seams, both existing:

- **The batch client** is NEU-2562's fake, passed as `make_client`.
- **The chat call** is mocked at the wire with `respx`, as
  `test_weekly_recommendations_pass.py` does. The rescue runs the real chat
  client, so its error taxonomy and the "held answers" concurrency test are the
  pass's own shapes.

In `tests/integration/recommendations/test_cohort.py`. Reuse its seeded catalog
and users.

**NEU-2562's tests that end with a rescuable request now see a rescue.** Each is
updated to mock the chat endpoint and to assert the state after the rescue, or
to assert the marking with the rescue's call made to fail. They are: the
`unbelievable` marking, the withdrawn-model line, the 48-hour give-up (both), the
terminal batch with no files, and the next submit clearing left-over payloads.
The last one needs a rescue that stopped early, since a finished rescue leaves
no payload to clear.

Each acceptance criterion in §9 has at least one test. Beyond those, pin:

- A rescued set carries the hash of the payload compiled at rescue, today's
  model and `PROMPT_VERSION`, and the call's own token counts. Change a user's
  rating between submit and collect and assert the hash differs from the
  request's `payload_hash`.
- An unanswered request whose user got a succeeded set for the same bytes since
  (a synchronous pass run between submit and collect) is `superseded`, with no
  call.
- An unanswered request whose user dropped below the floor is `rescued` with an
  `insufficient_history` set, and no call.
- An `unbelievable` request with a stored answer whose retry raises
  `LLMRequestFailed` is `rescued`, keeps its `set_id`, gets no `failed` set, and
  does not count toward three-in-a-row.
- Three failed turns in a row stop the rescue; the requests not reached are
  still rescuable; collect exits 1.
- A second collect run then makes no batch provider call and rescues what was
  left, and exits 0.
- `outstanding` is false while requests are rescuable.
- After a submit clears their payloads, a collect run makes no chat call for
  them.
- S10: an `LLMModelNotFound` line with the configured model unchanged makes no
  chat call; the withdrawn model is reported once.
- The provider's files are deleted before the first chat call.
- A request settled by the rescue has a NULL `compiled_payload`.
- A turn whose `failed` set cannot be written leaves its request rescuable, and
  collect exits 1.
- `RECOMMENDATION_CONCURRENCY=11` makes collect exit 1 before the lock, with no
  provider call.
- With nothing rescuable, collect opens no chat client.

After the commit, read the hook's slowest-tests list. A new test near its top is
a defect to fix before shipping. The concurrency test releases its held answers
with an event, as the pass's does, and does not sleep.

## 9. Acceptance criteria

1. **Unanswered.** A batch of three requests that ends with one unanswered
   leaves two requests `answered` with sets from the batch, and one `rescued`
   with a set from a synchronous call. Exactly one chat request was made.
2. **Unbelievable, stored answer.** A batch answer that parsed but cannot be
   believed earns exactly one chat request. When the second answer has more
   rows, a new set is written and `set_id` names it. When it has no more, no set
   is written and `set_id` is unchanged. Either way the request is `rescued`.
3. **Unbelievable, nothing stored.** A batch answer that did not parse earns
   exactly one chat request. When the second does not parse either, the user has
   a `failed` set and the request is `failed`.
4. **The bound.** With six rescuable requests, `RECOMMENDATION_CONCURRENCY=3` and
   a provider that holds every answer until released, exactly three chat
   requests are in flight and never four.
5. **A withdrawn model.** `LLMModelNotFound` from a rescue call ends the rescue
   at once. No `failed` set is written, the requests stay rescuable, collect
   exits 1, and one error is recorded.
6. **`--user` and the admin trigger.** `python -m tvbf.jobs.weekly_recommendations
   --user <uuid>` and `POST /admin/recommendations` create no batch row and no
   request row.
7. **The pass is unchanged.** `tests/integration/jobs/test_weekly_recommendations_pass.py`
   and `test_weekly_recommendations_cli.py` pass with no edit beyond an import
   path.
8. **The migration** widens `ck_recommendation_batch_request_state` to seven
   values. `alembic upgrade head && alembic check` is clean. `openapi.json` and
   `schema.d.ts` do not change.
9. **Docs:**
   - `.claude/docs/patterns-recommendations.md` says which calls are batch and
     which are synchronous: the scheduled cohort is batch; the rescue, `--user`
     and the admin trigger are synchronous, through the pool. It gives the
     rescue's rules: fresh compile, one call, delete first, rescuable, the
     exit code, and that nothing schedules a retry.
   - `.claude/CLAUDE.md`: collect's paragraph under *Recommendations operations*,
     `recommendations/synchronous.py` in the module map, and `rescued` where the
     request states are named.
   - `.claude/docs/architecture-database.md`: the seventh state.
   - `docs/specs/NEU-2562-submit-and-collect-the-weekly-batch.md`: a dated note
     at §7.1 pointing here for the narrowed sentence.
   - `CONTEXT.md` has **Rescue** (added with this spec).
10. `ruff check`, `ruff format --check`, `pyright` and the full `pytest` suite pass.

## 10. Out of scope

- **The wait, and anything that schedules collect.** NEU-2564. Its timeout for
  the collect command must allow a whole cohort's rescue: at the default bound
  of 5 and about 23 seconds a call, 200 users is about 15 minutes.
- **Every deadman ping and the failure-fraction exit rule.** NEU-2565. It reads
  the counts of §6.3. A cohort is finished when no request is `pending` and none
  is rescuable.
- **A cap or an alert on rescue volume.** A batch that fails validation is
  rescued whole at the real-time price. The summary line says how many. The
  discount at stake is about two cents a user a year.
- **A second batch for the requests left over**, and a retry queue. The ticket
  rejects both.
- **Changing `outstanding`**, its fields or the poll grid.
- **A new setting.** The rescue reads `RECOMMENDATION_CONCURRENCY` and nothing
  new. The worker needs no new variable.
- **The pool's size and its cap**, and the batch adapter.
- **Changing what makes a user regenerate.**

## 11. Notes for the implementation

- The pass's `_ask` swallows every `LLMError` from its second call, a withdrawn
  model included, because the next user's turn hears the same 404. The rescue's
  §5.2 path must let `LLMModelNotFound` through instead: it is the only signal
  the rescue gets.
- `answer.gate` commits nothing and returns only the status. On the
  `insufficient_history` path the request's `set_id` stays NULL.
- The row count of a stored first answer is a count of `app.user_recommendation`
  rows for `set_id`. A `no_matches` first answer has none, so any second answer
  with a row replaces it.
- `generated_at` is the transaction's start. "A succeeded set generated after
  the stored one" (§5.2) compares against the stored set's own `generated_at`,
  not the batch's `created_at`: the stored set is itself newer than the batch.
- A turn the task group cancels writes nothing, as in the pass. Its request
  stays rescuable.
- The fresh-session failure write of §5.4 compiles the payload again, as
  `answer.record_failure` does. Write it in `cohort.py`, so the set and the
  request's state share one transaction; do not call `record_failure` and then
  update the row.
- Changing a check constraint is a drop and a create in the migration. The table
  holds one row per user per week, so no `NOT VALID` step is needed.

References: `docs/specs/tvbf-prefect-adoption-project-spec.md` §4.14;
`docs/specs/NEU-2562-submit-and-collect-the-weekly-batch.md` (§4.2 and §6.4 are
this ticket's contract); NEU-2546 for the pool; ss.fm's NEU-2372 as prior art
for the rescue, not a contract.
