"""Which liked shows may be named as a recommendation's reason, without a database (NEU-3033).

The show page says "Because you liked X", so an anchor must be a show the viewer
rated 3.5 or more, or watched at least half of. LIKED alone is wider than that.
"""

from datetime import UTC, datetime

import pytest

from tvbf.app.repos.show_repo import ShowTitle
from tvbf.recommendations.anchors import MAX_ANCHORS, candidates_from, is_strong, keep
from tvbf.recommendations.completion import ShowCompletion
from tvbf.recommendations.taste import TasteLabel, TasteSignal, classify

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


def signal(
    *, watched: int = 0, stars: float | None = None, in_my_shows: bool = True
) -> TasteSignal:
    """A signal whose label is `classify`'s own, so no case is a label the tiers cannot give."""
    completion = ShowCompletion(watched_episodes=watched, aired_episodes=10, last_watched_at=NOW)
    return TasteSignal(
        label=classify(completion=completion, in_my_shows=in_my_shows, stars=stars, now=NOW),
        completion=completion,
        stars=stars,
        in_my_shows=in_my_shows,
        added_at=NOW,
    )


class TestIsStrong:
    @pytest.mark.parametrize(
        "kwargs",
        [
            pytest.param({"stars": 3.5}, id="rated exactly the LIKED boundary"),
            pytest.param({"stars": 5.0, "watched": 1}, id="rated high, barely watched"),
            pytest.param({"watched": 5}, id="half watched, unrated"),
            pytest.param({"watched": 10, "in_my_shows": False}, id="finished, never added"),
        ],
    )
    def test_a_rated_or_half_watched_liked_show_is_strong(self, kwargs):
        assert is_strong(signal(**kwargs))

    def test_a_show_liked_only_for_being_in_my_shows_is_not(self):
        """The clause D3 exists for: one episode in, unrated, in My Shows. LIKED,
        but "Because you liked it" would overclaim."""
        weak = signal(watched=1)

        assert weak.label is TasteLabel.LIKED
        assert not is_strong(weak)

    @pytest.mark.parametrize(
        "kwargs",
        [
            pytest.param({"stars": 2.0, "watched": 10}, id="not liked, finished"),
            pytest.param({"watched": 0}, id="interested"),
            pytest.param({"stars": 3.0, "watched": 4, "in_my_shows": False}, id="the dead band"),
        ],
    )
    def test_nothing_outside_liked_is_strong(self, kwargs):
        assert not is_strong(signal(**kwargs))


class TestCandidatesFrom:
    def test_liked_titled_shows_are_keyed_and_only_strong_ones_marked(self):
        signals = {
            1: signal(stars=4.0),
            2: signal(watched=1),
            3: signal(stars=4.5),
            4: signal(stars=1.0),
        }
        titles = {
            1: ShowTitle(name="Line of Duty", folded_name="lineofduty", year=2012),
            2: ShowTitle(name="Happy Valley", folded_name="happyvalley", year=2014),
            4: ShowTitle(name="Bad", folded_name="bad", year=2020),
        }

        candidates = candidates_from(signals, titles)

        assert candidates.by_folded_title == {"lineofduty": (1,), "happyvalley": (2,)}
        assert candidates.strong == frozenset({1})

    def test_two_shows_folding_alike_are_both_kept_so_the_match_can_refuse_them(self):
        signals = {7: signal(stars=4.0), 3: signal(watched=10)}
        titles = {
            7: ShowTitle(name="Shameless", folded_name="shameless", year=2011),
            3: ShowTitle(name="Shameless", folded_name="shameless", year=2004),
        }

        assert candidates_from(signals, titles).by_folded_title == {"shameless": (3, 7)}


class TestKeep:
    def test_it_drops_the_recommended_show_and_caps_in_order(self):
        assert keep((4, 9, 2, 8, 5), recommended_show_id=9) == (4, 2, 8)
        assert len(keep(tuple(range(10)), recommended_show_id=-1)) == MAX_ANCHORS
