"""The nightly refresh of tracked shows' watch-provider offers (NEU-2963).

Every pass test drives `run_watch_providers_refresh` with a stub client — no
HTTP — and reads the stored offer rows and the run row afterwards, because the
ticket's criteria are about what the tables hold, not what the pass returns.
"""

import logging
from datetime import UTC, datetime

import httpx
from sqlalchemy import insert, select

from tvbf.app.models import UserShowWatch
from tvbf.catalog import models as cm
from tvbf.catalog.runs import create_run
from tvbf.tmdb import watch_providers
from tvbf.tmdb.api_payloads import TMDBWatchProviders
from tvbf.tmdb.upsert import write_show_watch_providers
from tvbf.tmdb.watch_providers import (
    MissingWatchProviderResults,
    run_watch_providers_refresh,
    shows_to_refresh,
)

# Well clear of the browse fixtures' catalog and of the trending tests' range.
_ID = 9_700_000

NETFLIX = 8
HULU = 15
BBC = 38


def _next_id() -> int:
    global _ID
    _ID += 1
    return _ID


def _offer(provider_id: int, priority: int = 1) -> dict:
    return {
        "provider_id": provider_id,
        "provider_name": f"Provider {provider_id}",
        "logo_path": f"/{provider_id}.jpg",
        "display_priority": priority,
    }


def _body(**countries: dict) -> dict:
    """A `/tv/{id}/watch/providers` body: `US={"flatrate": [8]}` and so on."""
    return {
        "id": 1,
        "results": {
            code: {
                "link": f"https://www.themoviedb.org/tv/1/watch?locale={code}",
                **{
                    kind: [_offer(p) if isinstance(p, int) else _offer(*p) for p in providers]
                    for kind, providers in kinds.items()
                },
            }
            for code, kinds in countries.items()
        },
    }


class StubClient:
    """Answers per TMDB id: a body, or an exception to raise. Records every call."""

    def __init__(self, answers: dict[int, dict | Exception]):
        self.answers = answers
        self.calls: list[int] = []

    async def get_tv_watch_providers(self, series_id: int) -> dict:
        self.calls.append(series_id)
        answer = self.answers[series_id]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.themoviedb.org/3/tv/1/watch/providers")
    return httpx.HTTPStatusError(
        f"{status}", request=request, response=httpx.Response(status, request=request)
    )


async def _seed_show(
    session,
    *,
    tmdb_id: int | None,
    tracked_by=None,
    tombstoned: bool = False,
    offers: dict | None = None,
) -> int:
    """A show, optionally in a user's My Shows and carrying offers already."""
    show_id = _next_id()
    session.add(
        cm.Show(
            id=show_id,
            name=f"Show {show_id}",
            tmdb_id=tmdb_id,
            deleted_upstream_at=datetime.now(UTC) if tombstoned else None,
        )
    )
    await session.flush()
    if tracked_by is not None:
        await session.execute(insert(UserShowWatch).values(user_id=tracked_by, show_id=show_id))
    if offers is not None:
        await write_show_watch_providers(
            session, show_id=show_id, providers=TMDBWatchProviders.model_validate(offers)
        )
    await session.commit()
    return show_id


async def _offers(session, show_id: int) -> set[tuple[str, str, int, int | None]]:
    """`(country, kind, provider tmdb_id, display_priority)` for one show."""
    rows = await session.execute(
        select(
            cm.ShowWatchProvider.country_code,
            cm.ShowWatchProvider.offer_type,
            cm.WatchProvider.tmdb_id,
            cm.ShowWatchProvider.display_priority,
        )
        .join(cm.WatchProvider, cm.WatchProvider.id == cm.ShowWatchProvider.provider_id)
        .where(cm.ShowWatchProvider.show_id == show_id)
        .execution_options(populate_existing=True)
    )
    return {(code, kind, provider, priority) for code, kind, provider, priority in rows}


async def _run(session, client: StubClient, **kwargs):
    run_id = await create_run(session, kind="watch_providers_refresh")
    await session.commit()
    result = await run_watch_providers_refresh(
        session_factory=lambda: session, client=client, run_id=run_id, **kwargs
    )
    run = (
        await session.execute(
            select(cm.IngestRun)
            .where(cm.IngestRun.id == run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return result, run


async def _user_id(make_user):
    return (await make_user()).id


# --- the writer ---------------------------------------------------------------


async def test_the_writer_creates_an_unseen_country_and_touches_no_watermark(session):
    show_id = await _seed_show(session, tmdb_id=_next_id())
    synced = (
        await session.execute(select(cm.Show.tmdb_synced_at).where(cm.Show.id == show_id))
    ).scalar_one()

    await write_show_watch_providers(
        session,
        show_id=show_id,
        providers=TMDBWatchProviders.model_validate(_body(ZZ={"flatrate": [NETFLIX]})),
    )
    await session.commit()

    assert (
        await session.execute(select(cm.Country.iso_3166_1).where(cm.Country.iso_3166_1 == "ZZ"))
    ).scalar_one() == "ZZ"
    assert await _offers(session, show_id) == {("ZZ", "flatrate", NETFLIX, 1)}
    assert (
        await session.execute(
            select(cm.Show.tmdb_synced_at)
            .where(cm.Show.id == show_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one() == synced


# --- the work list --------------------------------------------------------------


async def test_only_tracked_mirrored_live_shows_are_in_the_work_list(session, make_user):
    user = await _user_id(make_user)
    tracked = await _seed_show(session, tmdb_id=_next_id(), tracked_by=user)
    untracked_tmdb = _next_id()
    await _seed_show(session, tmdb_id=untracked_tmdb)
    await _seed_show(session, tmdb_id=None, tracked_by=user)
    tombstoned_tmdb = _next_id()
    await _seed_show(session, tmdb_id=tombstoned_tmdb, tracked_by=user, tombstoned=True)

    assert [s.id for s in await shows_to_refresh(session)] == [tracked]

    tracked_tmdb = (
        await session.execute(select(cm.Show.tmdb_id).where(cm.Show.id == tracked))
    ).scalar_one()
    client = StubClient({tracked_tmdb: _body()})
    await _run(session, client)
    assert client.calls == [tracked_tmdb]


# --- the pass ---------------------------------------------------------------------


async def test_a_tracked_shows_offers_are_rewritten_from_the_response(session, make_user):
    user = await _user_id(make_user)
    tmdb_id = _next_id()
    show_id = await _seed_show(
        session, tmdb_id=tmdb_id, tracked_by=user, offers=_body(US={"flatrate": [NETFLIX]})
    )
    assert await _offers(session, show_id) == {("US", "flatrate", NETFLIX, 1)}

    client = StubClient({tmdb_id: _body(US={"flatrate": [HULU], "buy": [(BBC, 4)]})})
    result, run = await _run(session, client)

    assert await _offers(session, show_id) == {
        ("US", "flatrate", HULU, 1),
        ("US", "buy", BBC, 4),
    }
    assert run.status == "succeeded"
    assert (run.shows_processed, run.shows_failed) == (1, 0)
    assert (result.fetched, result.changed, result.changed_us) == (1, 1, 1)


async def test_an_empty_response_clears_the_shows_offers(session, make_user):
    user = await _user_id(make_user)
    tmdb_id = _next_id()
    show_id = await _seed_show(
        session, tmdb_id=tmdb_id, tracked_by=user, offers=_body(US={"flatrate": [NETFLIX]})
    )

    result, run = await _run(session, StubClient({tmdb_id: {"id": tmdb_id, "results": {}}}))

    assert await _offers(session, show_id) == set()
    assert run.status == "succeeded"
    assert result.cleared == 1


async def test_a_response_without_results_is_a_failure_and_leaves_the_rows(session, make_user):
    user = await _user_id(make_user)
    tmdb_id = _next_id()
    show_id = await _seed_show(
        session, tmdb_id=tmdb_id, tracked_by=user, offers=_body(US={"flatrate": [NETFLIX]})
    )

    result, run = await _run(session, StubClient({tmdb_id: {"id": tmdb_id}}))

    assert await _offers(session, show_id) == {("US", "flatrate", NETFLIX, 1)}
    assert run.status == "succeeded"
    assert run.shows_failed == 1
    assert result.failed == 1


async def test_one_failing_show_leaves_the_run_succeeded_and_the_others_written(session, make_user):
    user = await _user_id(make_user)
    broken, fine = _next_id(), _next_id()
    await _seed_show(session, tmdb_id=broken, tracked_by=user)
    fine_id = await _seed_show(session, tmdb_id=fine, tracked_by=user)

    client = StubClient({broken: _status_error(500), fine: _body(US={"flatrate": [NETFLIX]})})
    _, run = await _run(session, client)

    assert run.status == "succeeded"
    assert (run.shows_processed, run.shows_failed) == (1, 1)
    assert await _offers(session, fine_id) == {("US", "flatrate", NETFLIX, 1)}


async def test_a_404_leaves_the_rows_and_is_not_a_failure(session, make_user):
    user = await _user_id(make_user)
    gone = _next_id()
    show_id = await _seed_show(
        session, tmdb_id=gone, tracked_by=user, offers=_body(US={"flatrate": [NETFLIX]})
    )
    # With a threshold of one, a 404 counted toward the abort would fail the run.
    result, run = await _run(session, StubClient({gone: _status_error(404)}), failure_threshold=1)

    assert await _offers(session, show_id) == {("US", "flatrate", NETFLIX, 1)}
    assert run.status == "succeeded"
    assert run.shows_failed == 0
    assert result.gone == 1


async def test_a_write_that_fails_is_rolled_back(session, make_user, monkeypatch):
    """A failure after the write has run leaves the show's rows as they were."""
    user = await _user_id(make_user)
    tmdb_id = _next_id()
    show_id = await _seed_show(
        session, tmdb_id=tmdb_id, tracked_by=user, offers=_body(US={"flatrate": [NETFLIX]})
    )

    async def _write_then_fail(session, *, show_id, providers):
        await write_show_watch_providers(session, show_id=show_id, providers=providers)
        raise RuntimeError("the commit never happens")

    monkeypatch.setattr(watch_providers, "write_show_watch_providers", _write_then_fail)
    _, run = await _run(session, StubClient({tmdb_id: _body(US={"flatrate": [HULU]})}))

    assert await _offers(session, show_id) == {("US", "flatrate", NETFLIX, 1)}
    assert (run.shows_processed, run.shows_failed) == (0, 1)


async def test_a_404_between_failures_does_not_reset_the_streak(session, make_user):
    user = await _user_id(make_user)
    first, gone, second = _next_id(), _next_id(), _next_id()
    for tmdb_id in (first, gone, second):
        await _seed_show(session, tmdb_id=tmdb_id, tracked_by=user)

    client = StubClient(
        {first: _status_error(500), gone: _status_error(404), second: _status_error(500)}
    )
    _, run = await _run(session, client, failure_threshold=2)

    assert run.status == "failed"
    assert run.error == "2 consecutive show failures"


async def test_consecutive_failures_abort_the_run(session, make_user):
    user = await _user_id(make_user)
    tmdb_ids = [_next_id() for _ in range(5)]
    for tmdb_id in tmdb_ids:
        await _seed_show(session, tmdb_id=tmdb_id, tracked_by=user)

    client = StubClient({t: MissingWatchProviderResults("broken") for t in tmdb_ids})
    result, run = await _run(session, client, failure_threshold=3)

    assert run.status == "failed"
    assert run.error == "3 consecutive show failures"
    assert client.calls == tmdb_ids[:3]
    assert result.aborted


async def test_changed_compares_country_kind_and_provider_only(session, make_user):
    """A priority reshuffle is not a change; a change in GB is, and not one in the US."""
    user = await _user_id(make_user)
    reshuffled, gb_only = _next_id(), _next_id()
    stored = _body(US={"flatrate": [(NETFLIX, 1)]}, GB={"flatrate": [(BBC, 1)]})
    await _seed_show(session, tmdb_id=reshuffled, tracked_by=user, offers=stored)
    await _seed_show(session, tmdb_id=gb_only, tracked_by=user, offers=stored)

    client = StubClient(
        {
            reshuffled: _body(US={"flatrate": [(NETFLIX, 9)]}, GB={"flatrate": [(BBC, 7)]}),
            gb_only: _body(US={"flatrate": [(NETFLIX, 1)]}, GB={"flatrate": [(HULU, 1)]}),
        }
    )
    result, _ = await _run(session, client)

    assert (result.fetched, result.changed, result.changed_us) == (2, 1, 0)


async def test_a_mass_clear_fails_the_run_and_names_both_numbers(session, make_user):
    user = await _user_id(make_user)
    answers: dict[int, dict | Exception] = {}
    for index in range(20):
        tmdb_id = _next_id()
        offers = _body(US={"flatrate": [NETFLIX]})
        await _seed_show(session, tmdb_id=tmdb_id, tracked_by=user, offers=offers)
        answers[tmdb_id] = _body() if index % 2 else offers

    result, run = await _run(session, StubClient(answers))

    assert result.cleared == 10
    assert run.status == "failed"
    assert run.error is not None
    assert "10 of 20" in run.error
    # Reported, not prevented: the clears were committed.
    assert run.shows_processed == 20


async def test_failed_shows_stay_in_the_mass_clear_denominator(session, make_user):
    """10 cleared of 20 that had offers fails; 10 of 50, with 30 failing, does not."""
    user = await _user_id(make_user)
    offers = _body(US={"flatrate": [NETFLIX]})
    answers: dict[int, dict | Exception] = {}
    for index in range(50):
        tmdb_id = _next_id()
        await _seed_show(session, tmdb_id=tmdb_id, tracked_by=user, offers=offers)
        if index < 10:
            answers[tmdb_id] = _body()
        elif index < 20:
            answers[tmdb_id] = offers
        else:
            # Spread out, so no streak reaches the default threshold.
            answers[tmdb_id] = _status_error(500) if index % 4 else offers

    result, run = await _run(session, StubClient(answers))

    assert (result.cleared, result.had_offers) == (10, 50)
    assert run.status == "succeeded"


async def test_a_small_clear_does_not_fail_the_run(session, make_user):
    user = await _user_id(make_user)
    cleared, kept = _next_id(), _next_id()
    offers = _body(US={"flatrate": [NETFLIX]})
    await _seed_show(session, tmdb_id=cleared, tracked_by=user, offers=offers)
    await _seed_show(session, tmdb_id=kept, tracked_by=user, offers=offers)

    result, run = await _run(session, StubClient({cleared: _body(), kept: offers}))

    assert result.cleared == 1
    assert run.status == "succeeded"


async def test_the_final_log_line_carries_the_six_counts(session, make_user, caplog):
    user = await _user_id(make_user)
    changed, cleared, gone, failed = (_next_id() for _ in range(4))
    offers = _body(US={"flatrate": [NETFLIX]})
    for tmdb_id in (changed, cleared, gone, failed):
        await _seed_show(session, tmdb_id=tmdb_id, tracked_by=user, offers=offers)

    client = StubClient(
        {
            changed: _body(US={"flatrate": [HULU]}),
            cleared: _body(),
            gone: _status_error(404),
            failed: _status_error(500),
        }
    )
    with caplog.at_level(logging.INFO, logger="tvbf.tmdb.watch_providers"):
        await _run(session, client)

    assert caplog.records[-1].getMessage() == (
        "watch providers refresh: 4 in the work list, 2 fetched, 2 changed (2 in the US), "
        "1 cleared, 1 gone upstream, 1 failed"
    )
