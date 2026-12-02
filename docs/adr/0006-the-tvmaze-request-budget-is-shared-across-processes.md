# ADR-0006: The TV Maze request budget is shared across processes

**Status:** accepted (NEU-1008), amended by NEU-1027 and by NEU-2700
**Amends:** the process-wide limiter established by NEU-955

## Context

TV Maze's rate limit applies to *us*, not to each job we happen to run. NEU-955
established that: `TVMazeClient` used to build its own `RateLimiter`, so two
concurrent admin jobs each paced at 18 req/10s and hit upstream at 36. The fix
was `get_rate_limiter`, a `@cache`d accessor handing every client one bucket.

That worked because of an invariant nobody wrote down: **every job ran inside
the app process.** `RateLimiter` is a sliding window over a `deque` of
`time.monotonic()` timestamps guarded by an `asyncio.Lock` — every one of those
is per-process by construction.

NEU-1008 breaks the invariant. The daily update moves off GitHub Actions onto a
Coolify scheduled task invoked as `python -m tvbf.jobs.daily_update`, which is a
separate process. The existing DB guard does not help: `find_live_run` is scoped
per kind, deliberately, so a stuck backfill never blocks an urgent daily. A CLI
`update` and an in-app `episode_credits_backfill` each pass their own guard and
each pace at the full rate — the NEU-955 bug back again, architecturally rather
than in code, and with nothing in place to detect it.

The alternative considered was having the CLI stand down whenever any run was
live. Cheaper, but it cost a day's dailies during every long pass — and long
passes are measured in tens of hours — and it made "is the catalogue updating?"
ambiguous in exactly the window where you most want a straight answer.

## Decision

**The budget lives in Postgres, as a token bucket in `tvmaze.rate_budget`.** One
row. Capacity is `TVMAZE_RATE_LIMIT_REQUESTS`; refill is
`requests / window_seconds` per second. `DatabaseRateLimiter` is what
`get_rate_limiter` now returns.

Acquiring a token is: `BEGIN`, `SELECT … FOR UPDATE`, refill by
`elapsed × rate` capped at capacity, then either decrement and commit, or commit
and wait.

Three properties are load-bearing.

**Never sleep holding the row lock.** A waiter commits, releases, sleeps outside
the transaction, and retries. Holding it across the sleep turns the bucket into a
serial queue: every other process blocks on the row for the full wait, and lock
timeouts start surfacing as job failures.
`test_a_waiting_acquirer_does_not_hold_the_row_lock` pins this with
`FOR UPDATE NOWAIT`.

**Database time, not `time.monotonic()`.** Monotonic clocks are per-process and
not comparable between them — that is precisely why the old limiter could not be
shared. `clock_timestamp()` rather than `now()`, because `now()` is
transaction-start time, so a transaction that waited on the lock would measure
elapsed time from before it waited and over-refill.

**Fail closed.** A bucket that cannot be reached raises. The caller's per-entity
failure handling counts it, non-fatally, and the consecutive-failure abort
catches a sustained outage. Falling back to an in-process limiter would silently
restore the doubled rate under exactly the conditions where nobody is watching.

## Consequences

Every upstream request now costs a database round-trip. At 18 req/10s that is
nothing next to the pacing itself, and it is the price of the cap meaning
anything once jobs run outside the app. **Do not optimise it away.**

A token bucket, not a sliding window. Replicating the window cross-process means
a row per request — ~188k inserts and deletes over a 29-hour backfill, plus the
vacuum churn. The bucket is one row that never grows, and the semantics that
matter are the same: a burst of `calls` is still allowed after idle.

Concurrent jobs are now correct rather than merely tolerated, which is why the
CLI keeps the same per-kind guard as the route and why the long-pass runbooks
now describe suspending the daily as an *efficiency* choice rather than a
correctness one.

Multiple waiters retry-poll, so there is no queue and no ordering guarantee.
With two processes that is not worth solving.

`get_rate_limiter` stays `@cache`d and keeps its divergent-budget warning
(NEU-957). It matters more now, not less: two processes reading different
`TVMAZE_RATE_LIMIT_*` values would size the same shared bucket differently. The
warning is still per-process, so it cannot see the other side — it catches a
divergence within one process, not between two.

`limiter=` remains the escape hatch, and `tests/conftest.py` swaps the in-process
`RateLimiter` back in for the whole suite. Without that, every unit test that
builds a `TVMazeClient` would need a database.

## Amendment (NEU-1027): keyed buckets and block leasing

TMDB needs its own ceiling, so the bucket became keyed. A `Bucket` names the
table, key column and key value holding one source's budget;
`get_rate_limiter(source, …)` resolves a source name against a module-level
registry, and the module moved from `tvbf/tvmaze/rate_budget.py` to
`tvbf/rate_budget.py` because it is no longer TV Maze-specific. New budgets are
rows in `catalog.rate_budget`, keyed by source. **TV Maze keeps
`tvmaze.rate_budget` id 1 and its calibration**: migrating a live token bucket
mid-ingest buys nothing, and both upstreams run side by side until cutover. The
divergent-budget warning is now per source — two *sources* on different numbers
are the normal case and say nothing.

`table` and `key_column` are interpolated into SQL rather than bound, which is
unavoidable for an identifier. They may only ever come from the registry.

**Blocks are leased.** "Every upstream request costs a database round-trip" was
sized against 1.8 req/s. At TMDB's 20 req/s it is 20 serialised transactions per
second through one row — roughly 20× the pressure this design was validated at,
on the component whose failure mode is lock timeouts surfacing as job failures.
So a limiter takes `lease` tokens in one locked transaction and spends them
locally, taking lock traffic back to ~1/s.

This does not weaken the cross-process guarantee: the block is deducted
atomically *before* any of it is spent, so no other process can see a token that
has been leased. A process that dies mid-lease forfeits the unspent remainder,
which errs slow — the same direction the refill already errs. A grant may be
short: a caller wanting 25 against a bucket holding 3 takes the 3 and comes
back, so a lease larger than capacity is still grantable and a waiting caller
never blocks other processes out of tokens it is not using.

`lease=1` is the default and is behaviour-identical to the pre-amendment
limiter, token for token. That is what leaves TV Maze untouched, and it is the
reason "do not optimise the round-trip away" above still stands for TV Maze:
leasing is a concession to a rate an order of magnitude higher, not a general
improvement.

The per-instance lease is also why `get_rate_limiter` caching matters more than
before: two instances for one source in one process would hold two leases
against the same budget. `Budget` is a value object rather than three loose
arguments for the same reason — `functools.cache` keys on the literal call, so
`(20, 1.0)`, `(20, 1.0, 1)` and `(20, 1.0, lease=1)` would otherwise be three
cache entries and three leases.

"Multiple waiters retry-poll, so there is no queue and no ordering guarantee"
above now holds only *between* processes. Within one, `acquire` holds a local
`asyncio.Lock` across the wait, so callers of one limiter queue. That is not the
row lock — the transaction is long committed before anything sleeps — and it
costs no throughput, because everyone queued is contending for the same budget
anyway. It does mean a waiter blocks a caller the leased remainder could have
served, which errs slow.

## Amendment (NEU-2700): TMDB's budget lives in ops' TMDB proxy

**TMDB has no bucket here any more.** tvbf and backlotter share one TMDB account
and one outbound IP, so TMDB limits them as one consumer, and a bucket in this
app's Postgres could only ever see this app. ops ADR-0012 puts the one TMDB
budget in **tmdb-proxy**, the only path from the VM to `api.themoviedb.org/3`:
30 requests per second, at most 16 concurrent, two lanes, callers taking turns
(ops `docs/specs/ops-tmdb-proxy-project-spec.md`). NEU-2697 pointed this app's
client at it. With every TMDB call going through the proxy, this app's own
limiter capped it at 20 req/s inside the proxy's 30 and did nothing else, so
NEU-2700 deleted it:

- `TMDBClient` builds no limiter and takes no `limiter=`.
- The `tmdb` entry left `rate_budget.BUCKETS`, and migration `c4f8a1d37e96`
  deleted its row from `catalog.rate_budget`.
- `TMDB_RATE_LIMIT_REQUESTS` and `TMDB_RATE_LIMIT_WINDOW_SECONDS` are gone.
- So is the credential. `TMDB_READ_ACCESS_TOKEN` was a second copy of a token
  the proxy holds; the client sends no `Authorization` header and the proxy
  adds its own. `TMDB_BASE_URL` is required, with no default naming TMDB, so a
  container without it refuses to start instead of going around the proxy.

**Everything this ADR decided still holds for the budgets that stay**: TV Maze's
(the airdate oracle, NEU-1145) and DeepInfra's (NEU-1099), both rows of
`catalog.rate_budget`, both `lease=1`. The cross-process problem is the same
one, solved in a different place for TMDB: a budget has to live where every
caller it binds can see it. For two processes of one app that is the app's
database. For two apps it is a service in front of the upstream.

**Block leasing has no caller now.** The first amendment added it for TMDB's
rate. In the code the lease was one window's worth, `max(1, calls)`, so 20
(some docs said 25; a lease above capacity is short-granted, so 25 would have
behaved as 20). No registered source runs fast enough to need it. The mechanism
and its tests stay: deleting it would be a second change, and it is what the
next fast upstream that belongs to this app alone would use.

**What the client keeps is its answer to a 429.** The proxy makes an over-budget
request wait, for up to 20 s, and answers 429 with an integer `Retry-After` only
past that. `TMDBClient` waits a 429 out without spending its retry attempts,
honouring `Retry-After` and falling back to an exponential backoff capped at
60 s when the header is missing or unparseable. That is the whole of this app's
part in TMDB's pacing.

*Rejected:* keeping the limiter as a second line of defence. It defends
nothing the proxy does not, it holds this app to 20 of the proxy's 30 requests
per second for no reason, and it keeps a row, two settings and a lease calculation that every reader has to
understand before learning they do not matter.

*Rejected:* keeping the credential so that `TMDB_BASE_URL` alone could switch
the app back to TMDB. That was step 1's rollback, on purpose (ops spec,
decision 14). It is also a standing way around the budget, and a second place
the token has to be rotated. After this amendment the rollback is a code
revert.
