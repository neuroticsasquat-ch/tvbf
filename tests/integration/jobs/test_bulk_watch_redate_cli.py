"""`python -m tvbf.jobs.bulk_watch_redate` against the database (NEU-3491).

Driven through `run()`, as `test_episode_repoint_cli.py` is, because the exit code and
the JSON on stdout are the contract a production run is read by. One seeded table holds
every shape the re-date tells apart.
"""

import json
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select, text

from tests.fixtures.watches import seed_watches
from tvbf.app import watch_dates
from tvbf.app.models import UserEpisodeWatch
from tvbf.catalog.models import Episode, Show
from tvbf.jobs import bulk_watch_redate
from tvbf.jobs.bulk_watch_redate import _parse_args, run

SHOW, OTHER_SHOW = 9_960_001, 9_960_002
AIRED = date(2015, 3, 1)
NOON_OF_AIRED = datetime(2015, 3, 1, 12, tzinfo=UTC)

CLICK = datetime(2026, 8, 1, 20, 15, 30, 123456, tzinfo=UTC)
LATER_CLICK = datetime(2026, 8, 2, 7, 1, 2, 654321, tzinfo=UTC)
SINGLE = datetime(2026, 8, 3, 21, 0, 0, 1, tzinfo=UTC)
#: The import's midnight, on a day that is no longer the episode's air date.
IMPORTED = datetime(2014, 6, 9, tzinfo=UTC)

BULK_1, BULK_2, UNDATED, AIRED_AFTER, ALONE, IMPORT_1, IMPORT_2 = range(99_600_011, 99_600_018)
OTHER_SHOW_EPISODE = 99_600_021


@pytest.fixture
async def watches(session, make_user):
    """Two users' rows. `first` holds one bulk mark of four episodes, an import, a
    single mark, and two rows sharing an instant across *different* shows; `second`
    holds single marks only. Returns the date each row should end up with."""
    first = (await make_user(email="first@example.com")).id
    second = (await make_user(email="second@example.com")).id
    session.add_all([Show(id=SHOW, name="Show"), Show(id=OTHER_SHOW, name="Other")])
    await session.flush()
    air_dates = {UNDATED: None, AIRED_AFTER: date(2026, 9, 1)}
    session.add_all(
        Episode(
            id=ep_id,
            show_id=SHOW,
            season_number=1,
            episode_number=ep_id - BULK_1 + 1,
            air_date=air_dates.get(ep_id, AIRED),
        )
        for ep_id in range(BULK_1, IMPORT_2 + 1)
    )
    session.add(
        Episode(
            id=OTHER_SHOW_EPISODE,
            show_id=OTHER_SHOW,
            season_number=1,
            episode_number=1,
            air_date=AIRED,
        )
    )
    await session.flush()
    for user_id, episode_ids, watched_at in [
        (first, [BULK_1, BULK_2, UNDATED, AIRED_AFTER], CLICK),
        (first, [ALONE, OTHER_SHOW_EPISODE], LATER_CLICK),
        (first, [IMPORT_1, IMPORT_2], IMPORTED),
        (second, [BULK_1], CLICK),
        (second, [BULK_2], SINGLE),
    ]:
        await seed_watches(session, user_id=user_id, episode_ids=episode_ids, watched_at=watched_at)
    await session.commit()
    return {
        (first, BULK_1): NOON_OF_AIRED,
        (first, BULK_2): NOON_OF_AIRED,
        (first, UNDATED): CLICK,
        (first, AIRED_AFTER): CLICK,
        (first, ALONE): LATER_CLICK,
        (first, OTHER_SHOW_EPISODE): LATER_CLICK,
        (first, IMPORT_1): datetime(2014, 6, 9, 12, tzinfo=UTC),
        (first, IMPORT_2): datetime(2014, 6, 9, 12, tzinfo=UTC),
        (second, BULK_1): CLICK,
        (second, BULK_2): SINGLE,
    }


COUNTS = {
    "bulk_groups": 1,
    "bulk_rows": 4,
    "rows_to_redate": 2,
    "rows_kept": 2,
    "users_affected": 1,
    "import_rows_to_shift": 2,
}


async def _dates(session) -> dict:
    rows = await session.execute(
        select(UserEpisodeWatch.user_id, UserEpisodeWatch.episode_id, UserEpisodeWatch.watched_at)
    )
    return {(user_id, ep_id): at for user_id, ep_id, at in rows}


async def _run(mode: str, capsys) -> dict:
    capsys.readouterr()
    assert await run(_parse_args([mode])) == 0
    # Parsed, so nothing but the object reached stdout.
    return json.loads(capsys.readouterr().out)


async def test_report_counts_and_changes_nothing(session, watches, capsys):
    before = await _dates(session)

    assert await _run("report", capsys) == COUNTS

    assert await _dates(session) == before

    # The times of day are UTC's, whatever timezone the connection is in.
    await session.execute(text("SET LOCAL TIME ZONE 'America/New_York'"))
    assert (await watch_dates.report(session)).to_dict() == COUNTS


async def test_redate_dates_bulk_marks_by_air_date_and_a_second_run_changes_nothing(
    session, watches, capsys
):
    assert await _run("redate", capsys) == COUNTS
    assert await _dates(session) == watches

    # The two kept rows still share an instant, so they still read as a group.
    settled = {
        "bulk_groups": 1,
        "bulk_rows": 2,
        "rows_to_redate": 0,
        "rows_kept": 2,
        "users_affected": 0,
        "import_rows_to_shift": 0,
    }
    assert await _run("report", capsys) == settled
    assert await _run("redate", capsys) == settled
    assert await _dates(session) == watches


async def test_a_failed_redate_leaves_every_row_as_it_was(session, watches, monkeypatch):
    before = await _dates(session)
    redate = watch_dates.redate

    async def _fails_after_writing(db):
        await redate(db)
        raise RuntimeError("connection lost")

    monkeypatch.setattr(watch_dates, "redate", _fails_after_writing)
    with pytest.raises(RuntimeError):
        await run(_parse_args(["redate"]))

    assert await _dates(session) == before


def test_a_failure_exits_one_with_nothing_on_stdout(monkeypatch, capsys):
    def _boom(_args):
        raise RuntimeError("no database")

    monkeypatch.setattr(bulk_watch_redate, "run", _boom)
    monkeypatch.setattr(bulk_watch_redate, "configure_logging", lambda _level: None)

    assert bulk_watch_redate.main(["redate"]) == 1
    assert capsys.readouterr().out == ""
