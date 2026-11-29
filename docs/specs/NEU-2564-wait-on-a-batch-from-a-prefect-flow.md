# NEU-2564 — Wait on a batch from a Prefect flow

**Ticket:** [NEU-2564](https://linear.app/neuroticsasquatch/issue/NEU-2564/wait-on-a-batch-from-a-prefect-flow)
**Project:** tvbf: Prefect Adoption · M3, The batch · child of NEU-2550
**Blocked by:** NEU-2520 (ss.fm's batch-wait flow, done), NEU-2561 (the weekly cutover, done), NEU-2562 (submit, collect and `outstanding`, merged)
**Blocks:** NEU-2565 (the deadman and the privacy policy)
**Repo:** `tvbf`, `orchestration/` only, plus one unit test in the app's suite and docs. No migration, no route, no app code.
**Project spec:** `docs/specs/tvbf-prefect-adoption-project-spec.md` §4.14, item 5
**Written:** 2026-11-28

Submit, collect and `outstanding` exist as commands (NEU-2562, NEU-2563) and
nothing schedules them. The scheduled weekly row still runs the synchronous pass.

This spec does two things:

- it adds the **batch wait**: a flow, `tvbf-batch-wait`, whose runs collect while a
  batch is outstanding and schedule one another, with a **daily look** behind them;
- it points the weekly row at submit, so **the scheduled week goes by batch from
  this merge on**.

**Merging this changes production.** The next Monday's sets are written by collect,
not by the synchronous pass.

---

## 1. What is fixed elsewhere and not re-opened

From the milestone's shared contracts, the project spec and the shipped specs:

- A flow never imports `tvbf` and never reads the app's tables. The batch wait
  meets the app at an argument list, an exit code and one JSON line.
- The batch wait is a chain of runs with a daily look behind it. Nothing polls
  while no batch is outstanding. Polling in a loop inside one run, and a fixed
  hourly schedule, were rejected in the ticket.
- No flow retries (project spec §4.10). No deployment takes a parameter (§4.9).
- The batch wait is exempt from the missed-run rule (§4.4).
- **The `outstanding` line** is NEU-2562's §7.1, as narrowed by NEU-2563 §6.1: four
  fields, `outstanding`, `open_batches`, `undeleted_batches`, `next_poll_at`. No
  lock field, no "due" field, no id. `outstanding` is true exactly when a collect
  run has work on a batch. A non-zero exit prints no line.
- **The poll grid** is the app's (NEU-2562 §7.2): clock-aligned, every 5, 15 or 30
  minutes by the batch's age.
- Collect and submit take the advisory lock for their run and exit 0 when it is
  held. `outstanding` takes no lock.
- Collect gives a batch up 48 hours after submit and then deletes its files.

**One sentence of the ticket is superseded.** It says a run collects when a batch
is "open and due". NEU-2562 dropped "due": a run that finds `outstanding` true runs
collect, and the cost of an early look is one `GET`.

Not in this ticket: any deadman ping from submit, collect or `outstanding`, and the
privacy policy (NEU-2565); what counts as outstanding (the app's).

## 2. Decisions made in this spec

Made with the owner on 2026-11-28:

| # | Decision | Rejected |
| --- | --- | --- |
| W1 | **This ticket switches the weekly row to submit, and NEU-2565 is merged before the next Monday** (§8). The on-box check of both is that Monday. | Shipping only the wait here and switching the row in NEU-2565: this ticket's on-box check would need a batch submitted by hand. Merging whenever and accepting one alert. |
| W2 | **The weekly flow starts the first batch-wait run once its command has ended, whatever its exit, and at once** (§5). | Only after exit 0: a failed or dead submit can leave a `submitting` row or undeleted files, which is collect's work. At the next grid point: the flow would compute the grid, which is the app's. |
| W3 | **The daily look is at 18:07 UTC** (§4). | 00:07: a failed first start waits 12 hours. 13:07: any later failure is repaired after the monitor's 8-day line. |
| W4 | **A failed `outstanding` ends the run `Failed` and does nothing more** (§3.3): no collect, no successor, no ping from the flow. The daily look is the repair. | A down ping from the flow: a deadman decision, which is NEU-2565's. A fallback successor on the flow's own clock: the flow would own a cadence, and a lasting failure would chain for ever. |
| W5 | **Timeouts: submit 3600 s, collect 36000 s, `outstanding` 300 s** (§4). | Both rows at 36000: a hung submit would hold the lock, and block worker deploys, for 10 hours. Tight values: a worst-case rescue could be killed. |
| W6 | **The names are *batch wait* and *daily look*.** *Wait*, unqualified, keeps its meaning (`flows/wait.py`). `CONTEXT.md` has both new terms, added with this spec. | "The wait" for both. Renaming the shipped term. |
| W7 | **Two hand runs on the box before the first Monday** (§8). | Waiting for the scheduled run to be the first proof. |

Settled from the code and the shipped specs, approved with the list:

- The weekly flow keeps its name, cron and *Runs after*. Only its module and
  timeout change.
- The chain schedules every successor itself. ss.fm's rule that leaves a poll at
  the top of the hour to its hourly look is not ported: the look here is daily.
- The run's state is collect's. The flow sends no up ping.
- There is no blocked branch. A collect that finds the lock held exits 0, and the
  chain goes on.
- `outstanding` runs behind the OpenTelemetry wrapper, like every job.
- The look's minute is off the 5-minute grid, so the scheduler's run never shares
  an instant with a chain run.

No ADR. ADR-0016 decision 6 and the project spec's D6 record why the batch is
built here, and nothing in this ticket is hard to reverse (§9).

## 3. The flow

`orchestration/flows/batch_wait.py`, one flow, `tvbf-batch-wait`, `retries=0`, no
parameters. Ported from ss.fm's `orchestration/flows/batch_wait.py` (NEU-2520),
with the differences in §2.

### 3.1 One run

Whatever started the run, it does this:

1. **Ask.** Run `outstanding` (§3.2) and read its answer. If the ask fails, end by
   §3.3.
2. **Nothing outstanding:** return `Completed(name="Nothing outstanding")`. No
   collect, no successor, no ping.
3. **Collect.** Run `python -m tvbf.jobs.recommendations_collect` behind the
   wrapper, through `run_command`, with the row's timeout and deadman variable.
4. **Ask again**, whatever collect's exit was.
5. **If the second answer says work is still outstanding, schedule one successor**
   (§3.4).
6. **Return**, in this order of precedence:
   - collect's state, if collect did not complete;
   - the second ask's state, if that ask failed;
   - `Completed(name="Waiting")`, if work is still outstanding;
   - `Completed(name="Collected")`, if nothing is.

The two named `Completed` states are what make the run list readable: a chain
reads *Waiting, Waiting, Collected*.

The missed-run rule is not called. A run that starts hours late still runs.

### 3.2 Asking

- The command is
  `/usr/local/bin/opentelemetry-instrument /usr/local/bin/python -m tvbf.jobs.recommendations_outstanding`.
  Its module is a constant in the table, `OUTSTANDING_MODULE` (§4).
- It runs through **`run_command_capturing`**, new in `flows/command.py` and ported
  from ss.fm: `run_command`'s contract, with the command's stdout piped and
  returned beside the state. Stderr is inherited. The captured stdout is written to
  the flow process's own stdout once the command ends, so it still reaches the
  container's log. `run_command` and it share one body; `run_command`'s behaviour
  and its tests do not change.
- The timeout is `OUTSTANDING_TIMEOUT_SECONDS = 300`.
- **The answer is the JSON object on the last non-empty line of stdout.** The flow
  reads `outstanding` (must be a boolean) and `next_poll_at` (null, or an ISO-8601
  time with an offset; a time with no offset is refused, not guessed). It ignores
  the two counts except to log them.
- The flow logs the four fields. They are counts and a time, which is why the line
  was drawn with no id in it (NEU-2562 B9). **This is the only command output a
  flow reads**, and nothing else from a command reaches Prefect's database.

### 3.3 A failed ask (W4)

| What happened | State |
| --- | --- |
| `outstanding` exited non-zero | `Failed`, by the command contract's mapping |
| It was killed by the 300 s timeout, or died by a signal | `Failed(name="Timed out")` or `Failed(name="Killed")`; the command contract pings down |
| It exited 0 and its last line is not the answer | `Failed(name="Bad answer")`, with what was wrong in the message |

On a failed **first** ask the run stops: no collect, no successor. On a failed
**second** ask nothing is scheduled.

The flow sends no ping of its own. The only pings a batch-wait run can send are
the command contract's three (killed by the timeout, died by a signal, stopped
with the flow's process), down, to the row's deadman variable. Whether a failed
`outstanding` should ping is NEU-2565's to decide.

A failed ask while a batch is open leaves that batch unwatched until the next
daily look, at most 24 hours. The likeliest cause is the schema check in the
window between the API's deploy and the worker's.

### 3.4 The successor

```python
run_deployment(
    "tvbf-batch-wait/scheduled",
    scheduled_time=next_poll_at,
    timeout=0,
    as_subflow=False,
    idempotency_key=f"tvbf-batch-wait {next_poll_at.isoformat()}",
)
```

- `timeout=0` returns as soon as the run exists. `as_subflow=False` keeps it out
  of this run's tree, so it outlives it.
- **Two runs in one slot leave one successor.** The grid is clock-aligned, so both
  are given the same instant and build the same key, and the second call returns
  the first's run. Measured on Prefect 3.9.5 in ss.fm (NEU-2520's comments,
  2026-11-28), with the two facts below.
- A successor is not `auto_scheduled`. It survives a worker restart and a
  re-register that rewrites the deployment, which deletes auto-scheduled runs only.
- The flow never computes a poll time. **Every successor's time is the app's.**
- `outstanding` true with a null `next_poll_at` breaks the app's contract. The
  flow logs a warning and schedules nothing.
- A successor that cannot be scheduled is logged with its traceback and does not
  change the run's state. The daily look is behind it.

### 3.5 What starts a run

- **The weekly flow**, when its submit command has ended (§5).
- **A successor** scheduled by an earlier run (§3.4).
- **The daily look**, the row's own schedule (§4).
- **By hand**: *Run* on the deployment in the Prefect UI.

### 3.6 What follows from this shape

- **Nothing polls when no batch is outstanding.** The daily look then costs one
  command that reads two tables, and the weekly flow's start one more.
- **No lock and no worker process is held between runs.** Collect holds the
  advisory lock while it runs, seconds on a batch that is not finished. So the
  deploy gate refuses a worker deploy only in those seconds, as it does for any
  job (NEU-2548).
- **Two runs at once are harmless.** The second collect finds the lock held and
  exits 0, both ask again, and both name the same successor.
- **A collect that fails does not stop the chain.** The run is `Failed`, and the
  successor is still scheduled while work is outstanding. The 48-hour rule in
  collect is what ends a batch that never reads.
- **The look and the chain meet cleanly.** A look that runs while the chain is
  alive collects once more and names the successor the chain already has.
- **A worker that was down** picks up the one late successor when it returns, and
  the chain goes on from there. There is never more than one successor waiting.
- **A run stopped with its worker** (a deploy that lands while it runs
  `outstanding`) pings the deadman down by the command contract and schedules
  nothing. The daily look repairs it.
- **Rescuable requests are not waited for.** `outstanding` does not count them
  (NEU-2563 §6.1). A collect that ends with requests still rescuable exits 1, and
  they are picked up by a collect run by hand (§7).

## 4. The table

`orchestration/flows/deployments.py`. Two rows change, and one constant is added.

| Flow | Module | Cron | Timeout | Deadman variable | Runs after | Tolerance | File |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `tvbf-weekly-recommendations` | `tvbf.jobs.recommendations_submit` | `15 12 * * 1` | 3600 s | `HEALTHCHECK_RECOMMENDATIONS_URL` | `tvbf-catalog-delta` | 30 | `flows/jobs.py` |
| `tvbf-batch-wait` | `tvbf.jobs.recommendations_collect` | `7 18 * * *` | 36000 s | `HEALTHCHECK_RECOMMENDATIONS_URL` | — | `None` | `flows/batch_wait.py` |

Both rows are `active=True`.

- **The weekly row** changes its module and its timeout and nothing else. Its
  name stays, so its deployment keeps its id, and ops' Kuma row still names it.
  The upstream wait for the catalog delta stays: submit compiles payloads from the
  catalog, as the pass did.
- **3600 s for submit (W5).** It compiles a payload per user, uploads one file and
  creates one batch. It calls no model.
- **36000 s for collect (W5).** The pass's 10 hours follows the work that can
  still call the model for a whole cohort: a batch given up at 48 hours is rescued
  through the bounded pool. A collect killed mid-rescue leaves rescuable requests
  that only a collect by hand picks up, so the timeout is generous.
- **The batch-wait row's module is collect**, the command the flow runs when
  something is outstanding. So `row.job` is `recommendations_collect`, the name a
  down ping carries.
- **`OUTSTANDING_MODULE = "tvbf.jobs.recommendations_outstanding"`** is a
  module-level constant beside the rows. It has no row, because nothing schedules
  it. It is in this file so the app's suite can check it (§6).
- **`tolerance_minutes=None`** exempts the row from the missed-run rule.
  `flows/late.py` already reads `None` that way.
- **`7 18 * * *` (W3).** About six hours after Monday's submit. A first run that
  did not start, or a chain that stopped early, is repaired the same day. A chain
  that stops after 18:07 on Monday waits for Tuesday 18:07, and the monitor fires
  before that (after NEU-2565). That alert is correct: the week's sets are more
  than a day late. The minute is 7 because no grid point is.
- **The deadman variable** is the recommendations monitor's on both rows. In this
  ticket it is used only for the command contract's down pings.

The file's docstring says the table now holds one row that is not a job's own
schedule: the batch wait runs two commands and schedules itself.

`flows/register.py` needs no change. It already locates a flow by the row's
`file`, and it creates `tvbf-batch-wait/scheduled` on `tvbf-jobs` at the worker's
next start.

`TVBF_SCHEDULES_ACTIVE=false` turns off the daily look and the weekly submit. A
chain already running goes on, because its runs are not created by a schedule. To
stop one, delete its scheduled run in the Prefect UI.

## 5. The weekly flow starts the first run (W2)

- `jobs.run_job` gains `after_command: Callable[[], None] | None = None`, called
  once the command has ended: with any exit code, after a timeout, after a kill.
  It is **not** called when the run was missed, because no command ran.
- Only `tvbf_weekly_recommendations` passes one: `batch_wait.start_batch_wait`.
- `start_batch_wait()` calls
  `run_deployment("tvbf-batch-wait/scheduled", timeout=0, as_subflow=False)`, with
  no scheduled time and no idempotency key: the run starts now.
- **A failure to start it is logged with its traceback and never raised.** The
  weekly run's state is its command's. The daily look is behind the start.
- It starts after a failed submit too. A submit that died can leave a `submitting`
  row, and one whose delete failed leaves files, and both are collect's work. A
  submit that sent nobody costs one batch-wait run that ends "Nothing outstanding".

`batch_wait.py` must not import `jobs.py`, which imports it. Both build their
argument lists through one helper outside `jobs.py` (the wrapper, the interpreter,
`-m`, the module). Its home is the implementation's choice; `command.py` is the
obvious one.

## 6. Tests

`orchestration/tests/test_batch_wait.py`, against Prefect's in-process test
server, on the shape of ss.fm's `test_batch_wait.py`:

- **The two commands are replaced**: a fake for `run_command_capturing` that
  answers each ask with scripted stdout or a state, and a fake for `run_command`
  that records its argument list and returns a scripted state.
- **The successor is real.** A module-scoped fixture applies
  `tvbf-batch-wait/scheduled` to the test server, and the flow's `run_deployment`
  creates real runs there, so the slot's idempotency is the server's own. The
  fixture deletes the deployment and its runs afterwards: `test_register.py`
  refuses a name held off its pool.
- `now` is passed in where a test needs a clock.

Each acceptance criterion in §10 has at least one test. Beyond those, pin:

- A collect that exits 1: the state is `Failed`, and the successor is still
  scheduled.
- A good collect followed by a failed second ask: `Failed`, nothing scheduled.
- `outstanding` true with a null `next_poll_at`: nothing scheduled, the state is
  collect's.
- A successor that cannot be scheduled leaves the run's state alone.
- The parser: the answer is read from the last non-empty line, with log lines
  before it; an empty output, a line that is not JSON, a JSON array, a
  non-boolean `outstanding` and a `next_poll_at` with no offset are each refused.
- `run_command_capturing` returns the stdout and the same states as `run_command`
  for exit 0, exit 1, a timeout and a signal, and refuses an argument list that
  does not begin with the wrapper and the interpreter.
- The weekly flow starts no batch wait when its run was missed. No other job's
  flow starts one.
- `test_jobs.py`'s check that every row has a flow is widened to rows whose file
  is `flows/batch_wait.py`. `test_deployments.py`'s existing rules hold for seven
  rows. `test_register.py` registers seven.

In the app's suite, `tests/unit/test_orchestration_deployments.py` also asserts
that `OUTSTANDING_MODULE` imports and has a `main`. The rows' check already covers
submit and collect.

After the commit, read the hook's slowest-tests list. A new test near its top is
a defect to fix before shipping.

## 7. Running things by hand

The guide says all of this:

- **Collect whatever is outstanding, and keep watching:** *Run* on
  `tvbf-batch-wait` in the Prefect UI.
- **Collect once, with no chain, or pick up rescuable requests:**
  `docker exec` into `tvbf-worker`, `python -m tvbf.jobs.recommendations_collect`.
  This is the only form that reaches requests left rescuable, because
  `outstanding` does not report them.
- **Submit now:** *Run* on `tvbf-weekly-recommendations`. It starts a batch wait
  as the scheduled run does. A submit started with `docker exec` or `task` starts
  none, and is picked up by the next daily look or by *Run* on `tvbf-batch-wait`.
- **The synchronous pass** stays: `task recommend:weekly`,
  `python -m tvbf.jobs.weekly_recommendations` with or without `--user`, and the
  admin trigger. Nothing schedules it after this merge.

## 8. Order of merging, and the steps on the box

### 8.1 With NEU-2565 (W1)

From this merge, the scheduled Monday run is submit, and neither submit nor
collect pings the `tvbf/recommendations` monitor until NEU-2565. The monitor's
interval is 8 days, so it fires about 8 days after the last synchronous pass.

- **Merge this Tuesday to Sunday**, never on a Monday before 12:15 UTC.
- **NEU-2565 is merged before the next Monday 12:15 UTC.**
- **If it is not merged by that Sunday,** a one-line PR sets the weekly row's
  module back to `tvbf.jobs.weekly_recommendations` and its timeout to 36000, and
  the Monday run is the synchronous pass. The batch-wait row stays; with nothing
  outstanding it does nothing.

### 8.2 Steps

1. Check that no weekly run is in flight: no `tvbf-` run `Running` in the Prefect
   UI.
2. Merge. The worker redeploys behind the deploy gate and registers. Confirm in
   the Prefect UI: seven deployments on `tvbf-jobs`; `tvbf-batch-wait/scheduled`
   has its next run at 18:07 UTC; `tvbf-weekly-recommendations/scheduled` has its
   next run on Monday at 12:15 UTC.
3. **Hand run 1 (W7).** *Run* on `tvbf-batch-wait`. Expect `Completed`, named
   "Nothing outstanding", within seconds, and the `outstanding` line in the
   worker's log.
4. **Hand run 2 (W7).** *Run* on `tvbf-weekly-recommendations`, on a day that is
   not Monday. Expect:
   - the weekly run `Completed`, and a `tvbf-batch-wait` run created as it ends;
   - a chain of batch-wait runs named "Waiting", ending in one named "Collected",
     and no run scheduled after it;
   - in `app.recommendation_batch`, the newest row `collected` with
     `files_deleted_at` set.

   If submit logged that nobody needs a call, there is no batch: record that, and
   the one "Nothing outstanding" run. This run writes sets for the users whose
   history changed, which is what Monday would do, and pings nothing.
5. **The scheduled Monday.** After Monday 12:15 UTC, paste the `tvbf-batch-wait`
   run list into the ticket: the run the weekly flow started, the chain, the run
   named "Collected", and no further run until 18:07.
6. **Ops PR:** in `docs/runbooks/scheduled-task-telemetry.md`, the weekly row's
   command becomes `python -m tvbf.jobs.recommendations_submit`, and a row is
   added for `tvbf-batch-wait/scheduled` with its two commands. The Kuma runbook's
   row is NEU-2565's.

## 9. Rolling back

- **The batch path:** the one-line PR of §8.1. The synchronous pass has not
  changed, and it is safe to run while a batch is out (NEU-2562 B10).
- **A week that went wrong:** run `python -m tvbf.jobs.weekly_recommendations` on
  the worker. The hash gate skips whoever collect already served.
- **A chain to stop:** delete its scheduled run in the Prefect UI. An open batch
  is then collected by the next daily look, or given up by collect at 48 hours.

## 10. Acceptance criteria

1. **Nothing outstanding:** a run ends `Completed` "Nothing outstanding". Collect
   is not run, and no run is scheduled.
2. **An open batch:** a run whose first answer is outstanding runs collect exactly
   once, with the argument list
   `[wrapper, python, "-m", "tvbf.jobs.recommendations_collect"]`, the row's
   timeout and the row's deadman variable.
3. **Still outstanding afterwards:** exactly one run of
   `tvbf-batch-wait/scheduled` is scheduled, at exactly the second answer's
   `next_poll_at`, and the state is `Completed` "Waiting".
4. **Nothing left afterwards:** no run is scheduled, and the state is `Completed`
   "Collected".
5. **Two runs in the same slot** leave one scheduled successor.
6. **A failed `outstanding`** (a non-zero exit, and an unreadable last line) ends
   the run `Failed`, runs no collect and schedules nothing. The flow's own code
   sends no ping.
7. **The batch-wait row has `tolerance_minutes=None`,** and a run the scheduler
   created that starts two hours late still asks `outstanding`.
8. **The weekly flow starts one batch-wait run after its command exits,** with
   exit 0 and with exit 1. When starting it raises, the weekly run's state is its
   command's.
9. **The table:** the weekly row's module is `tvbf.jobs.recommendations_submit`
   with a 3600 s timeout; the `tvbf-batch-wait` row is as §4; `register` creates
   `tvbf-batch-wait/scheduled` on `tvbf-jobs` with the cron `7 18 * * *`, active.
10. **In the app's suite,** every row's module and `OUTSTANDING_MODULE` import and
    have a `main`.
11. **On the box:** §8.2's steps 3, 4 and 5, with the Monday run list pasted in
    the ticket.
12. **Docs:**
    - `.claude/CLAUDE.md`: the weekly job's notes (the scheduled command is
      submit; the synchronous pass is by hand); the three batch commands' notes
      (they are scheduled now, and how); the batch wait, the daily look and §7's
      four ways to run things by hand; that no command pings the monitor up until
      NEU-2565; the module map (`flows/batch_wait.py`, `command.py`, `jobs.py`,
      `deployments.py`).
    - `.claude/docs/patterns-recommendations.md`: batch is the scheduled path,
      and what starts collect.
    - `README.md`: the weekly job's paragraph.
    - `Taskfile.yml` and the three batch job modules: every comment that says
      nothing schedules them.
    - `docs/specs/tvbf-prefect-adoption-project-spec.md`: a dated note at §4.5
      (the changed row and the new one) and at §4.14 item 5, pointing here.
    - `CONTEXT.md`: **Scheduled job** says the weekly command is submit and that
      collect is started by the batch wait. **Batch wait** and **Daily look** are
      already there.
13. The ops PR of §8.2 step 6 is merged.
14. `task test:flows`, `task lint`, `task format:check` and `task typecheck` pass.

## 11. Out of scope

- **Every ping from submit, collect and `outstanding`,** the failure-fraction exit
  rule, and the privacy policy. NEU-2565.
- **Any change under `src/tvbf/`.** The three commands are used as shipped.
- **Prefect retries, notifications, concurrency limits and automations.** None is
  added (project spec §4.10).
- **A dev Prefect server in localdev** (project spec §4.11). The idempotency key
  and a successor's survival were measured on ss.fm's, on the same Prefect.
- **Waiting for rescuable requests.** `outstanding` does not report them.
- **A second look a day,** or a look whose time follows the weekly cron.
- **Removing the synchronous pass.** It is the hand path and the rollback.

## 12. Risks

- **A week with no ping** if NEU-2565 slips past the Monday and the one-line PR is
  not made. §8.1 is the guard, and it is a person's.
- **A failed `outstanding` is silent** apart from a `Failed` run in the Prefect
  UI. While a batch is open, the silence itself fires the monitor (after
  NEU-2565), up to 8 days after the last collect.
- **A down ping can outlast its cause.** A daily look whose `outstanding` is
  killed by its timeout pings the monitor down, and nothing pings it up until the
  next collect. NEU-2565 owns the monitor and should weigh this.
- **A deploy in the seconds a batch-wait run is asking** stops the run and its
  chain until the next look. The deploy gate covers collect, which holds the lock,
  and not the ask.
- **The first real chain rests on one probe's timing.** The probe's batch took 3.7
  minutes. A batch that takes most of its 24-hour window is polled about 70 times
  (12 in the first hour, 20 in the next five, 36 after that), each a `GET` and a
  few seconds of the lock.

## 13. Notes for the implementation

- Port from `music-discovery-engine` `orchestration/flows/batch_wait.py`,
  `flows/command.py` (`_run`, `run_command_capturing`) and
  `orchestration/tests/test_batch_wait.py`. Drop `blocked_by`, both `ping_up`
  calls, the `ping_down` on a bad answer, `top_of_next_hour` and
  `_left_to_the_look`. tvbf's `run_command` takes `job=`, where ss.fm's takes
  `chain=`.
- `run_deployment` is typed as a run or a coroutine. Called from a sync flow it
  is the run; check it with `isinstance`, as ss.fm does.
- The flow's function is `tvbf_batch_wait`, so the row's `entrypoint` property
  resolves to `flows/batch_wait.py:tvbf_batch_wait` with no change to
  `Deployment`.
- Ruff and pyright already cover `orchestration/`. The pre-commit `test-flows`
  hook runs for this change.
- What a flow may log: argument lists, exit codes, durations, the four fields of
  the answer, run ids. Never a command's other output.

References: `docs/specs/tvbf-prefect-adoption-project-spec.md` §4.3, §4.4, §4.5,
§4.10, §4.14; `docs/specs/NEU-2562-submit-and-collect-the-weekly-batch.md` §7;
`docs/specs/NEU-2563-run-the-synchronous-side-through-the-bounded-pool.md` §6;
ss.fm's `docs/specs/ss-fm-prefect-adoption-project-spec.md` §4.11 and §4.12, and
NEU-2520 with its dev-server comments.
