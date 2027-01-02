"""Repo-level tests for `episode_watch_repo`: `watched_in` (NEU-100 Path B helper) and
`bulk_mark_by_air_date` (NEU-3491)."""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select, text

from tvbf.app.models import UserEpisodeWatch
from tvbf.app.repos import episode_watch_repo
from tvbf.catalog.models import Episode, Show


async def _seed(session, *, show_id: int, episodes: int = 3) -> Show:
    show = Show(id=show_id, name="S")
    session.add(show)
    await session.flush()
    for i in range(1, episodes + 1):
        session.add(
            Episode(id=show_id * 100 + i, show_id=show.id, season_number=1, episode_number=i)
        )
    await session.flush()
    return show


@pytest.mark.asyncio
async def test_watched_in_returns_subset(session, make_user):
    user = await make_user()
    show = await _seed(session, show_id=920001, episodes=3)
    # Mark episodes 1 and 3 as watched, leave 2 unwatched.
    session.add(
        UserEpisodeWatch(
            user_id=user.id, episode_id=show.id * 100 + 1, watched_at=datetime.now(UTC)
        )
    )
    session.add(
        UserEpisodeWatch(
            user_id=user.id, episode_id=show.id * 100 + 3, watched_at=datetime.now(UTC)
        )
    )
    await session.commit()

    candidates = [show.id * 100 + 1, show.id * 100 + 2, show.id * 100 + 3]
    watched = await episode_watch_repo.watched_in(session, user_id=user.id, episode_ids=candidates)
    assert watched == {show.id * 100 + 1, show.id * 100 + 3}


@pytest.mark.asyncio
async def test_watched_in_empty_input(session, make_user):
    user = await make_user()
    await session.commit()
    assert await episode_watch_repo.watched_in(session, user_id=user.id, episode_ids=[]) == set()


@pytest.mark.asyncio
async def test_watched_in_user_scoped(session, make_user):
    user_a = await make_user(email="ua@example.com", display_name="UA")
    user_b = await make_user(email="ub@example.com", display_name="UB")
    show = await _seed(session, show_id=920002, episodes=2)
    # User A watched ep 1, user B watched ep 2.
    session.add(
        UserEpisodeWatch(
            user_id=user_a.id,
            episode_id=show.id * 100 + 1,
            watched_at=datetime.now(UTC),
        )
    )
    session.add(
        UserEpisodeWatch(
            user_id=user_b.id,
            episode_id=show.id * 100 + 2,
            watched_at=datetime.now(UTC),
        )
    )
    await session.commit()

    candidates = [show.id * 100 + 1, show.id * 100 + 2]
    a_watched = await episode_watch_repo.watched_in(
        session, user_id=user_a.id, episode_ids=candidates
    )
    b_watched = await episode_watch_repo.watched_in(
        session, user_id=user_b.id, episode_ids=candidates
    )
    assert a_watched == {show.id * 100 + 1}
    assert b_watched == {show.id * 100 + 2}


async def _watch_dates(session, user_id) -> dict[int, datetime]:
    rows = await session.execute(
        select(UserEpisodeWatch.episode_id, UserEpisodeWatch.watched_at).where(
            UserEpisodeWatch.user_id == user_id
        )
    )
    return {episode_id: watched_at for episode_id, watched_at in rows}


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # Airing today and marked before noon UTC: a watch date is never in the future.
        (datetime(2026, 8, 12, 9, 30, tzinfo=UTC), datetime(2026, 8, 12, 9, 30, tzinfo=UTC)),
        (datetime(2026, 8, 12, 15, 30, tzinfo=UTC), datetime(2026, 8, 12, 12, 0, tzinfo=UTC)),
    ],
)
async def test_bulk_mark_by_air_date_is_noon_utc_capped_at_now(session, make_user, now, expected):
    user = await make_user()
    show = await _seed(session, show_id=920010, episodes=1)
    episode = await session.get(Episode, show.id * 100 + 1)
    episode.air_date = date(2026, 8, 12)
    await session.flush()
    # Noon is UTC's, whatever timezone the connection is in.
    await session.execute(text("SET LOCAL TIME ZONE 'America/New_York'"))

    await episode_watch_repo.bulk_mark_by_air_date(
        session, user_id=user.id, episode_ids=[episode.id], now=now
    )

    assert await _watch_dates(session, user.id) == {episode.id: expected}


async def test_bulk_mark_by_air_date_keeps_an_earlier_mark(session, make_user):
    user = await make_user()
    show = await _seed(session, show_id=920011, episodes=2)
    first, second = show.id * 100 + 1, show.id * 100 + 2
    for ep_id in (first, second):
        (await session.get(Episode, ep_id)).air_date = date(2020, 3, 14)
    await session.flush()
    marked = datetime(2026, 8, 1, 20, 15, tzinfo=UTC)
    await episode_watch_repo.mark(session, user_id=user.id, episode_id=first, watched_at=marked)

    await episode_watch_repo.bulk_mark_by_air_date(
        session, user_id=user.id, episode_ids=[first, second], now=marked + timedelta(days=1)
    )

    assert await _watch_dates(session, user.id) == {
        first: marked,
        second: datetime(2020, 3, 14, 12, 0, tzinfo=UTC),
    }
