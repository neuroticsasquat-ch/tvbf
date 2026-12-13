"""An answer's anchors, from `read_response` through `write_set` (NEU-3033).

The synchronous side takes its candidates from the payload it built, so this goes
through `build_payload` exactly as `synchronous.attempt` does.
"""

import json
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select

from tvbf.app.models import UserRecommendation, UserRecommendationAnchor, UserShowRating
from tvbf.catalog.models import Show
from tvbf.llm.types import LLMResponse
from tvbf.recommendations import answer
from tvbf.recommendations.payload import PROMPT_VERSION, build_payload

MODEL = "claude-opus-5-5"
LIKED_A = 967_001
LIKED_B = 967_002
DARK = 967_010
SHOGUN = 967_011


@pytest.fixture
async def user_id(session, make_user):
    user = await make_user(email="answer-anchors@example.com", display_name="Answer")
    session.add_all(
        [
            Show(id=LIKED_A, name="Line of Duty"),
            Show(id=LIKED_B, name="Happy Valley"),
            Show(id=DARK, name="Dark", first_air_date=date(2017, 12, 1), popularity=90.0),
            Show(id=SHOGUN, name="Shōgun", first_air_date=date(2024, 2, 27), popularity=80.0),
        ]
    )
    await session.flush()
    session.add_all(
        [
            UserShowRating(user_id=user.id, show_id=LIKED_A, stars=Decimal("4.0")),
            UserShowRating(user_id=user.id, show_id=LIKED_B, stars=Decimal("5.0")),
        ]
    )
    await session.flush()
    return user.id


def _response(*entries: dict) -> LLMResponse:
    parsed = {"recommendations": list(entries)}
    return LLMResponse(parsed=parsed, text=json.dumps(parsed), input_tokens=1, output_tokens=1)


def _entry(title: str, year: int, because) -> dict:
    return {"title": title, "release_year": year, "reason": "You will like it.", "because": because}


async def _read_and_write(session, user_id, response: LLMResponse) -> tuple[answer.Attempt, UUID]:
    payload = await build_payload(session, user_id=user_id, model=MODEL)
    attempt = await answer.read_response(
        session,
        response,
        excluded_show_ids=payload.excluded_show_ids,
        anchor_candidates=payload.anchor_candidates,
    )
    written = await answer.write_answer(
        session,
        user_id=user_id,
        attempt=attempt,
        payload_hash=payload.hash,
        compiled_payload=json.loads(payload.json),
        prompt_version=PROMPT_VERSION,
        model=MODEL,
    )
    return attempt, written.id


async def _anchors(session, set_id: UUID) -> dict[int, list[int]]:
    rows = (
        await session.execute(
            select(UserRecommendation.show_id, UserRecommendationAnchor.show_id)
            .join(
                UserRecommendationAnchor,
                UserRecommendationAnchor.recommendation_id == UserRecommendation.id,
            )
            .where(UserRecommendation.set_id == set_id)
            .order_by(UserRecommendation.rank, UserRecommendationAnchor.position)
        )
    ).all()
    anchored: dict[int, list[int]] = {}
    for show_id, anchor_id in rows:
        anchored.setdefault(show_id, []).append(anchor_id)
    return anchored


async def test_anchors_are_stored_in_the_models_order(session, user_id):
    attempt, set_id = await _read_and_write(
        session,
        user_id,
        _response(
            _entry("Dark", 2017, ["Happy Valley", "Line of Duty"]),
            _entry("Shōgun", 2024, ["Line of Duty"]),
        ),
    )

    assert await _anchors(session, set_id) == {DARK: [LIKED_B, LIKED_A], SHOGUN: [LIKED_A]}
    assert (attempt.anchors_offered, attempt.anchors_kept) == (3, 3)


async def test_a_recommendation_whose_anchors_all_fail_is_still_stored(session, user_id):
    """Anchors decorate a recommendation: a bad list costs the anchors, never
    the row, and never the answer's believability."""
    attempt, set_id = await _read_and_write(
        session,
        user_id,
        _response(_entry("Dark", 2017, ["The Wire", "Not A Show"]), _entry("Shōgun", 2024, 7)),
    )

    stored = (
        await session.execute(
            select(UserRecommendation.show_id)
            .where(UserRecommendation.set_id == set_id)
            .order_by(UserRecommendation.rank)
        )
    ).scalars()
    assert list(stored) == [DARK, SHOGUN]
    assert await _anchors(session, set_id) == {}
    assert attempt.believable
    assert (attempt.anchors_offered, attempt.anchors_kept) == (2, 0)
