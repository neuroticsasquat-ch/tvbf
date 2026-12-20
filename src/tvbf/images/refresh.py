"""The daily image job's run: store every catalog image ahead of time (NEU-3282).

The image host stores an image only once someone asks for it, so in a TMDB outage
every image nobody opened recently would be missing, which is most of the catalog.
This job fills the bucket in advance, at the **prefilled sizes** (project spec
§6.3, IM-1), and the spec is `docs/specs/tvbf-self-hosted-images-project-spec.md`.
A run also **renews** ageing files and **judges its own outcome** (NEU-3283, §6.3
step 3 and §6.4).

## A run

1. List the bucket: each key it holds and that file's age in whole days. A listing
   that fails fails the run, because every file would otherwise read as missing and
   be fetched again.
2. Scan the catalog (`wanted.scan`) against that listing, counting and collecting
   the missing keys, and the stored ones at `IMAGES_RENEW_AFTER_DAYS` or more,
   no more of either than one run could download.
3. Download what is missing, then **renew** what is due, oldest first, until the
   **budget** runs out, from TMDB's image CDN under the shared `tmdb_images` rate
   budget, and write each file under the key `{size}/{file}` with the content
   type TMDB sent, which is the image host's own key and header (§5.2). A renewal
   is the same download written over the same key, which resets the bucket's
   150-day lifecycle clock. Only files the catalog names at a prefilled size are
   renewed: an on-demand size (`w780`, `original`) is never in the scan, so it
   expires (IM-11, IM-14), and so does a replaced image the catalog no longer names.
   There is no renewal cap of its own: the first fill is spread over about five
   weeks, so renewals come due spread too (IM-16).
4. Judge the outcome (below) and finalize, with the counts in the run's `detail`.

## When a run fails (§6.4, IM-7)

It finalizes `failed` (so the job exits 1 and pings `status=down`), with its
`detail` still written, when at the end:

- coverage is under `IMAGES_MIN_COVERAGE` (0 never fails, it only logs), or
- a stored file the catalog names at a prefilled size is older than
  `IMAGES_MAX_AGE_DAYS`. A file renewed this run no longer counts, and a file TMDB
  answers 404 for on renewal does, because it is what the bucket's lifecycle will
  delete at 150 days; or
- the bucket cannot be listed or the catalog scanned (it raises, and
  `run_images_refresh_job` finalizes `failed`).

A single download failure never fails the run.

## The budget

`IMAGES_RUN_BUDGET_MINUTES` of *downloading*: the clock starts when step 3 does,
so a slow listing does not eat it, and stops new downloads at the end of it.
Downloads in flight finish. At the default 60 minutes and 20 a second that is
about 72,000 files a day, so the first fill takes about five weeks (IM-16), and
every run in between ends with `budget_exhausted` true. That is the job working,
not a failure. The run's live `ingest_run` row holds the worker's deploys
(NEU-2548), which is what the budget bounds.

## What a download's outcome counts as

- **Stored** (or **renewed**): written, and counted in `shows_processed`.
- **404:** TMDB has no such file. Counted and skipped, not retried. The key is
  tried again tomorrow: the bucket cannot record a miss, and a file TMDB lacks
  today may have it tomorrow. A handful of them costs a handful of tokens.
- **429:** `Retry-After` pauses every worker for that long, and the file is tried
  again without using an attempt. One that keeps being refused is a failure.
- **Anything else** (a 5xx, a timeout, a body that is not an image, a bucket write
  that raises): retried, then counted in `shows_failed`. A single failure never
  fails the run.
"""

import asyncio
import logging
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.catalog.runs import finalize_run, record_progress
from tvbf.config import Settings
from tvbf.db import SessionLocal
from tvbf.images import wanted
from tvbf.images.cdn import Download, DownloadFailed, ImageCDN, RateLimited
from tvbf.images.store import ImageStore, open_store
from tvbf.rate_budget import Budget, get_rate_limiter
from tvbf.telemetry import record_handled_exception

log = logging.getLogger(__name__)

SessionFactory = Callable[[], AsyncSession]

# Downloads in flight at once. At 20 a second and a few hundred milliseconds a
# file this keeps the rate, not the pool, the thing that binds.
DOWNLOAD_CONCURRENCY = 20
# Tries of one file for a failure that is not a 429, and the pause that grows
# between them.
ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 2.0
# 429s one file may meet before it is given up on as a failure.
MAX_RATE_LIMITS_PER_FILE = 20
# How often the run row says it is alive. `find_live_run` calls a run dead after
# `INGEST_STALE_RUN_MINUTES` (15) without progress, so a run that listed for longer
# than that would be cancelled under its own feet.
HEARTBEAT_SECONDS = 30.0
LIST_HEARTBEAT_EVERY = 10_000


class Fetcher(Protocol):
    """One download. `ImageCDN` is one; a test's stub is another."""

    async def fetch(self, key: str) -> Download | None: ...


@dataclass
class RefreshResult:
    wanted: int = 0
    already_stored: int = 0
    stored: int = 0
    renewed: int = 0
    not_found: int = 0
    failed: int = 0
    skipped: int = 0
    budget_exhausted: bool = False
    # Wanted, stored files by age in whole days; renewals move one to age 0.
    ages: Counter[int] = field(default_factory=Counter)
    # What failed the run: coverage under the floor, files past the age limit.
    problems: list[str] = field(default_factory=list)

    @property
    def oldest_age_days(self) -> int | None:
        """Age of the oldest wanted file the bucket holds, None when it holds none."""
        return max((age for age, n in self.ages.items() if n > 0), default=None)

    def older_than(self, days: int) -> int:
        return sum(n for age, n in self.ages.items() if age > days)

    @property
    def coverage(self) -> float:
        """The share of the wanted files the bucket now holds. 1 when nothing is wanted."""
        if not self.wanted:
            return 1.0
        return (self.already_stored + self.stored) / self.wanted

    def detail(self) -> dict[str, Any]:
        return {
            "wanted": self.wanted,
            "already_stored": self.already_stored,
            "stored": self.stored,
            "renewed": self.renewed,
            "not_found": self.not_found,
            "failed": self.failed,
            "skipped": self.skipped,
            "coverage": round(self.coverage, 4),
            "oldest_age_days": self.oldest_age_days,
            "budget_exhausted": self.budget_exhausted,
        }


class Progress:
    """The run row's heartbeat and its stored / failed counts, written at most every 30 s."""

    def __init__(self, session_factory: SessionFactory, run_id: UUID, clock: Callable[[], float]):
        self._session_factory = session_factory
        self._run_id = run_id
        self._clock = clock
        self._last = clock()
        self._stored = 0
        self._failed = 0
        self._lock = asyncio.Lock()

    def stored(self) -> None:
        self._stored += 1

    def failed(self) -> None:
        self._failed += 1

    async def beat(self) -> None:
        if self._clock() - self._last < HEARTBEAT_SECONDS:
            return
        await self.flush()

    async def flush(self) -> None:
        async with self._lock:
            stored, failed = self._stored, self._failed
            self._stored = self._failed = 0
            self._last = self._clock()
            async with self._session_factory() as s:
                await record_progress(s, self._run_id, processed_delta=stored, failed_delta=failed)
                await s.commit()


class Pause:
    """A run-wide wait: one 429's `Retry-After` stops every worker, not just its own."""

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._until = 0.0

    def hold(self, seconds: float) -> None:
        self._until = max(self._until, self._clock() + seconds)

    async def wait(self, beat: Callable[[], Awaitable[None]], interval: float) -> None:
        """Sleep out the hold, calling `beat` at least every `interval` seconds.

        A pause can last minutes and a file can meet several, during which nothing
        settles and so nothing else beats: without this the run row would go
        `INGEST_STALE_RUN_MINUTES` without progress and read as dead, which lets a
        second run start beside it and a deploy past the worker's gate.
        """
        while (delay := self._until - self._clock()) > 0:
            await asyncio.sleep(min(delay, interval))
            await beat()


async def list_stored(
    store: ImageStore, progress: Progress, *, now: datetime | None = None
) -> dict[str, int]:
    """Every key the bucket holds, with its age in whole days (never negative).

    An `int`, not a timestamp: ages stay under a few hundred, so the values are
    mostly CPython's shared small integers and the dict costs little over a set.
    """
    now = now or datetime.now(UTC)
    keys: dict[str, int] = {}
    async for obj in store.list():
        keys[obj.key] = max(0, (now - obj.last_modified).days)
        if len(keys) % LIST_HEARTBEAT_EVERY == 0:
            await progress.beat()
    return keys


async def _settle(
    key: str,
    *,
    cdn: Fetcher,
    store: ImageStore,
    pause: Pause,
    progress: Progress,
    result: RefreshResult,
    attempts: int,
    backoff: float,
    renewing: bool,
) -> bool:
    """Download and store one file, counting how it ended. True iff it was written."""
    tries = 0
    rate_limits = 0
    while True:
        await pause.wait(progress.beat, HEARTBEAT_SECONDS)
        try:
            download = await cdn.fetch(key)
            if download is None:
                result.not_found += 1
                return False
            await store.put(key, download.data, download.content_type)
        except RateLimited as exc:
            rate_limits += 1
            pause.hold(exc.retry_after)
            if rate_limits < MAX_RATE_LIMITS_PER_FILE:
                continue
            error: Exception = exc
        except Exception as exc:
            tries += 1
            if tries < attempts:
                await asyncio.sleep(backoff * tries)
                continue
            error = exc
        else:
            if renewing:
                result.renewed += 1
            else:
                result.stored += 1
            progress.stored()
            await progress.beat()
            return True
        result.failed += 1
        progress.failed()
        if not isinstance(error, DownloadFailed | RateLimited | httpx.HTTPError):
            record_handled_exception(error)
        log.warning("image %s: gave up: %s: %s", key, type(error).__name__, error)
        await progress.beat()
        return False


async def run_images_refresh(
    *,
    session_factory: SessionFactory,
    store: ImageStore,
    cdn: Fetcher,
    run_id: UUID,
    rate_per_second: int,
    budget_seconds: float,
    concurrency: int = DOWNLOAD_CONCURRENCY,
    attempts: int = ATTEMPTS,
    backoff: float = RETRY_BACKOFF_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    renew_after_days: int = 120,
    max_age_days: int = 135,
    min_coverage: float = 0.0,
    now: datetime | None = None,
) -> RefreshResult:
    """One run, finalized `succeeded` or `failed` (§6.4).

    Raises, unfinalized, when it cannot list the bucket or scan the catalog.
    """
    result = RefreshResult()
    progress = Progress(session_factory, run_id, clock)

    stored = await list_stored(store, progress, now=now)
    log.info("images refresh: the bucket holds %d file(s)", len(stored))
    await progress.flush()

    # Downloads cannot outnumber the tokens the budget holds, plus those in flight.
    missing_limit = math.ceil(rate_per_second * budget_seconds) + concurrency
    async with session_factory() as s:
        scanned = await wanted.scan(
            s,
            stored,
            missing_limit=missing_limit,
            renew_after_days=renew_after_days,
            renew_limit=missing_limit,
            on_batch=progress.beat,
        )
    del stored
    result.wanted = scanned.wanted
    result.already_stored = scanned.present
    result.skipped = scanned.skipped
    result.ages = scanned.ages
    log.info(
        "images refresh: %d file(s) wanted, %d stored, %d missing, %d due for renewal, "
        "%d path(s) skipped",
        scanned.wanted,
        scanned.present,
        scanned.missing_total,
        scanned.renewable_total,
        scanned.skipped,
    )

    # What a run does, in order: store what is missing, then renew oldest first.
    # One queue and one budget, so a renewal never has a cap of its own (IM-16).
    work = [(key, None) for key in scanned.missing]
    work += [(key, age) for age, key in scanned.renewable]
    deadline = clock() + budget_seconds
    pause = Pause(clock)
    cursor = 0

    async def worker() -> None:
        nonlocal cursor
        while cursor < len(work) and clock() < deadline:
            key, age = work[cursor]
            cursor += 1
            written = await _settle(
                key,
                cdn=cdn,
                store=store,
                pause=pause,
                progress=progress,
                result=result,
                attempts=attempts,
                backoff=backoff,
                renewing=age is not None,
            )
            if written and age is not None:
                # It is a new file now: it no longer counts against the age limit.
                result.ages[age] -= 1
                result.ages[0] += 1

    await asyncio.gather(*(worker() for _ in range(max(1, concurrency))))

    # True while work is left unsettled: the clock ran out, or the run took every key
    # it had collected and more were due. A 404 or a failure counts as settled, so a
    # day that ends with only those left reads as not exhausted.
    settled = result.stored + result.renewed + result.not_found + result.failed
    result.budget_exhausted = scanned.missing_total + scanned.renewable_total > settled

    # Coverage counts what the run itself stored, which `coverage` already adds.
    if min_coverage > 0 and result.coverage < min_coverage:
        result.problems.append(
            f"coverage {result.coverage:.2%} is under the floor of {min_coverage:.2%}"
        )
    too_old = result.older_than(max_age_days)
    if too_old:
        result.problems.append(
            f"{too_old} stored file(s) the catalog names are older than {max_age_days} days "
            f"(the oldest is {result.oldest_age_days})"
        )

    await progress.flush()
    status = "failed" if result.problems else "succeeded"
    async with session_factory() as s:
        await finalize_run(
            s,
            run_id,
            status=status,
            error="; ".join(result.problems) or None,
            detail=result.detail(),
        )
        await s.commit()
    log.info(
        "images refresh: %d stored, %d renewed, %d not found, %d failed, coverage %.2f%%, "
        "oldest %s day(s)%s",
        result.stored,
        result.renewed,
        result.not_found,
        result.failed,
        result.coverage * 100,
        result.oldest_age_days,
        ", budget exhausted" if result.budget_exhausted else "",
    )
    for problem in result.problems:
        log.error("images refresh failed: %s", problem)
    return result


async def run_images_refresh_job(run_id: UUID, settings: Settings) -> None:
    """One run, wired from settings and guaranteed to finalize.

    The shape every scheduled body has: the entrypoint awaits this, and anything
    escaping it would leave a `running` row for the stale-run cleanup to find.
    """
    try:
        limiter = get_rate_limiter(
            "tmdb_images",
            Budget(
                calls=settings.images_rate_per_second,
                window_seconds=1.0,
                lease=settings.images_rate_per_second,
            ),
        )
        async with httpx.AsyncClient(timeout=30.0) as client:
            await run_images_refresh(
                session_factory=SessionLocal,
                store=open_store(settings),
                cdn=ImageCDN(client, limiter),
                run_id=run_id,
                rate_per_second=settings.images_rate_per_second,
                budget_seconds=settings.images_run_budget_minutes * 60.0,
                renew_after_days=settings.images_renew_after_days,
                max_age_days=settings.images_max_age_days,
                min_coverage=settings.images_min_coverage,
                # At least one worker per download a second, so raising the rate
                # setting is honoured while a file takes up to a second.
                concurrency=max(DOWNLOAD_CONCURRENCY, settings.images_rate_per_second),
            )
    except Exception as e:
        log.exception("images refresh crashed")
        record_handled_exception(e)
        async with SessionLocal() as s:
            await finalize_run(s, run_id, status="failed", error=str(e))
            await s.commit()
