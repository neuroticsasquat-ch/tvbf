"""Which of the user's shows a recommendation may be attributed to (NEU-3033).

The model names, per recommendation, one to three titles from the payload's
`liked` rows (`prompt.Suggestion.because`). Those names become **anchors**, the
shows the show page lists as "Because you liked X, Y and Z", only after this
module has checked them against the user's own history. The line is a claim about
the viewer, so nothing the model wrote reaches it unchecked.

## Only a strong LIKED row may be an anchor

`taste.classify` calls a show LIKED when it is rated 3.5 or more, when at least
half of it has been watched, *or* when it is in My Shows with one episode watched
and not abandoned. That last clause is someone one episode into a show they have
not judged, and "Because you liked" would overclaim there. `is_strong` drops it:
every anchor is a show the viewer rated 3.5 or more or watched at least half of.
**The wording on the show page depends on this rule**, so relaxing it means
changing the wording to one that claims less (spec D3, D4).

## Matching is exact on the fold, and unique

The model is told to copy the title as written, and the payload's titles are
`catalog.show.name`, so the match is a lookup and not a fuzzy search. The offered
strings are folded by Postgres in one round trip, because the codebase has one
fold and it runs there (`sql_fold`). A title that folds onto two of the user's
strong LIKED shows (the UK and US *Shameless*) is dropped: the model sends no
year, and naming the wrong one is the false statement this module exists to
prevent.
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from sqlalchemy import ARRAY, Text, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.app.repos import show_repo
from tvbf.recommendations.taste import (
    LIKED_PCT,
    LIKED_STARS,
    TasteLabel,
    TasteSignal,
    taste_for_user,
)
from tvbf.sql_fold import folded

MAX_ANCHORS = 3
"""How many anchors one recommendation keeps, in the model's order.

Enforced here and by `ck_user_recommendation_anchor_position`, because the
output schema cannot cap a list (spec §4).
"""


@dataclass(frozen=True, slots=True)
class AnchorCandidates:
    """The user's LIKED shows keyed by folded title, and which of them are strong.

    Every LIKED show is keyed, not only the strong ones, because every LIKED show
    is a `liked` row the model can see: a title two of them fold to is ambiguous
    whether or not both are strong, and is refused rather than guessed. Only a
    show in `strong` can then be kept.
    """

    by_folded_title: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    strong: frozenset[int] = frozenset()


def is_strong(signal: TasteSignal) -> bool:
    """Whether this show may be named as a reason: LIKED, and rated or watched enough.

    `stars` is the raw effective rating `classify` read, not the payload's rounded
    one, so the boundary is the tier's own.
    """
    if signal.label is not TasteLabel.LIKED:
        return False
    if signal.stars is not None and signal.stars >= LIKED_STARS:
        return True
    return signal.completion.pct >= LIKED_PCT


def candidates_from(
    signals: Mapping[int, TasteSignal], titles: Mapping[int, show_repo.ShowTitle]
) -> AnchorCandidates:
    """The candidates from signals and titles a caller already holds. Pure.

    A LIKED show with no title (an unmirrored id) cannot be named in the payload,
    so it cannot be named back, and is left out.
    """
    by_folded: dict[str, list[int]] = defaultdict(list)
    strong: set[int] = set()
    for show_id, signal in signals.items():
        title = titles.get(show_id)
        if title is None or signal.label is not TasteLabel.LIKED:
            continue
        by_folded[title.folded_name].append(show_id)
        if is_strong(signal):
            strong.add(show_id)
    return AnchorCandidates(
        {key: tuple(sorted(ids)) for key, ids in by_folded.items()}, frozenset(strong)
    )


async def load_candidates(
    db: AsyncSession, *, user_id: UUID, now: datetime | None = None
) -> AnchorCandidates:
    """The candidates as the user's history stands now, for collect.

    Collect reads an answer a day after the payload was built, and loads the
    never-recommend set afresh for the same reason (B11): a show the user has
    since rated down must not become an anchor.
    """
    signals = await taste_for_user(db, user_id=user_id, now=now)
    liked = sorted(
        show_id for show_id, signal in signals.items() if signal.label is TasteLabel.LIKED
    )
    titles = await show_repo.titles_for_ids(db, liked)
    return candidates_from(signals, titles)


async def match_each(
    db: AsyncSession, offered: Sequence[Sequence[str]], candidates: AnchorCandidates
) -> list[tuple[int, ...]]:
    """Each recommendation's offered titles as show ids, in one round trip.

    Per list: a title folding onto exactly one LIKED show, and that show strong,
    is kept; one folding onto none or several is dropped, and a repeated show keeps its first
    position. Not capped: `keep` caps, after the recommended show itself is
    removed.
    """
    distinct = sorted({title for titles in offered for title in titles})
    if not distinct or not candidates.strong:
        return [() for _ in offered]
    folds = await _fold_all(db, distinct)

    matched: list[tuple[int, ...]] = []
    for titles in offered:
        ids: list[int] = []
        for title in titles:
            found = candidates.by_folded_title.get(folds[title], ())
            if len(found) == 1 and found[0] in candidates.strong and found[0] not in ids:
                ids.append(found[0])
        matched.append(tuple(ids))
    return matched


def keep(matched: Sequence[int], *, recommended_show_id: int) -> tuple[int, ...]:
    """The anchors one row stores: never the recommended show, at most `MAX_ANCHORS`.

    The first rule cannot fire today, because a strong LIKED show is on the
    never-recommend list and so is never a row. It is one comparison, and a show
    recommended because the viewer liked it would be a line that says nothing.
    """
    return tuple(show_id for show_id in matched if show_id != recommended_show_id)[:MAX_ANCHORS]


async def _fold_all(db: AsyncSession, titles: Sequence[str]) -> dict[str, str]:
    """`sql_fold.folded` over each title, as one query."""
    offered = func.unnest(literal(list(titles), ARRAY(Text))).table_valued("title").render_derived()
    rows = (await db.execute(select(offered.c.title, folded(offered.c.title)))).all()
    return {title: folded_title for title, folded_title in rows}
