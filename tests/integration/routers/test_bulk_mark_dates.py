"""What a bulk mark dates its episodes, seen through the routes that read it (NEU-3491).

Catching up on old seasons must not make a show look recently watched: a season or
show mark dates each episode by its air date (ADR-0018), and covers aired ones only.
"""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from tvbf.app.models import ActivityEvent, UserEpisodeWatch
from tvbf.catalog.models import Episode, Show

RECENT = 923_001
OLD = 923_002
AIRING = 923_003

#: The old show's first season, and the noon-UTC watch dates it should produce.
FIRST_AIRED, NEWEST_IN_SEASON_1 = date(2015, 3, 1), date(2015, 3, 8)
NEWEST_IN_SEASON_2 = date(2016, 3, 6)


def _noon(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 12, tzinfo=UTC)


def _episode(show_id: int, season: int, number: int, air_date: date | None) -> Episode:
    return Episode(
        id=show_id * 100 + season * 10 + number,
        show_id=show_id,
        season_number=season,
        episode_number=number,
        air_date=air_date,
    )


@pytest.fixture
async def two_shows(authed_client, session):
    """RECENT and OLD, both in My Shows, each left with something unwatched so that
    both stay in Watch Next. RECENT has one single mark, made now."""
    session.add_all([Show(id=RECENT, name="Recent"), Show(id=OLD, name="Old")])
    await session.flush()
    session.add_all(
        [
            _episode(RECENT, 1, 1, date(2014, 1, 5)),
            _episode(RECENT, 1, 2, date(2014, 1, 12)),
            _episode(OLD, 1, 1, FIRST_AIRED),
            _episode(OLD, 1, 2, NEWEST_IN_SEASON_1),
            _episode(OLD, 2, 1, NEWEST_IN_SEASON_2),
        ]
    )
    await session.commit()
    for show_id in (RECENT, OLD):
        assert (await authed_client.put(f"/me/shows/{show_id}")).is_success
    assert (await authed_client.post(f"/me/episodes/{RECENT * 100 + 11}/watched")).is_success


async def _last_watched(client, path: str) -> dict[int, datetime]:
    body = (await client.get(path)).json()
    return {e["show"]["id"]: datetime.fromisoformat(e["last_watched_at"]) for e in body}


async def _watched_order(client) -> list[int]:
    body = (await client.get("/me/watched?sort=last_watched_desc")).json()
    return [e["show"]["id"] for e in body]


async def test_a_season_mark_leaves_an_old_show_behind_one_watched_now(authed_client, two_shows):
    r = await authed_client.post(f"/me/shows/{OLD}/season/1/watched")
    assert r.json() == {"marked": 2}

    for path in ("/me/watch-next", "/me/shows"):
        dates = await _last_watched(authed_client, path)
        assert dates[OLD] == _noon(NEWEST_IN_SEASON_1)
        assert dates[OLD] < dates[RECENT]
    assert await _watched_order(authed_client) == [RECENT, OLD]

    # A single mark afterwards is a real one, and moves the show up.
    before = datetime.now(UTC)
    await authed_client.post(f"/me/episodes/{OLD * 100 + 21}/watched")
    assert (await _last_watched(authed_client, "/me/shows"))[OLD] >= before
    assert await _watched_order(authed_client) == [OLD, RECENT]


async def test_a_show_mark_is_dated_the_same_way(authed_client, two_shows):
    r = await authed_client.post(f"/me/shows/{OLD}/watched")
    assert r.json() == {"marked": 3}

    # Nothing is left to watch, so the show has no Watch Next entry to read.
    dates = await _last_watched(authed_client, "/me/shows")
    assert dates[OLD] == _noon(NEWEST_IN_SEASON_2)
    assert dates[OLD] < dates[RECENT]
    assert await _watched_order(authed_client) == [RECENT, OLD]

    watched = (await authed_client.get("/me/watched")).json()
    (old,) = [e for e in watched if e["show"]["id"] == OLD]
    assert datetime.fromisoformat(old["first_watched_at"]) == _noon(FIRST_AIRED)


async def _watched_ids(session) -> set[int]:
    return set((await session.execute(select(UserEpisodeWatch.episode_id))).scalars())


async def test_a_season_mark_covers_aired_episodes_only(authed_client, session):
    today = datetime.now(UTC).date()
    session.add(Show(id=AIRING, name="Airing"))
    await session.flush()
    aired = [
        _episode(AIRING, 1, 1, today - timedelta(days=7)),
        _episode(AIRING, 1, 2, today),
    ]
    future = _episode(AIRING, 1, 3, today + timedelta(days=7))
    session.add_all([*aired, future, _episode(AIRING, 1, 4, None)])
    await session.commit()
    aired_ids, future_id = {e.id for e in aired}, future.id

    r = await authed_client.post(f"/me/shows/{AIRING}/season/1/watched")
    assert r.json() == {"marked": 2}
    assert await _watched_ids(session) == aired_ids

    # Un-marking is wider: an unaired episode ticked by hand goes with its season.
    await authed_client.post(f"/me/episodes/{future_id}/watched")
    assert await _watched_ids(session) == aired_ids | {future_id}
    await authed_client.delete(f"/me/shows/{AIRING}/season/1/watched")
    assert await _watched_ids(session) == set()


async def test_a_season_with_nothing_aired_is_404_and_writes_nothing(authed_client, session):
    session.add(Show(id=AIRING, name="Airing"))
    await session.flush()
    tomorrow = datetime.now(UTC).date() + timedelta(days=1)
    session.add_all([_episode(AIRING, 1, 1, tomorrow), _episode(AIRING, 1, 2, None)])
    await session.commit()

    r = await authed_client.post(f"/me/shows/{AIRING}/season/1/watched")

    assert r.status_code == 404
    assert r.json()["detail"] == "not_found"
    assert await _watched_ids(session) == set()
    assert (await session.execute(select(ActivityEvent))).first() is None
