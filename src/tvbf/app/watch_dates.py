"""The watch date an air date stands in for, and the one-off re-date (NEU-3491).

A **bulk mark** (CONTEXT.md) says nothing about when each episode was seen, so its
rows take noon UTC of the episode's air date, never later than the mark itself
(ADR-0018). `air_date_watch_date` is that rule's one definition, as SQL:
`episode_watch_repo.bulk_mark_by_air_date` writes new rows with it and `redate`
below corrects the rows older bulk marks stamped with the click. Don't restate it
in Python for either.

**Noon, not midnight.** A card shows a watch date in the viewer's local time, and
noon UTC reads as the air date itself from UTC-11 to UTC+11. Midnight UTC, which
the Next Episode import wrote, reads as the day before across the Americas.

`report` and `redate` are `python -m tvbf.jobs.bulk_watch_redate`'s two halves.
They tell rows apart by the UTC time of day of `watched_at` alone, because no
column records how a row was written:

- exactly 00:00:00 is an **import row**;
- exactly 12:00:00 is an **air-date row**, already right;
- two or more rows of one user and one show on any other single instant are a
  **past bulk group**. A single-episode mark takes its own `datetime.now(UTC)`, to
  the microsecond, so two of them never share one. A row alone on its timestamp is
  therefore never touched: a bulk mark that added one row looks the same.
"""

from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta

from sqlalchemy import (
    ColumnElement,
    Date,
    DateTime,
    Subquery,
    Time,
    cast,
    distinct,
    func,
    literal,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from tvbf.app.models import UserEpisodeWatch
from tvbf.catalog.models import Episode

_MIDNIGHT = time(0, 0)
_NOON = time(12, 0)
_IMPORT_SHIFT = timedelta(hours=12)


def air_date_watch_date(
    air_date: InstrumentedAttribute, not_after: ColumnElement[datetime] | InstrumentedAttribute
) -> ColumnElement[datetime]:
    """Noon UTC of `air_date`, or `not_after` when that is earlier.

    Postgres's `least` skips nulls, so an episode with no air date answers
    `not_after` — which is what leaves such a row's date alone in `redate`.
    """
    noon = func.timezone("UTC", cast(air_date, Date) + literal(_NOON, Time()))
    return func.least(noon, not_after, type_=DateTime(timezone=True))


@dataclass(frozen=True)
class RedateCounts:
    """What `redate` would change, or did. Counts only: no user, show or date."""

    bulk_groups: int
    bulk_rows: int
    rows_to_redate: int
    rows_kept: int
    users_affected: int
    import_rows_to_shift: int

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


_utc_time_of_day = cast(func.timezone("UTC", UserEpisodeWatch.watched_at), Time())
_IS_IMPORT_ROW = _utc_time_of_day == literal(_MIDNIGHT, Time())


def _past_bulk_rows() -> Subquery:
    """Every row of every past bulk group, with the date it should carry."""
    candidates = (
        select(
            UserEpisodeWatch.user_id,
            UserEpisodeWatch.episode_id,
            Episode.show_id,
            UserEpisodeWatch.watched_at,
            air_date_watch_date(Episode.air_date, UserEpisodeWatch.watched_at).label("redated"),
            func.count()
            .over(
                partition_by=(
                    UserEpisodeWatch.user_id,
                    Episode.show_id,
                    UserEpisodeWatch.watched_at,
                )
            )
            .label("sharing"),
        )
        .join(Episode, Episode.id == UserEpisodeWatch.episode_id)
        .where(
            _utc_time_of_day.not_in([literal(_MIDNIGHT, Time()), literal(_NOON, Time())]),
        )
        .subquery()
    )
    return select(candidates).where(candidates.c.sharing > 1).subquery()


async def report(session: AsyncSession) -> RedateCounts:
    """Count what `redate` would change. Writes nothing."""
    bulk = _past_bulk_rows()
    moves = bulk.c.redated != bulk.c.watched_at
    groups, rows, to_redate = (
        await session.execute(
            select(
                func.count(distinct(tuple_(bulk.c.user_id, bulk.c.show_id, bulk.c.watched_at))),
                func.count(),
                func.count().filter(moves),
            ).select_from(bulk)
        )
    ).one()
    import_rows = (
        await session.execute(
            select(func.count()).select_from(UserEpisodeWatch).where(_IS_IMPORT_ROW)
        )
    ).scalar_one()
    users = (
        await session.execute(
            select(func.count(distinct(UserEpisodeWatch.user_id))).where(
                or_(
                    _IS_IMPORT_ROW,
                    UserEpisodeWatch.user_id.in_(select(bulk.c.user_id).where(moves)),
                )
            )
        )
    ).scalar_one()
    return RedateCounts(
        bulk_groups=groups,
        bulk_rows=rows,
        rows_to_redate=to_redate,
        rows_kept=rows - to_redate,
        users_affected=users,
        import_rows_to_shift=import_rows,
    )


async def redate(session: AsyncSession) -> RedateCounts:
    """Re-date every past bulk group by air date and move import rows to noon.

    Returns `report`'s counts as they stood before the writes, which is what was
    changed. A second call changes nothing: a re-dated row and a shifted one are
    both at noon, and a kept row's date is already the lesser of the two.

    An import row moves by twelve hours rather than being re-derived, so one whose
    episode's air date was corrected since keeps the day it has.

    The caller owns the transaction.
    """
    counts = await report(session)
    bulk = _past_bulk_rows()
    await session.execute(
        update(UserEpisodeWatch)
        .where(
            UserEpisodeWatch.user_id == bulk.c.user_id,
            UserEpisodeWatch.episode_id == bulk.c.episode_id,
            bulk.c.redated != bulk.c.watched_at,
        )
        .values(watched_at=bulk.c.redated)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(UserEpisodeWatch)
        .where(_IS_IMPORT_ROW)
        .values(watched_at=UserEpisodeWatch.watched_at + _IMPORT_SHIFT)
        .execution_options(synchronize_session=False)
    )
    return counts
