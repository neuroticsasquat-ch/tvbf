"""The poll grid `outstanding` names, and the batch tables' two vocabularies (NEU-2562).

`next_poll` is pure: the first clock-aligned grid point strictly after `now`,
5, 15 or 30 minutes apart by the open batch's age (spec §7.2).
"""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from tvbf.app.models import RecommendationBatch, RecommendationBatchRequest
from tvbf.app.repos import recommendation_batch_repo as batches
from tvbf.recommendations.cohort import Outstanding, next_poll

NOW = datetime(2026, 12, 7, 12, 7, 30, tzinfo=UTC)


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 12, 7, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (timedelta(minutes=10), _at(12, 10)),
        (timedelta(minutes=59, seconds=59), _at(12, 10)),
        (timedelta(hours=1), _at(12, 15)),
        (timedelta(hours=6), _at(12, 15)),
        (timedelta(hours=6, seconds=1), _at(12, 30)),
    ],
)
def test_the_grid_widens_with_the_batch_age(age, expected):
    assert next_poll(NOW, open_batch_created_at=NOW - age, has_undeleted=False) == expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_at(12, 5), _at(12, 10)),
        (_at(12, 55) + timedelta(seconds=1), _at(13, 0)),
        (_at(23, 58), datetime(2026, 12, 8, 0, 0, tzinfo=UTC)),
    ],
)
def test_a_point_on_the_grid_is_not_the_next_one(now, expected):
    created = now - timedelta(minutes=1)
    assert next_poll(now, open_batch_created_at=created, has_undeleted=False) == expected


def test_only_a_delete_left_polls_every_half_hour():
    assert next_poll(NOW, open_batch_created_at=None, has_undeleted=True) == _at(12, 30)


def test_nothing_outstanding_has_no_poll():
    assert next_poll(NOW, open_batch_created_at=None, has_undeleted=False) is None


def test_the_answer_is_in_utc_whatever_the_input():
    eastern = NOW.astimezone(timezone(timedelta(hours=-5)))
    got = next_poll(eastern, open_batch_created_at=None, has_undeleted=True)
    assert got is not None
    assert got == _at(12, 30) and got.utcoffset() == timedelta(0)


def test_the_line_holds_counts_and_a_time_only():
    line = Outstanding(open_batches=1, undeleted_batches=2, next_poll_at=_at(12, 30)).line()
    assert line == (
        '{"outstanding": true, "open_batches": 1, "undeleted_batches": 2, '
        '"next_poll_at": "2026-12-07T12:30:00+00:00"}'
    )


def _check_text(model, name: str) -> str:
    (constraint,) = [c for c in model.__table__.constraints if c.name == name]
    return str(constraint.sqltext)


@pytest.mark.parametrize(
    ("model", "name", "vocabulary"),
    [
        (RecommendationBatch, "ck_recommendation_batch_status", batches.BATCH_STATUSES),
        (RecommendationBatch, "ck_recommendation_batch_provider", batches.PROVIDERS),
        (
            RecommendationBatchRequest,
            "ck_recommendation_batch_request_state",
            batches.REQUEST_STATES,
        ),
    ],
)
def test_each_check_constraint_names_the_repo_vocabulary(model, name, vocabulary):
    """The model writes the list out (the repo imports the model); they must agree."""
    sqltext = _check_text(model, name)
    assert sqltext.count("'") == 2 * len(vocabulary)
    assert all(f"'{value}'" in sqltext for value in vocabulary)
