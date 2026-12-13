"""Matching the model's `because` titles against a seeded history (NEU-3033).

The strength rule is pinned by the unit tests. What only a database can answer is
the fold, which runs in Postgres, and which of a real user's shows
`load_candidates` admits.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import update

from tvbf.app.models import UserShowRating, UserShowWatch
from tvbf.app.repos import episode_watch_repo
from tvbf.catalog.models import Episode, Show
from tvbf.recommendations.anchors import AnchorCandidates, load_candidates, match_each

NOW = datetime.now(UTC)
AIRED = NOW.date() - timedelta(days=30)

LINE_OF_DUTY = 966_001
HAPPY_VALLEY = 966_002
BROADCHURCH = 966_003
SHOGUN = 966_004
BAD = 966_005
LATER = 966_006
JUST_STARTED = 966_007
SHAMELESS_UK = 966_008
SHAMELESS_US = 966_009
PEAKY_STRONG = 966_010
PEAKY_WEAK = 966_011

RATED = {
    LINE_OF_DUTY: "4.0",
    HAPPY_VALLEY: "5.0",
    BROADCHURCH: "3.5",
    SHOGUN: "4.5",
    BAD: "1.5",
    SHAMELESS_UK: "4.0",
    SHAMELESS_US: "4.5",
    PEAKY_STRONG: "4.5",
}


@pytest.fixture
async def user_id(session, make_user):
    user = await make_user(email="anchors@example.com", display_name="Anchors")
    names = {
        LINE_OF_DUTY: "Line of Duty",
        HAPPY_VALLEY: "Happy Valley",
        BROADCHURCH: "Broadchurch",
        SHOGUN: "Shōgun",
        BAD: "Bad Show",
        LATER: "Later",
        JUST_STARTED: "Just Started",
        SHAMELESS_UK: "Shameless",
        SHAMELESS_US: "Shameless",
        PEAKY_STRONG: "Peaky Blinders",
        PEAKY_WEAK: "Peaky Blinders",
    }
    session.add_all([Show(id=show_id, name=name) for show_id, name in names.items()])
    await session.flush()
    session.add_all(
        [
            Episode(
                id=show_id * 10 + n,
                show_id=show_id,
                season_number=1,
                episode_number=n,
                air_date=AIRED,
            )
            for show_id in (JUST_STARTED, PEAKY_WEAK)
            for n in range(1, 5)
        ]
    )
    session.add_all(
        [
            UserShowRating(user_id=user.id, show_id=show_id, stars=Decimal(stars))
            for show_id, stars in RATED.items()
        ]
    )
    session.add_all(
        [
            UserShowWatch(user_id=user.id, show_id=LATER),
            UserShowWatch(user_id=user.id, show_id=JUST_STARTED),
            UserShowWatch(user_id=user.id, show_id=PEAKY_WEAK),
        ]
    )
    await session.flush()
    await episode_watch_repo.bulk_mark(
        session,
        user_id=user.id,
        episode_ids=[JUST_STARTED * 10 + 1, PEAKY_WEAK * 10 + 1],
        watched_at=NOW,
    )
    await session.flush()
    return user.id


async def _match(session, user_id, *offered: str) -> tuple[int, ...]:
    candidates = await load_candidates(session, user_id=user_id)
    (matched,) = await match_each(session, [list(offered)], candidates)
    return matched


class TestMatch:
    async def test_an_exact_title_and_a_folded_one_both_match(self, session, user_id):
        matched = await _match(session, user_id, "Line of Duty", "shogun", "HAPPY VALLEY!")

        assert matched == (LINE_OF_DUTY, SHOGUN, HAPPY_VALLEY)

    @pytest.mark.parametrize(
        "title",
        [
            pytest.param("The Wire", id="not in the history at all"),
            pytest.param("Bad Show", id="not liked"),
            pytest.param("Later", id="interested"),
            pytest.param("Just Started", id="liked only by membership"),
            pytest.param("Shameless", id="two strong liked shows fold alike"),
            pytest.param("Peaky Blinders", id="a strong show sharing a weak one's title"),
        ],
    )
    async def test_anything_but_one_strong_liked_show_is_dropped(self, session, user_id, title):
        assert await _match(session, user_id, title, "Broadchurch") == (BROADCHURCH,)

    async def test_a_repeated_show_keeps_its_first_position(self, session, user_id):
        matched = await _match(session, user_id, "Broadchurch", "Line of Duty", "broadchurch")

        assert matched == (BROADCHURCH, LINE_OF_DUTY)

    async def test_every_recommendation_is_matched_in_one_fold(self, session, user_id):
        candidates = await load_candidates(session, user_id=user_id)

        matched = await match_each(
            session, [["Line of Duty"], [], ["Happy Valley", "Nope"]], candidates
        )

        assert matched == [(LINE_OF_DUTY,), (), (HAPPY_VALLEY,)]

    async def test_a_show_rated_down_is_no_longer_a_candidate(self, session, user_id):
        """Collect loads candidates when it reads the answer (B11): a show the
        user has since rated down cannot become an anchor."""
        await session.execute(
            update(UserShowRating)
            .where(UserShowRating.user_id == user_id, UserShowRating.show_id == LINE_OF_DUTY)
            .values(stars=Decimal("2.0"))
        )

        assert await _match(session, user_id, "Line of Duty") == ()


async def test_no_candidates_answers_without_a_query(session):
    """A user with nothing strong gets empty anchors everywhere, and is not
    charged a fold for it."""
    assert await match_each(session, [["Anything"], []], AnchorCandidates()) == [(), ()]
