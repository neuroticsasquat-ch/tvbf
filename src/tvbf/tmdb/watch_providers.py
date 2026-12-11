"""The nightly refresh of tracked shows' watch-provider offers (NEU-2963).

A show's offers are rewritten only when a fetch of that show carries the
`watch/providers` namespace, and before this job that meant only the catalog
delta re-fetching a show `/tv/changes` reported. A show TMDB did not report kept
the offers of its last sync, months old for some. This pass re-fetches the
offers of every show someone tracks, every night, one request per show to
`/tv/{id}/watch/providers`, and rewrites them through
`upsert.write_show_watch_providers`. The spec is
`docs/specs/NEU-2963-refresh-watch-providers-nightly.md`.

## The work list

Every `catalog.show` in at least one user's My Shows, with a `tmdb_id` and no
`deleted_upstream_at`, by `id`, read once at the start. The filter is on the
show, not on who tracks it, so a show tracked only by a disabled account is in
it. Shows nobody tracks keep the offers of their last sync: refreshing them is
about 10,000 requests a night for pages nobody opens.

## What a show's outcome counts as

- **Written:** the show's offers are replaced, in the show's own transaction,
  and the consecutive-failure streak resets.
- **404:** TMDB has no such series. The offers are left standing, and it is
  neither a failure nor a step toward the abort, on `is_gone_upstream`'s rule;
  the delta's tombstone pass takes the show out of the work list.
- **A 200 with no `results` object:** a failure, `MissingWatchProviderResults`.
  The absence describes the response, not the show, on
  `MissingRecommendationsNamespace`'s reasoning, and reading it as "no offers"
  would clear a show's rows on a malformed answer.
- **Anything else raising:** a failure, recorded on the run row at the failure
  site, one at a time, as the airdate pass does. `INGEST_CONSECUTIVE_FAILURE_THRESHOLD`
  in a row aborts the run and fetches nothing further.

An empty `results` is not a failure: upstream says the show has no offers, and
the show's rows are cleared.

## The mass-clear rule

At the end of the list, when the fetched shows that had offers and now have
none number at least `CLEARED_MINIMUM` and more than `CLEARED_FRACTION_LIMIT` of
the work list's shows that had offers when the run started, the run is
finalized `failed`. The denominator is read up front, so a show that failed or
was gone upstream still counts in it: a night of failures does not make the
clears that did land look like a larger share. Every write
has already been committed: this reports a night of empty answers, it does not
prevent one, and the next night's run restores the rows if upstream recovered.
Fetching everything before writing anything would prevent it, at the cost of
the per-show commit every pass over the catalog keeps. The minimum keeps a small
or seeded catalog, where one real clear is a large share, from failing.

## The measurement

A show's offers "changed" when its set of (country, kind, provider) differs
before and after the write. Display priority and the TMDB link are not compared,
so a priority reshuffle is not a change. Because the job runs after the delta,
a show the delta re-fetched that night reads as unchanged here, so from the
second night on, **changed** counts the tracked shows whose offers moved without
TMDB reporting them in `/tv/changes`. The first night counts the backlog.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

import httpx
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.app.models import UserShowWatch
from tvbf.catalog import models as m
from tvbf.catalog.runs import finalize_run, record_progress
from tvbf.config import Settings
from tvbf.db import SessionLocal
from tvbf.telemetry import record_handled_exception
from tvbf.tmdb.api_payloads import TMDBWatchProviders
from tvbf.tmdb.client import TMDBClient, is_gone_upstream
from tvbf.tmdb.ingest import SessionFactory, _owned_session
from tvbf.tmdb.upsert import write_show_watch_providers

log = logging.getLogger(__name__)

# The mass-clear rule (module docstring). A run fails when at least this many
# fetched shows lost every offer...
CLEARED_MINIMUM = 10
# ...and they are more than this share of the fetched shows that had offers.
CLEARED_FRACTION_LIMIT = 0.2

# The country whose subset of a show's offers is counted on its own.
US = "US"

# `(country_code, offer_type, provider tmdb_id)`. The provider's TMDB id rather
# than our surrogate, so the stored set and the payload's compare directly.
Offer = tuple[str, str, int]


class WatchProvidersClient(Protocol):
    """The one request this pass makes. `TMDBClient` is one; a test's stub is another."""

    async def get_tv_watch_providers(self, series_id: int) -> dict: ...


class MissingWatchProviderResults(Exception):
    """A 200 whose body has no `results` object.

    A per-show failure rather than "this show has no offers": the endpoint
    always answers with `results`, so its absence describes the response and not
    the show. `TMDBWatchProviders` would parse it as empty and the writer would
    clear the show's rows on a malformed answer.
    """


@dataclass(frozen=True)
class TrackedShow:
    id: int
    tmdb_id: int
    name: str
    # Whether the show had any offer when the work list was read: the mass-clear
    # rule's denominator.
    had_offers: bool = False


@dataclass
class RefreshResult:
    """What one run did.

    `changed`, `changed_us` and `cleared` are over fetched shows; `had_offers`
    is over the work list, as it stood when the run started.
    """

    work_list: int = 0
    fetched: int = 0
    changed: int = 0
    changed_us: int = 0
    cleared: int = 0
    had_offers: int = 0
    gone: int = 0
    failed: int = 0
    aborted: bool = False
    error: str | None = None


async def shows_to_refresh(session: AsyncSession) -> list[TrackedShow]:
    """Every tracked, mirrored, live show, by `id`, and whether it has offers now."""
    tracked = exists().where(UserShowWatch.show_id == m.Show.id)
    has_offers = exists().where(m.ShowWatchProvider.show_id == m.Show.id)
    rows = await session.execute(
        select(m.Show.id, m.Show.tmdb_id, m.Show.name, has_offers.label("had_offers"))
        .where(
            tracked,
            m.Show.tmdb_id.is_not(None),
            m.Show.deleted_upstream_at.is_(None),
        )
        .order_by(m.Show.id)
    )
    return [
        TrackedShow(id=row.id, tmdb_id=row.tmdb_id, name=row.name, had_offers=row.had_offers)
        for row in rows
        if row.tmdb_id is not None
    ]


async def stored_offers(session: AsyncSession, *, show_id: int) -> frozenset[Offer]:
    """The show's offers as they stand, keyed as `offers_in` keys a payload's."""
    rows = await session.execute(
        select(
            m.ShowWatchProvider.country_code,
            m.ShowWatchProvider.offer_type,
            m.WatchProvider.tmdb_id,
        )
        .join(m.WatchProvider, m.WatchProvider.id == m.ShowWatchProvider.provider_id)
        .where(m.ShowWatchProvider.show_id == show_id)
    )
    return frozenset(
        (code, offer_type, tmdb_id) for code, offer_type, tmdb_id in rows if tmdb_id is not None
    )


def offers_in(providers: TMDBWatchProviders) -> frozenset[Offer]:
    """The payload's offers, as `(country, kind, provider tmdb_id)`."""
    return frozenset(
        (code, offer_type, offer.provider_id)
        for code, country in providers.results.items()
        for offer_type, offer in country.offers()
    )


def _in_country(offers: Iterable[Offer], code: str) -> frozenset[Offer]:
    return frozenset(o for o in offers if o[0] == code)


def parse_watch_providers(body: object) -> TMDBWatchProviders:
    """The response, refused when it carries no `results` object."""
    if not isinstance(body, dict) or not isinstance(body.get("results"), dict):
        raise MissingWatchProviderResults("the response carried no results object")
    return TMDBWatchProviders.model_validate(body)


async def refresh_show(
    session: AsyncSession, client: WatchProvidersClient, show: TrackedShow
) -> tuple[frozenset[Offer], frozenset[Offer]]:
    """Fetch and rewrite one show's offers; return its offer set before and after.

    Does not commit: the caller owns the transaction.
    """
    providers = parse_watch_providers(await client.get_tv_watch_providers(show.tmdb_id))
    before = await stored_offers(session, show_id=show.id)
    await write_show_watch_providers(session, show_id=show.id, providers=providers)
    return before, offers_in(providers)


def _tally(result: RefreshResult, before: frozenset[Offer], after: frozenset[Offer]) -> None:
    result.fetched += 1
    if before != after:
        result.changed += 1
    if _in_country(before, US) != _in_country(after, US):
        result.changed_us += 1
    if before and not after:
        result.cleared += 1


def mass_clear(result: RefreshResult) -> str | None:
    """The mass-clear rule's error, or None when the run cleared too few to fail."""
    if result.cleared < CLEARED_MINIMUM:
        return None
    if result.cleared <= CLEARED_FRACTION_LIMIT * result.had_offers:
        return None
    return (
        f"{result.cleared} of {result.had_offers} shows that had offers came back with none "
        f"(more than {CLEARED_FRACTION_LIMIT:.0%}): upstream may be answering empty"
    )


async def run_watch_providers_refresh(
    *,
    session_factory: SessionFactory,
    client: WatchProvidersClient,
    run_id: UUID,
    failure_threshold: int = 10,
) -> RefreshResult:
    """One pass over the work list. Per-show failures are counted, not fatal."""
    result = RefreshResult()

    async with _owned_session(session_factory) as s:
        shows = await shows_to_refresh(s)
    result.work_list = len(shows)
    result.had_offers = sum(show.had_offers for show in shows)
    log.info("watch providers refresh: %d tracked show(s) in the work list", len(shows))

    consecutive_failures = 0
    for show in shows:
        try:
            async with _owned_session(session_factory) as s:
                before, after = await refresh_show(s, client, show)
                await record_progress(s, run_id, processed_delta=1)
                await s.commit()
        except Exception as exc:
            if is_gone_upstream(exc):
                result.gone += 1
                log.info(
                    "show %d (%s): TMDB %d is gone upstream — offers left standing",
                    show.id,
                    show.name,
                    show.tmdb_id,
                )
                continue
            result.failed += 1
            consecutive_failures += 1
            record_handled_exception(exc)
            if isinstance(exc, httpx.HTTPStatusError):
                # Retried to exhaustion by the client already: the status line
                # is the whole story, and a traceback is noise.
                log.warning(
                    "show %d (%s): watch providers refresh failed: %s", show.id, show.name, exc
                )
            else:
                log.exception("show %d (%s): watch providers refresh failed", show.id, show.name)
            # At the failure site, one at a time: `record_progress` increments.
            async with _owned_session(session_factory) as s:
                await record_progress(s, run_id, failed_delta=1)
                await s.commit()
            if consecutive_failures >= failure_threshold:
                result.aborted = True
                result.error = f"{consecutive_failures} consecutive show failures"
                break
        else:
            consecutive_failures = 0
            _tally(result, before, after)

    if result.error is None:
        result.error = mass_clear(result)

    async with _owned_session(session_factory) as s:
        if result.error is not None:
            await finalize_run(s, run_id, status="failed", error=result.error)
        else:
            await finalize_run(s, run_id, status="succeeded")
        await s.commit()

    if result.error is not None:
        log.error("watch providers refresh failed: %s", result.error)
    log.info(
        "watch providers refresh: %d in the work list, %d fetched, %d changed (%d in the US), "
        "%d cleared, %d gone upstream, %d failed",
        result.work_list,
        result.fetched,
        result.changed,
        result.changed_us,
        result.cleared,
        result.gone,
        result.failed,
    )
    return result


def _session_factory() -> AsyncSession:
    return SessionLocal()


async def run_watch_providers_refresh_job(run_id: UUID, settings: Settings) -> None:
    """One pass, wired from settings and guaranteed to finalize.

    The shape `run_trending_snapshot_job` and `run_airdate_reconcile_job` have,
    for the same reason: the scheduled entrypoint awaits this, and anything
    escaping it would leave a `running` row for the stale-run cleanup to find.
    """
    try:
        async with TMDBClient(
            base_url=settings.tmdb_base_url,
            retry_max_attempts=settings.tmdb_retry_max_attempts,
        ) as client:
            await run_watch_providers_refresh(
                session_factory=_session_factory,
                client=client,
                run_id=run_id,
                failure_threshold=settings.ingest_consecutive_failure_threshold,
            )
    except Exception as e:
        log.exception("watch providers refresh crashed")
        record_handled_exception(e)
        async with SessionLocal() as s:
            await finalize_run(s, run_id, status="failed", error=str(e))
            await s.commit()
