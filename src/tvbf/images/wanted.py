"""Which files the catalog wants stored, at which sizes (NEU-3282, IM-1).

Every row of the five columns that holds an image path, at the **prefilled
sizes**: posters at w342 and w185, episode stills at w300, headshots at w185 and
watch-provider logos at w92. The larger `image_original` sizes are never
prefilled; the image host stores one when someone asks, and it expires.

Rows of a show with `deleted_upstream_at` set are left out: the show, its seasons
and its episodes. Headshots are every `catalog.person` with a path, credited or
not, because browse and search reach the long tail. Logos belong to no show.

**A scan, not a set.** The catalog names about 2.66M files, and a set of that many
keys is hundreds of megabytes the worker has no other use for. The scan streams
each column's distinct paths, counts them, and keeps only the *missing* keys, and
only as many of those as one run's budget could download. The bucket's own
listing is the one large structure, a dict of key to age in days.
"""

import heapq
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from sqlalchemy import Select, select, union
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import CompoundSelect

from tvbf.catalog import models as m
from tvbf.catalog.images import LOGO, POSTER, PROFILE, STILL

# `catalog/images.py`'s `medium` per kind, and the push icon's poster size (IM-15),
# which is a poster's second prefilled size.
POSTER_SIZES = (POSTER.medium, "w185")
STILL_SIZES = (STILL.medium,)
PROFILE_SIZES = (PROFILE.medium,)
LOGO_SIZES = (LOGO.medium,)

# The image host serves exactly these names (spec §5.1), so a path outside the
# pattern is one the host would 404 and the job could never make reachable.
FILE_PATTERN = re.compile(r"[A-Za-z0-9_-]+\.(?:jpg|png)")

_PAGE = 10_000


@dataclass(frozen=True)
class Source:
    """One kind of image: the query for its distinct paths and the sizes to store."""

    name: str
    paths: Select | CompoundSelect
    sizes: tuple[str, ...]


def sources() -> tuple[Source, ...]:
    """The five columns, in the order a fill takes them (what a user meets first)."""
    live = m.Show.deleted_upstream_at.is_(None)
    show_posters = select(m.Show.poster_path).where(
        m.Show.poster_path.is_not(None), m.Show.poster_path != "", live
    )
    season_posters = (
        select(m.Season.poster_path)
        .join(m.Show, m.Show.id == m.Season.show_id)
        .where(m.Season.poster_path.is_not(None), m.Season.poster_path != "", live)
    )
    return (
        Source(
            "logo",
            select(m.WatchProvider.logo_path)
            .where(m.WatchProvider.logo_path.is_not(None), m.WatchProvider.logo_path != "")
            .distinct(),
            LOGO_SIZES,
        ),
        # `UNION` rather than `UNION ALL`: a one-season show's poster is often its
        # season's too, and one file must be counted once.
        Source("poster", union(show_posters, season_posters), POSTER_SIZES),
        Source(
            "headshot",
            select(m.Person.profile_path)
            .where(m.Person.profile_path.is_not(None), m.Person.profile_path != "")
            .distinct(),
            PROFILE_SIZES,
        ),
        Source(
            "still",
            select(m.Episode.still_path)
            .join(m.Show, m.Show.id == m.Episode.show_id)
            .where(m.Episode.still_path.is_not(None), m.Episode.still_path != "", live)
            .distinct(),
            STILL_SIZES,
        ),
    )


def file_name(path: str) -> str | None:
    """`/abc.jpg` -> `abc.jpg`, or None when the image host would not serve it."""
    name = path.removeprefix("/")
    return name if FILE_PATTERN.fullmatch(name) else None


@dataclass
class Scan:
    """What the catalog wants, against what the bucket holds."""

    wanted: int = 0
    present: int = 0
    # How many wanted files the bucket holds at each age in whole days. Ages top out
    # near the bucket's 150-day lifecycle, so this stays a few hundred entries
    # whatever the catalog's size, and it is all the run needs to judge and report
    # the oldest file and how many are past the age limit (NEU-3283).
    ages: Counter[int] = field(default_factory=Counter)
    # The wanted, stored files due for renewal, oldest first, at most `renew_limit`
    # of them as `(age_days, key)`.
    renewable: list[tuple[int, str]] = field(default_factory=list)
    # Every due file, including those past the limit.
    renewable_total: int = 0
    # Paths the host would not serve (an extension outside `.jpg` / `.png`), once each.
    skipped: int = 0
    # The first missing keys in fill order, at most `missing_limit` of them.
    missing: list[str] = field(default_factory=list)
    # Every missing key, including those past the limit.
    missing_total: int = 0


async def scan(
    session: AsyncSession,
    stored: Mapping[str, int],
    *,
    missing_limit: int,
    renew_after_days: int,
    renew_limit: int | None = None,
    on_batch: Callable[[], Awaitable[None]] | None = None,
) -> Scan:
    """Walk the catalog's wanted keys once, counting and collecting what needs work.

    `stored` maps each key the bucket holds to its age in whole days. A wanted key
    it lacks is **missing**; one it holds at `renew_after_days` or more is
    **renewable**. Only the oldest `renew_limit` renewable keys are kept (all of
    them when it is None), in a bounded heap, so a run with renewal due on the
    whole catalog does not hold 2.6M tuples. `on_batch` is awaited every page of
    paths (a run's heartbeat).
    """
    result = Scan()
    heap: list[tuple[int, str]] = []
    for source in sources():
        stream = await session.stream_scalars(source.paths.execution_options(yield_per=_PAGE))
        seen = 0
        async for path in stream:
            name = file_name(path)
            if name is None:
                result.skipped += 1
                continue
            for size in source.sizes:
                key = f"{size}/{name}"
                result.wanted += 1
                age = stored.get(key)
                if age is not None:
                    result.present += 1
                    result.ages[age] += 1
                    if age >= renew_after_days:
                        result.renewable_total += 1
                        if renew_limit is None or len(heap) < renew_limit:
                            heapq.heappush(heap, (age, key))
                        elif renew_limit and age > heap[0][0]:
                            heapq.heappushpop(heap, (age, key))
                    continue
                result.missing_total += 1
                if len(result.missing) < missing_limit:
                    result.missing.append(key)
            seen += 1
            if on_batch is not None and seen % _PAGE == 0:
                await on_batch()
    result.renewable = sorted(heap, reverse=True)
    return result
