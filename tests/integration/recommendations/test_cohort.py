"""The weekly cohort as a batch: submit, collect, outstanding (NEU-2562), and the rescue (NEU-2563).

The seam is the batch client (spec §9): every test passes `FakeBatchClient`,
which records its calls and returns scripted states and results, through the
job modules' `make_client` argument. No test reaches DeepInfra, and `respx`
wraps every submit and collect. The rescue's chat call is the second seam,
mocked at the wire as the pass's tests mock it: a test that expects one passes a
`Chat`, and a chat request with none routed fails that user's turn.

The job modules' `run()` is what the tests drive, so the lock, the revision
check and the exit codes are exercised as the process runs them. `main()` is
not, for `test_reconcile_cli.py`'s reason: its `asyncio.run` would rebuild the
loop under the shared engine's pooled connections.
"""

import asyncio
import json
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
import respx
from sqlalchemy import delete, func, select, text, update

from tests.fixtures.handles import new_handle
from tvbf.app.models import (
    SET_STATUS_FAILED,
    SET_STATUS_INSUFFICIENT_HISTORY,
    SET_STATUS_SUCCEEDED,
    RecommendationBatch,
    RecommendationBatchRequest,
    User,
    UserRecommendation,
    UserRecommendationAnchor,
    UserRecommendationSet,
    UserShowRating,
    UserShowWatch,
)
from tvbf.app.repos import recommendation_batch_repo as batches
from tvbf.app.repos import recommendation_repo
from tvbf.catalog.models import Show
from tvbf.config import get_settings
from tvbf.db import engine
from tvbf.jobs import (
    deploy_gate,
    recommendations_collect,
    recommendations_outstanding,
    recommendations_submit,
    weekly_recommendations,
)
from tvbf.jobs.weekly_recommendations import ADVISORY_LOCK_KEY
from tvbf.llm.registry import ANTHROPIC, DEEPINFRA
from tvbf.llm.types import (
    BatchRequest,
    BatchState,
    BatchStatus,
    BatchStillEnding,
    LLMError,
    LLMModelNotFound,
    LLMRequestFailed,
    LLMResponse,
    LLMResponseInvalid,
    StagedBatch,
)
from tvbf.recommendations import answer, cohort, synchronous
from tvbf.recommendations.payload import PROMPT_VERSION, build_payload

MODEL = "deepseek-ai/DeepSeek-V4-Pro-0813"

COMPLETIONS = "https://api.deepinfra.com/v1/openai/chat/completions"

TRACKED = 982_000
"""The first of the ten shows every seeded user tracks: enough to clear the floor."""

CANDIDATE = 983_000
"""The first of the shows nothing tracks: what an answer may resolve to."""

PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHQ$not-a-real-hash"


class FakeBatchClient:
    """The five batch operations, scripted, recording what was asked of them.

    `files` says which provider it plays (NEU-3017): DeepInfra's batch has files
    and a stage that uploads one; Anthropic's has none, so its stage holds the
    requests and its delete is of the batch.
    """

    def __init__(self, *, provider: str = DEEPINFRA) -> None:
        self.provider = provider
        self.files = provider == DEEPINFRA
        self.calls: list[str] = []
        self.uploaded: list[BatchRequest] = []
        self.deleted: list[list[str]] = []
        self.deleted_batches: list[str | None] = []
        self.listed: list[BatchState] = []
        self.create_raises: Exception | None = None
        self.delete_raises: Exception | None = None
        self.state_raises: Exception | None = None
        self.status = BatchStatus.COMPLETED
        self.results: dict[str, LLMResponse | LLMError] = {}

    async def __aenter__(self) -> "FakeBatchClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def stage(self, requests: Sequence[BatchRequest]) -> StagedBatch:
        self.calls.append("stage")
        self.uploaded = list(requests)
        return StagedBatch("file-input" if self.files else None, tuple(requests))

    async def create(self, staged: StagedBatch) -> BatchState:
        self.calls.append("create")
        if self.create_raises is not None:
            raise self.create_raises
        return self._state(BatchStatus.IN_PROGRESS if not self.files else BatchStatus.VALIDATING)

    async def state(self, batch_id: str) -> BatchState:
        self.calls.append("state")
        if self.state_raises is not None:
            raise self.state_raises
        return self._state(self.status)

    async def download(self, state: BatchState) -> dict[str, LLMResponse | LLMError]:
        self.calls.append("download")
        return dict(self.results)

    async def delete(self, batch_id: str | None, file_ids: Iterable[str]) -> None:
        self.calls.append("delete")
        self.deleted.append(list(file_ids))
        self.deleted_batches.append(batch_id)
        if self.delete_raises is not None:
            raise self.delete_raises

    async def list_batches(self) -> list[BatchState]:
        self.calls.append("list")
        return list(self.listed)

    def _state(self, status: BatchStatus) -> BatchState:
        finished = status == BatchStatus.COMPLETED
        files = self.files
        return BatchState(
            id="batch-provider",
            status=status,
            raw_status=status.value,
            input_file_id="file-input" if files else None,
            output_file_id="file-output" if finished and files else None,
            error_file_id="file-error" if finished and files else None,
        )

    def factory(self, provider: str, model: str) -> "FakeBatchClient":
        assert (provider, model) == (self.provider, MODEL)
        return self

    def sweeper(self) -> "FakeBatchClient":
        return self


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("RECOMMENDATION_MODEL", MODEL)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test-key")
    get_settings.cache_clear()
    yield get_settings()
    get_settings.cache_clear()


@pytest.fixture
def fake() -> FakeBatchClient:
    return FakeBatchClient()


@pytest.fixture
async def catalog(session):
    session.add_all(
        [Show(id=TRACKED + n, name=f"Tracked Show {n}", status="Ended") for n in range(10)]
    )
    session.add_all(
        [
            Show(id=CANDIDATE, name="Dark", first_air_date=date(2017, 12, 1), popularity=90.0),
            Show(
                id=CANDIDATE + 1, name="Shōgun", first_air_date=date(2024, 2, 27), popularity=80.0
            ),
        ]
    )
    await session.commit()


async def _users(session, count: int) -> list[User]:
    """`count` users over the floor, oldest first. Rows, not `make_user`: no hashing."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    accounts = [
        User(
            email=f"cohort-user-{n}@example.com",
            password_hash=PASSWORD_HASH,
            display_name=f"Cohort User {n}",
            handle=new_handle(),
            created_at=start + timedelta(seconds=n),
        )
        for n in range(count)
    ]
    session.add_all(accounts)
    await session.flush()
    for account in accounts:
        session.add_all([UserShowWatch(user_id=account.id, show_id=TRACKED + s) for s in range(10)])
    await session.commit()
    return accounts


async def _mark_unchanged(session, user_id: UUID) -> None:
    """Give a user a succeeded set built from the payload they have now."""
    payload = await build_payload(session, user_id=user_id, model=MODEL)
    await recommendation_repo.write_set(
        session,
        user_id=user_id,
        status=SET_STATUS_SUCCEEDED,
        payload_hash=payload.hash,
        prompt_version=PROMPT_VERSION,
        model=MODEL,
        compiled_payload=json.loads(payload.json),
    )
    await session.commit()


def _answer(*titles: tuple[str, int], input_tokens=6_000, output_tokens=900) -> LLMResponse:
    parsed = {
        "recommendations": [
            {"title": title, "release_year": year, "reason": "You will like it."}
            for title, year in titles
        ]
    }
    return LLMResponse(
        parsed=parsed,
        text=json.dumps(parsed),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


def _chat_answer(
    *titles: tuple[str, int], prompt_tokens: int = 7_000, completion_tokens: int = 800
) -> httpx.Response:
    """A chat-completions body in the shape the recordings have."""
    content = json.dumps(_answer(*titles).parsed)
    return httpx.Response(
        200,
        json={
            "choices": [
                {"finish_reason": "stop", "message": {"role": "assistant", "content": content}}
            ],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
        },
    )


def _chat_invalid() -> httpx.Response:
    """A body whose content does not decode: `LLMResponseInvalid`."""
    return httpx.Response(
        200,
        json={
            "choices": [
                {"finish_reason": "stop", "message": {"role": "assistant", "content": "nope"}}
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        },
    )


def _chat_failed() -> httpx.Response:
    """A 400, which the client does not retry: `LLMRequestFailed`, one call."""
    return httpx.Response(400, json={"error": "gone"})


def _chat_withdrawn() -> httpx.Response:
    """As DeepInfra answers once it withdraws the model: `LLMModelNotFound`."""
    return httpx.Response(
        404,
        json={
            "error": {
                "message": f"The model `{MODEL}` does not exist",
                "type": "invalid_request_error",
                "param": None,
                "code": "model_not_found",
            }
        },
    )


class Chat:
    """The chat endpoint, scripted: one response a call, in order, the last repeating."""

    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


async def _submit(settings, fake: FakeBatchClient, sweeper=None) -> int:
    with respx.mock:
        return await recommendations_submit.run(
            settings, make_client=fake.factory, make_sweeper=sweeper
        )


async def _collect(
    settings, fake: FakeBatchClient, chat: Callable[..., Any] | None = None, sweeper=None
) -> int:
    with respx.mock:
        if chat is not None:
            respx.post(COMPLETIONS).mock(side_effect=chat)
        return await recommendations_collect.run(
            settings, make_client=fake.factory, make_sweeper=sweeper
        )


def _with_concurrency(monkeypatch, bound: int):
    """Settings with `RECOMMENDATION_CONCURRENCY` set; `provider`'s teardown clears them."""
    monkeypatch.setenv("RECOMMENDATION_CONCURRENCY", str(bound))
    get_settings.cache_clear()
    return get_settings()


@pytest.fixture
def no_rescue(monkeypatch):
    """Stand the rescue down, so a test sees collect's marking alone (NEU-2562 §6.4)."""

    async def stood_down(settings, model, result) -> None:
        return None

    monkeypatch.setattr(cohort, "_rescue", stood_down)


async def _batches(session) -> list[RecommendationBatch]:
    return list(
        (
            await session.execute(
                select(RecommendationBatch)
                .order_by(RecommendationBatch.created_at)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )


async def _requests(session) -> dict[UUID, RecommendationBatchRequest]:
    rows = (
        (
            await session.execute(
                select(RecommendationBatchRequest).execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    return {row.user_id: row for row in rows}


async def _sets(session, user_id: UUID) -> list[UserRecommendationSet]:
    return list(
        (
            await session.execute(
                select(UserRecommendationSet)
                .where(UserRecommendationSet.user_id == user_id)
                .order_by(UserRecommendationSet.generated_at, UserRecommendationSet.id)
            )
        )
        .scalars()
        .all()
    )


async def _count(session, model) -> int:
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def _snapshot(session) -> tuple:
    """Every column of both batch tables, and how many sets exist."""
    batch_rows = [
        tuple(getattr(b, c.key) for c in RecommendationBatch.__table__.columns)
        for b in await _batches(session)
    ]
    request_rows = sorted(
        (
            tuple(getattr(r, c.key) for c in RecommendationBatchRequest.__table__.columns)
            for r in (await _requests(session)).values()
        ),
        key=str,
    )
    return batch_rows, request_rows, await _count(session, UserRecommendationSet)


async def _advisory_locks() -> int:
    """Advisory locks held in this worker's database, read off `pg_locks`.

    Scoped to the database: every xdist worker has its own, and their locks share
    one `pg_locks`. Not `pg_try_advisory_lock`, which cannot tell a lock leaked on
    a pooled connection from a free one (`test_deploy_gate.py`).
    """
    async with engine.connect() as conn:
        return (
            await conn.execute(
                text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND database = "
                    "(SELECT oid FROM pg_database WHERE datname = current_database())"
                )
            )
        ).scalar_one()


async def _age_past_the_give_up(session) -> None:
    """Move every batch's `created_at` back past the 48-hour give-up."""
    await session.execute(
        update(RecommendationBatch).values(
            created_at=datetime.now(UTC) - cohort.GIVE_UP_AFTER - timedelta(minutes=1)
        )
    )
    await session.commit()


async def _submitted(session, settings, fake, count: int) -> list[User]:
    """`count` users, submitted as one open batch."""
    users = await _users(session, count)
    assert await _submit(settings, fake) == 0
    return users


class TestSubmit:
    async def test_sends_one_request_per_user_who_needs_a_call(
        self, session, catalog, provider, fake
    ):
        users = await _users(session, 4)
        await _mark_unchanged(session, users[3].id)

        assert await _submit(provider, fake) == 0

        assert fake.calls == ["stage", "create"]
        assert len(fake.uploaded) == 3
        (batch,) = await _batches(session)
        assert batch.status == batches.OPEN
        assert (batch.model, batch.prompt_version, batch.request_count) == (
            MODEL,
            PROMPT_VERSION,
            3,
        )
        assert (batch.input_file_id, batch.provider_batch_id) == ("file-input", "batch-provider")
        assert batch.submitted_at is not None
        requests = await _requests(session)
        assert set(requests) == {u.id for u in users[:3]}
        assert {r.state for r in requests.values()} == {batches.PENDING}

    async def test_a_request_line_names_its_row_and_never_its_user(
        self, session, catalog, provider, fake
    ):
        users = await _submitted(session, provider, fake, 2)

        requests = await _requests(session)
        assert {line.custom_id for line in fake.uploaded} == {str(r.id) for r in requests.values()}
        for line in fake.uploaded:
            sent = line.custom_id + line.prompt.system + line.prompt.user
            assert all(str(u.id) not in sent for u in users)

    async def test_the_prompt_is_the_canonical_payload(self, session, catalog, provider, fake):
        (user,) = await _submitted(session, provider, fake, 1)

        payload = await build_payload(session, user_id=user.id, model=MODEL)
        assert payload.json in fake.uploaded[0].prompt.user
        assert (await _requests(session))[user.id].payload_hash == payload.hash

    async def test_a_user_below_the_floor_gets_their_set_and_no_request(
        self, session, catalog, provider, fake
    ):
        (lone,) = await _users(session, 1)
        await session.execute(delete(UserShowWatch).where(UserShowWatch.show_id > TRACKED))
        await session.commit()

        assert await _submit(provider, fake) == 0

        assert fake.calls == []
        assert await _count(session, RecommendationBatch) == 0
        (written,) = await _sets(session, lone.id)
        assert written.status == SET_STATUS_INSUFFICIENT_HISTORY

    async def test_with_a_batch_open_it_sends_nothing(self, session, catalog, provider, fake):
        await _submitted(session, provider, fake, 2)
        fake.calls.clear()

        assert await _submit(provider, fake) == 0

        assert fake.calls == []
        assert len(await _batches(session)) == 1

    async def test_a_second_open_row_is_refused_by_the_table(self, session):
        session.add_all(
            [
                RecommendationBatch(
                    status=status,
                    provider=DEEPINFRA,
                    model=MODEL,
                    prompt_version=PROMPT_VERSION,
                    request_count=1,
                )
                for status in (batches.OPEN, batches.SUBMITTING)
            ]
        )
        with pytest.raises(Exception, match="uq_recommendation_batch_one_open"):
            await session.commit()

    async def test_a_failed_create_drops_the_requests_and_deletes_the_file(
        self, session, catalog, provider, fake
    ):
        await _users(session, 2)
        fake.create_raises = LLMRequestFailed("500 from the model provider (no error code)")

        assert await _submit(provider, fake) == 1

        assert fake.deleted == [["file-input"]]
        (batch,) = await _batches(session)
        assert batch.status == batches.FAILED
        assert batch.closed_at is not None and batch.files_deleted_at is not None
        assert await _count(session, RecommendationBatchRequest) == 0
        assert await _count(session, UserRecommendationSet) == 0

    async def test_a_failed_create_whose_delete_fails_leaves_it_for_collect(
        self, session, catalog, provider, fake
    ):
        await _users(session, 1)
        fake.create_raises = LLMModelNotFound("the provider does not serve the model")
        fake.delete_raises = LLMRequestFailed("1 of 1 provider file(s) could not be deleted")

        assert await _submit(provider, fake) == 1
        (batch,) = await _batches(session)
        assert batch.status == batches.FAILED and batch.files_deleted_at is None
        assert (await cohort.read_outstanding()).undeleted_batches == 1

        fake.delete_raises = None
        fake.calls.clear()
        assert await _collect(provider, fake) == 0
        assert fake.calls == ["delete"]
        (batch,) = await _batches(session)
        assert batch.files_deleted_at is not None

    @pytest.mark.parametrize("cleaner", ["submit", "collect"])
    async def test_a_dead_submit_is_cleaned(self, session, catalog, provider, fake, cleaner):
        (user,) = await _users(session, 1)
        dead = RecommendationBatch(
            status=batches.SUBMITTING,
            provider=DEEPINFRA,
            model=MODEL,
            prompt_version=PROMPT_VERSION,
            request_count=1,
            input_file_id="file-dead",
        )
        session.add(dead)
        await session.flush()
        session.add(
            RecommendationBatchRequest(
                batch_id=dead.id, user_id=user.id, payload_hash="h", compiled_payload={}
            )
        )
        await session.commit()

        run = _submit if cleaner == "submit" else _collect
        assert await run(provider, fake) == 0

        assert fake.deleted[0] == ["file-dead"]
        statuses = {b.id: b.status for b in await _batches(session)}
        assert statuses[dead.id] == batches.FAILED
        if cleaner == "submit":
            # The cleaned row no longer blocks a new batch, which this run sent.
            assert sorted(statuses.values()) == [batches.FAILED, batches.OPEN]
        assert all(r.batch_id != dead.id for r in (await _requests(session)).values())

    async def test_a_compile_that_raises_is_isolated(
        self, session, catalog, provider, fake, monkeypatch
    ):
        broken, fine = await _users(session, 2)
        original = recommendation_repo.get_current_set

        async def flaky(db, *, user_id):
            if user_id == broken.id:
                raise RuntimeError("the read fell over")
            return await original(db, user_id=user_id)

        monkeypatch.setattr(recommendation_repo, "get_current_set", flaky)

        assert await _submit(provider, fake) == 0

        assert set(await _requests(session)) == {fine.id}
        (failed,) = await _sets(session, broken.id)
        assert failed.status == SET_STATUS_FAILED

    async def test_a_dead_submit_whose_delete_fails_exits_1(self, session, catalog, provider, fake):
        session.add(
            RecommendationBatch(
                status=batches.SUBMITTING,
                provider=DEEPINFRA,
                model=MODEL,
                prompt_version=PROMPT_VERSION,
                request_count=0,
                input_file_id="file-dead",
            )
        )
        await session.commit()
        fake.delete_raises = LLMRequestFailed("1 of 1 provider file(s) could not be deleted")

        assert await _collect(provider, fake) == 1

        (batch,) = await _batches(session)
        assert batch.status == batches.FAILED and batch.files_deleted_at is None


class TestCollect:
    async def test_an_answer_is_written_through_the_shared_path(
        self, session, catalog, provider, fake, monkeypatch
    ):
        answered, failed_line, absent = await _submitted(session, provider, fake, 3)
        requests = await _requests(session)
        sent_payload = requests[answered.id].compiled_payload
        fake.results = {
            str(requests[answered.id].id): _answer(
                ("Dark", 2017), input_tokens=1_234, output_tokens=56
            ),
            str(requests[failed_line.id].id): LLMRequestFailed("the request was not answered"),
        }
        read = []
        original = answer.read_response

        async def spy(db, response, **kwargs):
            read.append(response)
            return await original(db, response, **kwargs)

        monkeypatch.setattr(answer, "read_response", spy)

        # The two unanswered are rescued, through the same reading path.
        assert await _collect(provider, fake, Chat(_chat_answer(("Shōgun", 2024)))) == 0

        assert len(read) == 3
        (written,) = await _sets(session, answered.id)
        assert written.status == SET_STATUS_SUCCEEDED
        assert (written.payload_hash, written.compiled_payload) == (
            requests[answered.id].payload_hash,
            sent_payload,
        )
        assert (written.model, written.prompt_version) == (MODEL, PROMPT_VERSION)
        assert (written.input_tokens, written.output_tokens) == (1_234, 56)
        (row,) = (
            await session.execute(
                select(UserRecommendation).where(UserRecommendation.set_id == written.id)
            )
        ).scalars()
        assert row.show_id == CANDIDATE

        after = await _requests(session)
        assert after[answered.id].state == batches.ANSWERED
        assert after[answered.id].set_id == written.id
        assert after[answered.id].compiled_payload is None
        for user in (failed_line, absent):
            (rescued,) = await _sets(session, user.id)
            assert after[user.id].state == batches.RESCUED
            assert after[user.id].set_id == rescued.id
            assert after[user.id].compiled_payload is None
        (batch,) = await _batches(session)
        assert batch.status == batches.COLLECTED and batch.closed_at is not None

    async def test_answers_that_cannot_be_believed_are_marked(
        self, session, catalog, provider, fake, no_rescue
    ):
        parsed, invalid, contract = await _submitted(session, provider, fake, 3)
        requests = await _requests(session)
        nowhere = [(f"Nowhere {n}", 2001) for n in range(3)]
        fake.results = {
            str(requests[parsed.id].id): _answer(("Dark", 2017), *nowhere),
            str(requests[invalid.id].id): LLMResponseInvalid("the body did not decode"),
            # JSON, but not the output contract: nothing parses to write.
            str(requests[contract.id].id): LLMResponse(
                parsed={"answer": "none"}, text="{}", input_tokens=1, output_tokens=1
            ),
        }

        # 1: with the rescue stood down, all three are still rescuable (S8).
        assert await _collect(provider, fake) == 1

        after = await _requests(session)
        (written,) = await _sets(session, parsed.id)
        assert written.status == SET_STATUS_SUCCEEDED
        assert after[parsed.id].state == batches.UNBELIEVABLE
        assert after[parsed.id].set_id == written.id
        assert after[parsed.id].compiled_payload is not None
        for user in (invalid, contract):
            assert after[user.id].state == batches.UNBELIEVABLE
            assert after[user.id].set_id is None
            assert after[user.id].compiled_payload is not None
            assert await _sets(session, user.id) == []

    async def test_a_newer_set_supersedes_the_answer(self, session, catalog, provider, fake):
        (user,) = await _submitted(session, provider, fake, 1)
        await _mark_unchanged(session, user.id)  # a synchronous run, after submit
        requests = await _requests(session)
        fake.results = {str(requests[user.id].id): _answer(("Dark", 2017))}

        assert await _collect(provider, fake) == 0

        assert len(await _sets(session, user.id)) == 1
        after = (await _requests(session))[user.id]
        assert (after.state, after.set_id, after.compiled_payload) == (
            batches.SUPERSEDED,
            None,
            None,
        )

    async def test_a_reading_that_raises_writes_a_failed_set(
        self, session, catalog, provider, fake, monkeypatch
    ):
        broken, fine = await _submitted(session, provider, fake, 2)
        requests = await _requests(session)
        fake.results = {
            str(requests[broken.id].id): _answer(("Shōgun", 2024)),
            str(requests[fine.id].id): _answer(("Dark", 2017)),
        }
        original = answer.read_response

        async def flaky(db, response, **kwargs):
            if response.parsed["recommendations"][0]["title"] == "Shōgun":
                raise RuntimeError("resolution fell over")
            return await original(db, response, **kwargs)

        monkeypatch.setattr(answer, "read_response", flaky)

        # 1: one of two is more than a fifth of the cohort (NEU-2565).
        assert await _collect(provider, fake) == 1

        after = await _requests(session)
        (failed,) = await _sets(session, broken.id)
        assert failed.status == SET_STATUS_FAILED
        assert failed.payload_hash == requests[broken.id].payload_hash
        assert after[broken.id].state == batches.REQUEST_FAILED
        assert after[broken.id].set_id == failed.id
        assert after[broken.id].compiled_payload is None
        assert after[fine.id].state == batches.ANSWERED

    async def test_a_show_excluded_after_submit_is_not_recommended(
        self, session, catalog, provider, fake
    ):
        (user,) = await _submitted(session, provider, fake, 1)
        session.add(UserShowWatch(user_id=user.id, show_id=CANDIDATE))
        await session.commit()
        requests = await _requests(session)
        fake.results = {str(requests[user.id].id): _answer(("Dark", 2017), ("Shōgun", 2024))}

        assert await _collect(provider, fake) == 0

        (written,) = await _sets(session, user.id)
        shows = (
            await session.execute(
                select(UserRecommendation.show_id).where(UserRecommendation.set_id == written.id)
            )
        ).scalars()
        assert list(shows) == [CANDIDATE + 1]

    async def test_anchors_are_matched_against_the_history_at_collect(
        self, session, catalog, provider, fake
    ):
        """NEU-3033, B11's rule for anchors: a show unrated between submit and
        collect is no longer a strong liked show, so it is not stored."""
        (user,) = await _users(session, 1)
        session.add_all(
            [
                UserShowRating(user_id=user.id, show_id=TRACKED, stars=Decimal("4.0")),
                UserShowRating(user_id=user.id, show_id=TRACKED + 1, stars=Decimal("4.5")),
            ]
        )
        await session.commit()
        assert await _submit(provider, fake) == 0
        await session.execute(
            delete(UserShowRating).where(
                UserShowRating.user_id == user.id, UserShowRating.show_id == TRACKED + 1
            )
        )
        await session.commit()
        parsed = {
            "recommendations": [
                {
                    "title": "Dark",
                    "release_year": 2017,
                    "reason": "You will like it.",
                    "because": ["Tracked Show 1", "Tracked Show 0"],
                }
            ]
        }
        fake.results = {
            str((await _requests(session))[user.id].id): LLMResponse(
                parsed=parsed, text=json.dumps(parsed), input_tokens=1, output_tokens=1
            )
        }

        assert await _collect(provider, fake) == 0

        (written,) = await _sets(session, user.id)
        anchors = (
            await session.execute(
                select(UserRecommendationAnchor.show_id)
                .join(
                    UserRecommendation,
                    UserRecommendation.id == UserRecommendationAnchor.recommendation_id,
                )
                .where(UserRecommendation.set_id == written.id)
                .order_by(UserRecommendationAnchor.position)
            )
        ).scalars()
        assert list(anchors) == [TRACKED]

    async def test_an_answer_for_a_deleted_account_is_dropped(
        self, session, catalog, provider, fake
    ):
        gone, kept = await _submitted(session, provider, fake, 2)
        requests = await _requests(session)
        fake.results = {str(r.id): _answer(("Dark", 2017)) for r in requests.values()}
        await session.delete(gone)
        await session.commit()

        assert await _collect(provider, fake) == 0

        assert await _sets(session, gone.id) == []
        assert set(await _requests(session)) == {kept.id}
        assert (await _batches(session))[0].status == batches.COLLECTED

    async def test_files_are_deleted_once_results_are_written(
        self, session, catalog, provider, fake
    ):
        await _submitted(session, provider, fake, 1)
        fake.delete_raises = LLMRequestFailed("1 of 3 provider file(s) could not be deleted")

        assert await _collect(provider, fake) == 1

        assert fake.deleted == [["file-input", "file-output", "file-error"]]
        (batch,) = await _batches(session)
        assert batch.status == batches.COLLECTED and batch.files_deleted_at is None

        fake.delete_raises = None
        fake.calls.clear()
        assert await _collect(provider, fake) == 0

        assert fake.calls == ["delete"]
        assert fake.deleted[-1] == ["file-input", "file-output", "file-error"]
        (batch,) = await _batches(session)
        assert batch.files_deleted_at is not None

    async def test_a_second_collect_does_nothing(self, session, catalog, provider, fake):
        (user,) = await _submitted(session, provider, fake, 1)
        requests = await _requests(session)
        fake.results = {str(requests[user.id].id): _answer(("Dark", 2017))}
        assert await _collect(provider, fake) == 0
        sets = await _count(session, UserRecommendationSet)
        fake.calls.clear()

        assert await _collect(provider, fake) == 0

        assert fake.calls == []
        assert await _count(session, UserRecommendationSet) == sets

    async def test_a_running_batch_is_left_until_48_hours_then_given_up(
        self, session, catalog, provider, fake
    ):
        await _submitted(session, provider, fake, 2)
        fake.status = BatchStatus.IN_PROGRESS

        assert await _collect(provider, fake) == 0
        (batch,) = await _batches(session)
        assert (batch.status, batch.provider_status) == (batches.OPEN, "in_progress")
        assert fake.deleted == []

        await _age_past_the_give_up(session)
        chat = Chat(_chat_answer(("Dark", 2017)))
        assert await _collect(provider, fake, chat) == 0

        (batch,) = await _batches(session)
        assert batch.status == batches.COLLECTED
        # Given up as `unanswered`, then rescued.
        assert {r.state for r in (await _requests(session)).values()} == {batches.RESCUED}
        assert len(chat.requests) == 2
        assert fake.deleted == [["file-input"]]

    async def test_an_unreadable_state_before_48_hours_exits_1(
        self, session, catalog, provider, fake
    ):
        await _submitted(session, provider, fake, 1)
        fake.state_raises = LLMRequestFailed("503 from the model provider (no error code)")

        assert await _collect(provider, fake) == 1

        assert (await _batches(session))[0].status == batches.OPEN

    async def test_a_withdrawn_model_leaves_requests_unanswered_and_exits_1(
        self, session, catalog, provider, fake, monkeypatch
    ):
        """S10: the configured model is the batch's, so the rescue does not start."""
        (user,) = await _submitted(session, provider, fake, 1)
        requests = await _requests(session)
        fake.results = {str(requests[user.id].id): LLMModelNotFound("not served")}
        recorded: list[BaseException] = []
        monkeypatch.setattr(cohort, "record_handled_exception", recorded.append)
        chat = Chat(_chat_answer(("Dark", 2017)))

        assert await _collect(provider, fake, chat) == 1

        assert chat.requests == []
        assert [type(exc) for exc in recorded] == [LLMModelNotFound]
        assert (await _requests(session))[user.id].state == batches.UNANSWERED
        (batch,) = await _batches(session)
        assert batch.status == batches.COLLECTED and batch.files_deleted_at is not None

    @pytest.mark.parametrize(
        ("line", "left"),
        [
            (None, batches.UNANSWERED),
            (LLMResponseInvalid("the body did not decode"), batches.UNBELIEVABLE),
        ],
    )
    async def test_the_next_submit_clears_left_over_payloads(
        self, session, catalog, provider, fake, line, left
    ):
        (user,) = await _submitted(session, provider, fake, 1)
        if line is not None:
            fake.results = {str((await _requests(session))[user.id].id): line}
        # A rescue that stopped early: the model is withdrawn, so it stays rescuable.
        assert await _collect(provider, fake, Chat(_chat_withdrawn())) == 1
        assert (await _requests(session))[user.id].compiled_payload is not None

        assert await _submit(provider, fake) == 0

        rows = (
            (
                await session.execute(
                    select(RecommendationBatchRequest).execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        assert sorted((r.state, r.compiled_payload is None) for r in rows) == sorted(
            [(batches.PENDING, False), (left, True)]
        )

    async def test_a_terminal_batch_with_no_files_leaves_every_request_unanswered(
        self, session, catalog, provider, fake
    ):
        await _submitted(session, provider, fake, 2)
        fake.status = BatchStatus.FAILED

        assert await _collect(provider, fake, Chat(_chat_answer(("Dark", 2017)))) == 0

        # Every one `unanswered`, then rescued.
        assert {r.state for r in (await _requests(session)).values()} == {batches.RESCUED}
        (batch,) = await _batches(session)
        assert batch.status == batches.COLLECTED
        assert fake.deleted == [["file-input"]]

    @pytest.mark.parametrize("old", [False, True])
    async def test_a_download_that_raises(self, session, catalog, provider, fake, monkeypatch, old):
        """Before 48 hours: left open, exit 1. From 48 hours: given up."""
        await _submitted(session, provider, fake, 1)
        if old:
            await _age_past_the_give_up(session)

        async def unreadable(state):
            raise LLMRequestFailed("503 from the model provider (no error code)")

        monkeypatch.setattr(fake, "download", unreadable)

        chat = Chat(_chat_answer(("Dark", 2017)))
        assert await _collect(provider, fake, chat) == (0 if old else 1)

        (batch,) = await _batches(session)
        assert batch.status == (batches.COLLECTED if old else batches.OPEN)
        (request,) = (await _requests(session)).values()
        # Given up as `unanswered` and rescued; a pending request is not rescuable.
        assert request.state == (batches.RESCUED if old else batches.PENDING)
        assert len(chat.requests) == (1 if old else 0)

    async def test_an_unreadable_state_at_48_hours_is_given_up(
        self, session, catalog, provider, fake
    ):
        await _submitted(session, provider, fake, 1)
        await _age_past_the_give_up(session)
        fake.state_raises = LLMRequestFailed("503 from the model provider (no error code)")
        chat = Chat(_chat_answer(("Dark", 2017)))

        assert await _collect(provider, fake, chat) == 0

        assert (await _batches(session))[0].status == batches.COLLECTED
        # Given up as `unanswered`, then rescued.
        assert {r.state for r in (await _requests(session)).values()} == {batches.RESCUED}
        assert len(chat.requests) == 1

    async def test_a_request_whose_failure_cannot_be_recorded_stays_pending(
        self, session, catalog, provider, fake, monkeypatch
    ):
        (user,) = await _submitted(session, provider, fake, 1)
        fake.results = {str((await _requests(session))[user.id].id): _answer(("Dark", 2017))}

        async def broken(*args, **kwargs):
            raise RuntimeError("the database fell over")

        monkeypatch.setattr(answer, "read_response", broken)
        monkeypatch.setattr(recommendation_repo, "write_set", broken)

        assert await _collect(provider, fake) == 1

        assert (await _requests(session))[user.id].state == batches.PENDING
        assert (await _batches(session))[0].status == batches.OPEN
        assert fake.deleted == []


NOWHERE = [(f"Nowhere {n}", 2001) for n in range(3)]
"""Three titles that resolve to nothing: beside one that does, an unbelievable answer."""


async def _request_for(session, user_id: UUID) -> RecommendationBatchRequest:
    return (await _requests(session))[user_id]


async def _set_rows(session, set_id: UUID) -> list[int]:
    return list(
        (
            await session.execute(
                select(UserRecommendation.show_id)
                .where(UserRecommendation.set_id == set_id)
                .order_by(UserRecommendation.rank)
            )
        ).scalars()
    )


class TestRescue:
    """NEU-2563: one real-time call, through the pool, for a request the batch did not settle."""

    async def test_one_unanswered_of_three_is_rescued_by_one_call(
        self, session, catalog, provider, fake
    ):
        first, second, missing = await _submitted(session, provider, fake, 3)
        requests = await _requests(session)
        fake.results = {str(requests[u.id].id): _answer(("Dark", 2017)) for u in (first, second)}
        chat = Chat(_chat_answer(("Shōgun", 2024)))

        assert await _collect(provider, fake, chat) == 0

        assert len(chat.requests) == 1
        after = await _requests(session)
        for user in (first, second):
            assert after[user.id].state == batches.ANSWERED
        (rescued,) = await _sets(session, missing.id)
        assert after[missing.id].state == batches.RESCUED
        assert after[missing.id].set_id == rescued.id
        assert after[missing.id].compiled_payload is None
        assert rescued.status == SET_STATUS_SUCCEEDED
        assert await _set_rows(session, rescued.id) == [CANDIDATE + 1]
        assert (rescued.model, rescued.prompt_version) == (MODEL, PROMPT_VERSION)
        assert (rescued.input_tokens, rescued.output_tokens) == (7_000, 800)
        # SQL NULL, not JSON `null`: "rescuable" reads `IS NOT NULL`.
        cleared = (
            await session.execute(
                select(func.count())
                .select_from(RecommendationBatchRequest)
                .where(RecommendationBatchRequest.compiled_payload.is_(None))
            )
        ).scalar_one()
        assert cleared == 3

    async def test_a_rescue_compiles_the_payload_afresh(self, session, catalog, provider, fake):
        """S1: a user who changed their taste since submit is asked with today's payload."""
        (user,) = await _submitted(session, provider, fake, 1)
        sent_hash = (await _request_for(session, user.id)).payload_hash
        session.add(UserShowWatch(user_id=user.id, show_id=CANDIDATE + 1))
        await session.commit()
        today = await build_payload(session, user_id=user.id, model=MODEL)

        chat = Chat(_chat_answer(("Dark", 2017)))
        assert await _collect(provider, fake, chat) == 0

        (rescued,) = await _sets(session, user.id)
        assert rescued.payload_hash == today.hash != sent_hash
        assert today.json in json.loads(chat.requests[0].content)["messages"][1]["content"]

    @pytest.mark.parametrize(
        ("retry", "replaced"),
        [
            pytest.param((("Dark", 2017), ("Shōgun", 2024)), True, id="more rows"),
            pytest.param((("Shōgun", 2024),), False, id="no more rows"),
        ],
    )
    async def test_a_stored_unbelievable_answer_earns_one_call(
        self, session, catalog, provider, fake, retry, replaced
    ):
        (user,) = await _submitted(session, provider, fake, 1)
        fake.results = {
            str((await _request_for(session, user.id)).id): _answer(("Dark", 2017), *NOWHERE)
        }
        chat = Chat(_chat_answer(*retry))

        assert await _collect(provider, fake, chat) == 0

        assert len(chat.requests) == 1
        sets = await _sets(session, user.id)
        stored = sets[0]
        request = await _request_for(session, user.id)
        assert request.state == batches.RESCUED
        assert request.compiled_payload is None
        if replaced:
            assert len(sets) == 2
            assert request.set_id == sets[1].id
            assert await _set_rows(session, sets[1].id) == [CANDIDATE, CANDIDATE + 1]
        else:
            assert sets == [stored]
            assert request.set_id == stored.id

    async def test_nothing_stored_and_a_second_bad_answer_is_failed(
        self, session, catalog, provider, fake
    ):
        (user,) = await _submitted(session, provider, fake, 1)
        fake.results = {
            str((await _request_for(session, user.id)).id): LLMResponseInvalid("did not decode")
        }
        chat = Chat(_chat_invalid())

        # Settled, and next week's submit sends them. 1 all the same: one of one is
        # more than a fifth of the cohort (NEU-2565).
        assert await _collect(provider, fake, chat) == 1

        assert len(chat.requests) == 1
        (failed,) = await _sets(session, user.id)
        assert failed.status == SET_STATUS_FAILED
        request = await _request_for(session, user.id)
        assert (request.state, request.set_id, request.compiled_payload) == (
            batches.REQUEST_FAILED,
            failed.id,
            None,
        )

    async def test_a_retry_that_fails_keeps_the_stored_answer_and_is_not_counted(
        self, session, catalog, provider, fake, monkeypatch
    ):
        """S9. Failed, kept, failed, failed is three in a row: the kept one neither
        counts toward the run nor breaks it, so the fourth is called and the fifth
        is not."""
        settings = _with_concurrency(monkeypatch, 1)
        users = await _submitted(session, settings, fake, 5)
        kept = users[1]
        fake.results = {
            str((await _request_for(session, kept.id)).id): _answer(("Dark", 2017), *NOWHERE)
        }
        chat = Chat(_chat_failed())

        assert await _collect(settings, fake, chat) == 1

        assert len(chat.requests) == 4
        (stored,) = await _sets(session, kept.id)
        assert stored.status == SET_STATUS_SUCCEEDED
        after = await _requests(session)
        assert (after[kept.id].state, after[kept.id].set_id) == (batches.RESCUED, stored.id)
        for user in (users[0], users[2], users[3]):
            assert after[user.id].state == batches.REQUEST_FAILED
        assert after[users[4].id].state == batches.UNANSWERED
        assert after[users[4].id].compiled_payload is not None

    async def test_the_rescue_never_exceeds_the_bound(
        self, session, catalog, provider, fake, monkeypatch
    ):
        """A provider that holds every answer until released, as the pass's test does."""
        settings = _with_concurrency(monkeypatch, 3)
        await _submitted(session, settings, fake, 6)
        fake.status = BatchStatus.FAILED  # all six left unanswered
        in_flight = 0
        peak = 0
        reached = asyncio.Event()
        release = asyncio.Event()

        async def held(request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            if in_flight == 3:
                reached.set()
            await release.wait()
            in_flight -= 1
            return _chat_answer(("Dark", 2017))

        running = asyncio.create_task(_collect(settings, fake, held))
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            # Time for a fourth request to arrive, if anything would send one.
            await asyncio.sleep(0.2)
            assert in_flight == 3
        finally:
            release.set()
            code = await running

        assert code == 0
        assert peak == 3
        assert {r.state for r in (await _requests(session)).values()} == {batches.RESCUED}

    async def test_a_withdrawn_model_ends_the_rescue_and_blames_nobody(
        self, session, catalog, provider, fake, monkeypatch
    ):
        settings = _with_concurrency(monkeypatch, 1)
        await _submitted(session, settings, fake, 2)
        fake.status = BatchStatus.FAILED
        recorded: list[BaseException] = []
        monkeypatch.setattr(cohort, "record_handled_exception", recorded.append)
        monkeypatch.setattr(synchronous, "record_handled_exception", recorded.append)
        chat = Chat(_chat_withdrawn())

        assert await _collect(settings, fake, chat) == 1

        assert len(chat.requests) == 1
        assert await _count(session, UserRecommendationSet) == 0
        rows = (await _requests(session)).values()
        assert {(r.state, r.compiled_payload is not None) for r in rows} == {
            (batches.UNANSWERED, True)
        }
        assert [type(exc) for exc in recorded] == [LLMModelNotFound]

    async def test_the_counts_survive_a_withdrawn_model(
        self, session, catalog, provider, fake, monkeypatch
    ):
        """NEU-2565 reads them: a failure before the 404 is still counted."""
        settings = _with_concurrency(monkeypatch, 1)
        await _submitted(session, settings, fake, 3)
        fake.status = BatchStatus.FAILED

        with respx.mock:
            respx.post(COMPLETIONS).mock(side_effect=Chat(_chat_failed(), _chat_withdrawn()))
            result = await cohort.collect(make_client=fake.factory, settings=settings)

        assert (result.rescue_called, result.rescue_failed) == (2, 1)
        assert result.model_not_found and result.left_rescuable == 2
        assert not result.ok

    async def test_a_user_with_a_set_for_these_bytes_since_is_superseded(
        self, session, catalog, provider, fake
    ):
        (user,) = await _submitted(session, provider, fake, 1)
        fake.status = BatchStatus.FAILED
        assert await _collect(provider, fake, Chat(_chat_withdrawn())) == 1
        await _mark_unchanged(session, user.id)  # a synchronous run, between collects
        chat = Chat(_chat_answer(("Dark", 2017)))

        assert await _collect(provider, fake, chat) == 0

        assert chat.requests == []
        request = await _request_for(session, user.id)
        assert (request.state, request.compiled_payload) == (batches.SUPERSEDED, None)

    async def test_a_user_now_below_the_floor_is_rescued_without_a_call(
        self, session, catalog, provider, fake
    ):
        (user,) = await _submitted(session, provider, fake, 1)
        fake.status = BatchStatus.FAILED
        await session.execute(delete(UserShowWatch).where(UserShowWatch.show_id > TRACKED))
        await session.commit()
        chat = Chat(_chat_answer(("Dark", 2017)))

        assert await _collect(provider, fake, chat) == 0

        assert chat.requests == []
        (floor,) = await _sets(session, user.id)
        assert floor.status == SET_STATUS_INSUFFICIENT_HISTORY
        request = await _request_for(session, user.id)
        assert (request.state, request.set_id) == (batches.RESCUED, None)

    async def test_an_abandoned_rescue_is_finished_by_the_next_collect(
        self, session, catalog, provider, fake, monkeypatch
    ):
        settings = _with_concurrency(monkeypatch, 1)
        users = await _submitted(session, settings, fake, 4)
        fake.status = BatchStatus.FAILED

        assert await _collect(settings, fake, Chat(_chat_failed())) == 1

        assert await _count(session, UserRecommendationSet) == 3
        assert (await _request_for(session, users[3].id)).state == batches.UNANSWERED
        assert (await cohort.read_outstanding()).outstanding is False

        fake.calls.clear()
        chat = Chat(_chat_answer(("Dark", 2017)))
        # 1: the cohort is finished, with three of four `failed` (NEU-2565).
        assert await _collect(settings, fake, chat) == 1

        assert fake.calls == []
        assert len(chat.requests) == 1
        assert (await _request_for(session, users[3].id)).state == batches.RESCUED

    async def test_after_a_submit_clears_them_nothing_is_rescued(
        self, session, catalog, provider, fake
    ):
        (user,) = await _submitted(session, provider, fake, 1)
        fake.status = BatchStatus.FAILED
        assert await _collect(provider, fake, Chat(_chat_withdrawn())) == 1
        fake.status = BatchStatus.COMPLETED
        assert await _submit(provider, fake) == 0
        fake.status = BatchStatus.IN_PROGRESS  # the new batch is not read yet
        chat = Chat(_chat_answer(("Dark", 2017)))

        assert await _collect(provider, fake, chat) == 0

        assert chat.requests == []

    async def test_the_files_are_deleted_before_the_first_call(
        self, session, catalog, provider, fake
    ):
        await _submitted(session, provider, fake, 1)
        fake.status = BatchStatus.FAILED
        seen: list[list[str]] = []
        chat = Chat(_chat_answer(("Dark", 2017)))

        def first_call(request: httpx.Request) -> httpx.Response:
            seen.append(list(fake.calls))
            return chat(request)

        assert await _collect(provider, fake, first_call) == 0

        assert seen and seen[0][-1] == "delete"

    async def test_a_failure_that_cannot_be_recorded_stays_rescuable(
        self, session, catalog, provider, fake, monkeypatch
    ):
        (user,) = await _submitted(session, provider, fake, 1)
        fake.status = BatchStatus.FAILED
        original = recommendation_repo.write_set

        async def no_failed_set(db, **kwargs):
            if kwargs["status"] == SET_STATUS_FAILED:
                raise RuntimeError("the database fell over")
            return await original(db, **kwargs)

        monkeypatch.setattr(recommendation_repo, "write_set", no_failed_set)

        assert await _collect(provider, fake, Chat(_chat_failed())) == 1

        request = await _request_for(session, user.id)
        assert (request.state, request.compiled_payload is not None) == (
            batches.UNANSWERED,
            True,
        )

    async def test_a_bound_over_the_cap_refuses_before_the_lock(
        self, session, catalog, provider, fake, monkeypatch
    ):
        await _submitted(session, provider, fake, 1)
        fake.calls.clear()
        settings = _with_concurrency(monkeypatch, synchronous.MAX_CONCURRENCY + 1)

        assert await _collect(settings, fake) == 1

        assert fake.calls == []
        assert (await _batches(session))[0].status == batches.OPEN

    async def test_with_nothing_rescuable_no_chat_client_is_built(
        self, session, catalog, provider, fake, monkeypatch
    ):
        (user,) = await _submitted(session, provider, fake, 1)
        fake.results = {str((await _request_for(session, user.id)).id): _answer(("Dark", 2017))}

        def refused(settings, model):
            raise AssertionError("no chat client should be built")

        monkeypatch.setattr(synchronous, "client", refused)

        assert await _collect(provider, fake) == 0


class TestOutstanding:
    async def _line(self, capsys) -> dict:
        assert await recommendations_outstanding.run() == 0
        out = capsys.readouterr().out
        assert out.count("\n") == 1
        return json.loads(out)

    async def test_reports_a_batch_after_submit_and_none_after_collect(
        self, session, catalog, provider, fake, capsys
    ):
        assert await self._line(capsys) == {
            "outstanding": False,
            "open_batches": 0,
            "undeleted_batches": 0,
            "next_poll_at": None,
        }
        await _submitted(session, provider, fake, 1)
        capsys.readouterr()

        line = await self._line(capsys)
        assert (line["outstanding"], line["open_batches"], line["undeleted_batches"]) == (
            True,
            1,
            0,
        )
        assert datetime.fromisoformat(line["next_poll_at"]) > datetime.now(UTC)
        assert set(line) == {"outstanding", "open_batches", "undeleted_batches", "next_poll_at"}

        (request,) = (await _requests(session)).values()
        fake.results = {str(request.id): _answer(("Dark", 2017))}
        assert await _collect(provider, fake) == 0
        capsys.readouterr()
        assert (await self._line(capsys))["outstanding"] is False

    async def test_takes_no_lock_and_writes_nothing(self, session, catalog, provider, fake, capsys):
        await _submitted(session, provider, fake, 1)
        before = await _snapshot(session)
        capsys.readouterr()

        async with engine.connect() as holder:
            await holder.execute(select(func.pg_try_advisory_lock(ADVISORY_LOCK_KEY)))
            try:
                assert (await self._line(capsys))["open_batches"] == 1
            finally:
                await holder.execute(select(func.pg_advisory_unlock(ADVISORY_LOCK_KEY)))

        assert await _snapshot(session) == before


class TestTheLock:
    async def test_is_free_while_a_batch_is_out(self, session, catalog, provider, fake):
        await _submitted(session, provider, fake, 1)

        assert await _advisory_locks() == 0
        assert await deploy_gate.obstacles(provider) == []
        assert (await cohort.read_outstanding()).open_batches == 1

    async def test_a_held_lock_makes_submit_and_collect_do_nothing(
        self, session, catalog, provider, fake
    ):
        await _users(session, 1)
        async with engine.connect() as holder:
            await holder.execute(select(func.pg_try_advisory_lock(ADVISORY_LOCK_KEY)))
            try:
                assert await _submit(provider, fake) == 0
                assert await _collect(provider, fake) == 0
            finally:
                await holder.execute(select(func.pg_advisory_unlock(ADVISORY_LOCK_KEY)))

        assert fake.calls == []
        assert await _count(session, RecommendationBatch) == 0


class TestTheSynchronousPass:
    @respx.mock
    async def test_never_submits(self, session, catalog, provider):
        """`--user` and the admin trigger, which runs `run_pass_if_free`, stay synchronous."""
        (user,) = await _users(session, 1)
        envelope = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": json.dumps(_answer().parsed)},
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        respx.post("https://api.deepinfra.com/v1/openai/chat/completions").mock(
            return_value=httpx.Response(200, json=envelope)
        )

        assert await weekly_recommendations.run(weekly_recommendations._parse_args([])) == 0
        assert await weekly_recommendations.run_pass_if_free(provider, user_id=user.id)
        args = weekly_recommendations._parse_args(["--user", str(user.id)])
        assert await weekly_recommendations.run(args) == 0

        assert await _count(session, RecommendationBatch) == 0
        assert await _count(session, UserRecommendationSet) == 3


HEALTHCHECK = "https://hc.example.com/recommendations"


@pytest.fixture
def deadman(monkeypatch, provider):
    """`provider`'s settings with `HEALTHCHECK_RECOMMENDATIONS_URL` set; `provider` clears them."""
    monkeypatch.setenv("HEALTHCHECK_RECOMMENDATIONS_URL", HEALTHCHECK)
    get_settings.cache_clear()
    return get_settings()


async def _pinged(job, settings, fake, chat: Callable[..., Any] | None = None):
    """Run `job` and return its exit code and the statuses it pinged, in order."""
    with respx.mock:
        ping = respx.get(HEALTHCHECK).mock(return_value=httpx.Response(200))
        if chat is not None:
            respx.post(COMPLETIONS).mock(side_effect=chat)
        code = await job.run(settings, make_client=fake.factory)
    return code, [call.request.url.params["status"] for call in ping.calls]


class TestTheDeadman:
    """NEU-2565: the monitor goes up when collect finishes the cohort, not at submit."""

    async def test_a_submit_that_creates_a_batch_pings_nothing(
        self, session, catalog, deadman, fake
    ):
        await _users(session, 2)

        assert await _pinged(recommendations_submit, deadman, fake) == (0, [])
        assert "create" in fake.calls

    async def test_a_submit_that_cannot_create_one_pings_down_once(
        self, session, catalog, deadman, fake
    ):
        await _users(session, 2)
        fake.create_raises = RuntimeError("the provider said no")

        assert await _pinged(recommendations_submit, deadman, fake) == (1, ["down"])

    async def test_a_submit_with_nobody_to_send_pings_up(self, session, catalog, deadman, fake):
        """An empty cohort is finished at submit: no collect will ever finish it."""
        (user,) = await _users(session, 1)
        await _mark_unchanged(session, user.id)

        assert await _pinged(recommendations_submit, deadman, fake) == (0, ["up"])
        assert fake.calls == []

    async def test_a_submit_with_a_batch_open_pings_nothing(
        self, session, catalog, provider, deadman, fake
    ):
        await _submitted(session, provider, fake, 1)

        assert await _pinged(recommendations_submit, deadman, fake) == (0, [])

    async def test_a_collect_that_finishes_the_cohort_pings_up_once(
        self, session, catalog, provider, deadman, fake
    ):
        users = await _submitted(session, provider, fake, 2)
        requests = await _requests(session)
        fake.results = {str(requests[u.id].id): _answer(("Dark", 2017)) for u in users}

        assert await _pinged(recommendations_collect, deadman, fake) == (0, ["up"])
        # Run again on the finished cohort, as a hand-run or a late chain would.
        assert await _pinged(recommendations_collect, deadman, fake) == (0, [])

    async def test_a_collect_that_leaves_the_batch_running_pings_nothing(
        self, session, catalog, provider, deadman, fake
    ):
        await _submitted(session, provider, fake, 1)
        fake.status = BatchStatus.IN_PROGRESS

        assert await _pinged(recommendations_collect, deadman, fake) == (0, [])

    async def test_the_rescue_that_finishes_the_cohort_is_what_pings_up(
        self, session, catalog, provider, deadman, fake
    ):
        """A rescue left unfinished pings for its cause; the collect that finishes it, up."""
        answered, missing = await _submitted(session, provider, fake, 2)
        requests = await _requests(session)
        fake.results = {str(requests[answered.id].id): _answer(("Dark", 2017))}

        withdrawn = Chat(_chat_withdrawn())
        assert await _pinged(recommendations_collect, deadman, fake, withdrawn) == (1, ["down"])
        assert batches.is_rescuable(await _request_for(session, missing.id))

        rescued = Chat(_chat_answer(("Dark", 2017)))
        assert await _pinged(recommendations_collect, deadman, fake, rescued) == (0, ["up"])

    async def test_an_abandoned_rescue_pings_down(
        self, session, catalog, provider, deadman, fake, monkeypatch
    ):
        settings = _with_concurrency(monkeypatch, 1)  # keeps `deadman`'s URL
        await _submitted(session, settings, fake, 4)
        fake.status = BatchStatus.FAILED

        assert await _pinged(recommendations_collect, settings, fake, Chat(_chat_failed())) == (
            1,
            ["down"],
        )

    async def test_a_cohort_with_more_than_a_fifth_failed_pings_down_and_exits_1(
        self, session, catalog, provider, deadman, fake
    ):
        answered, missing = await _submitted(session, provider, fake, 2)
        requests = await _requests(session)
        fake.results = {str(requests[answered.id].id): _answer(("Dark", 2017))}

        assert await _pinged(recommendations_collect, deadman, fake, Chat(_chat_invalid())) == (
            1,
            ["down"],
        )
        assert (await _request_for(session, missing.id)).state == batches.REQUEST_FAILED

    async def test_a_fifth_failed_is_tolerated(self, session, catalog, provider, deadman, fake):
        users = await _submitted(session, provider, fake, 5)
        requests = await _requests(session)
        fake.results = {str(requests[u.id].id): _answer(("Dark", 2017)) for u in users[1:]}

        assert await _pinged(recommendations_collect, deadman, fake, Chat(_chat_invalid())) == (
            0,
            ["up"],
        )

    async def test_a_withdrawn_model_pings_down_once(
        self, session, catalog, provider, deadman, fake
    ):
        await _submitted(session, provider, fake, 1)
        fake.status = BatchStatus.FAILED

        assert await _pinged(recommendations_collect, deadman, fake, Chat(_chat_withdrawn())) == (
            1,
            ["down"],
        )

    async def test_an_unreadable_state_before_48_hours_pings_nothing(
        self, session, catalog, provider, deadman, fake
    ):
        """The batch wait asks again in minutes: a down ping would outlast the cause."""
        await _submitted(session, provider, fake, 1)
        fake.state_raises = RuntimeError("502")

        assert await _pinged(recommendations_collect, deadman, fake) == (1, [])


# --- Two providers and the sweep (NEU-3017) ----------------------------------


@pytest.fixture
def claude(monkeypatch, provider):
    """`provider`'s settings switched to Anthropic; `provider` clears them."""
    monkeypatch.setenv("RECOMMENDATION_PROVIDER", ANTHROPIC)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    get_settings.cache_clear()
    return get_settings()


@pytest.fixture
def claude_fake() -> FakeBatchClient:
    return FakeBatchClient(provider=ANTHROPIC)


def _listed(batch_id: str, status: BatchStatus, raw: str, total: int = 2) -> BatchState:
    return BatchState(
        id=batch_id,
        status=status,
        raw_status=raw,
        input_file_id=None,
        output_file_id=None,
        error_file_id=None,
        total=total,
    )


class TestTwoProviders:
    async def test_the_row_records_the_provider_the_setting_names(
        self, session, catalog, claude, claude_fake
    ):
        await _submitted(session, claude, claude_fake, 2)

        (batch,) = await _batches(session)
        assert (batch.provider, batch.status) == (ANTHROPIC, batches.OPEN)
        assert (batch.input_file_id, batch.provider_batch_id) == (None, "batch-provider")

    async def test_an_anthropic_batch_is_collected_and_then_deleted(
        self, session, catalog, claude, claude_fake
    ):
        users = await _submitted(session, claude, claude_fake, 2)
        requests = await _requests(session)
        claude_fake.results = {str(requests[u.id].id): _answer(("Dark", 2017)) for u in users}

        assert await _collect(claude, claude_fake) == 0

        (batch,) = await _batches(session)
        assert batch.status == batches.COLLECTED and batch.files_deleted_at is not None
        assert (claude_fake.deleted_batches, claude_fake.deleted) == (["batch-provider"], [[]])
        assert {s.status for u in users for s in await _sets(session, u.id)} == {
            SET_STATUS_SUCCEEDED
        }

    async def test_collect_asks_the_rows_provider_not_the_settings(
        self, session, catalog, provider, fake, monkeypatch
    ):
        users = await _submitted(session, provider, fake, 1)
        requests = await _requests(session)
        fake.results = {str(requests[users[0].id].id): _answer(("Dark", 2017))}
        monkeypatch.setenv("RECOMMENDATION_PROVIDER", ANTHROPIC)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
        get_settings.cache_clear()

        # `fake.factory` refuses any provider but DeepInfra, the row's.
        assert await _collect(get_settings(), fake) == 0
        (batch,) = await _batches(session)
        assert batch.files_deleted_at is not None

    async def test_a_batch_created_whose_commit_fails_is_deleted_later(
        self, session, catalog, claude, claude_fake, monkeypatch
    ):
        await _users(session, 1)
        original = cohort._now
        failed = []

        def now_once_broken():
            if "create" in claude_fake.calls and not failed:
                failed.append(True)
                raise RuntimeError("the commit's connection dropped")
            return original()

        monkeypatch.setattr(cohort, "_now", now_once_broken)
        claude_fake.delete_raises = LLMRequestFailed("the delete answered 500")

        assert await _submit(claude, claude_fake) == 1
        (batch,) = await _batches(session)
        assert (batch.status, batch.provider_batch_id) == (batches.FAILED, "batch-provider")
        assert batch.files_deleted_at is None

        claude_fake.delete_raises = None
        assert await _collect(claude, claude_fake) == 0
        (batch,) = await _batches(session)
        assert batch.files_deleted_at is not None
        assert claude_fake.deleted_batches == ["batch-provider", "batch-provider"]

    async def test_an_abandoned_batch_still_ending_is_no_failed_delete(
        self, session, catalog, claude, claude_fake, monkeypatch
    ):
        """NEU-3032 at `_abandon`: the row keeps the delete for collect, which exits 0."""
        await _users(session, 1)
        original = cohort._now
        failed = []

        def now_once_broken():
            if "create" in claude_fake.calls and not failed:
                failed.append(True)
                raise RuntimeError("the commit's connection dropped")
            return original()

        monkeypatch.setattr(cohort, "_now", now_once_broken)
        claude_fake.delete_raises = BatchStillEnding("batch batch-provider is canceling")

        assert await _submit(claude, claude_fake) == 1
        (batch,) = await _batches(session)
        assert batch.files_deleted_at is None
        assert await cohort._abandon(claude_fake.factory, batch) is False

        assert await _collect(claude, claude_fake) == 0
        (batch,) = await _batches(session)
        assert batch.files_deleted_at is None

    async def test_a_batch_still_ending_is_no_failed_delete(
        self, session, catalog, claude, claude_fake
    ):
        """NEU-3032: a cancel that has not finished is left for the next collect."""
        (user,) = await _submitted(session, claude, claude_fake, 1)
        requests = await _requests(session)
        claude_fake.results = {str(requests[user.id].id): _answer(("Dark", 2017))}
        claude_fake.delete_raises = BatchStillEnding("batch batch-provider is canceling")

        assert await _collect(claude, claude_fake) == 0
        (batch,) = await _batches(session)
        assert batch.status == batches.COLLECTED and batch.files_deleted_at is None
        assert (await cohort.read_outstanding()).outstanding is True

        result = await cohort.collect(make_client=claude_fake.factory, settings=claude)
        assert result.delete_failed is False and result.ok
        (batch,) = await _batches(session)
        assert batch.files_deleted_at is None

        claude_fake.delete_raises = None
        assert await _collect(claude, claude_fake) == 0
        (batch,) = await _batches(session)
        assert batch.files_deleted_at is not None

    async def test_any_other_delete_failure_still_fails_collect(
        self, session, catalog, claude, claude_fake
    ):
        (user,) = await _submitted(session, claude, claude_fake, 1)
        requests = await _requests(session)
        claude_fake.results = {str(requests[user.id].id): _answer(("Dark", 2017))}
        claude_fake.delete_raises = LLMRequestFailed("the delete answered 500")

        assert await _collect(claude, claude_fake) == 1
        (batch,) = await _batches(session)
        assert batch.files_deleted_at is None


class TestTheSweep:
    async def test_nothing_unrecorded_touches_nothing(self, session, claude_fake):
        assert await cohort.sweep(claude_fake.sweeper) is False
        assert claude_fake.calls == ["list"]
        assert await _count(session, RecommendationBatch) == 0

    async def test_an_ended_batch_is_deleted_and_adopted(self, session, claude_fake):
        claude_fake.listed = [_listed("lost-1", BatchStatus.COMPLETED, "ended")]

        assert await cohort.sweep(claude_fake.sweeper) is False

        (row,) = await _batches(session)
        assert (row.provider, row.provider_batch_id, row.status) == (
            ANTHROPIC,
            "lost-1",
            batches.FAILED,
        )
        assert (row.request_count, row.provider_status) == (2, "ended")
        assert row.files_deleted_at is not None and row.closed_at is not None
        assert (await cohort.read_outstanding()).outstanding is False

    async def test_one_in_progress_is_adopted_with_its_delete_left_for_collect(
        self, session, claude_fake
    ):
        claude_fake.listed = [_listed("lost-1", BatchStatus.IN_PROGRESS, "in_progress")]
        claude_fake.delete_raises = BatchStillEnding("cancelled, and still ending")

        assert await cohort.sweep(claude_fake.sweeper) is False

        (row,) = await _batches(session)
        assert row.files_deleted_at is None
        assert (await cohort.read_outstanding()).outstanding is True

    async def test_a_recorded_batch_is_not_swept(self, session, catalog, claude, claude_fake):
        await _submitted(session, claude, claude_fake, 1)
        claude_fake.calls.clear()
        claude_fake.listed = [_listed("batch-provider", BatchStatus.IN_PROGRESS, "in_progress")]

        assert await cohort.sweep(claude_fake.sweeper) is False
        assert claude_fake.calls == ["list"]

    async def test_more_than_the_limit_touches_none_and_fails(self, session, claude_fake):
        claude_fake.listed = [
            _listed(f"lost-{n}", BatchStatus.COMPLETED, "ended")
            for n in range(cohort.SWEEP_LIMIT + 1)
        ]

        assert await cohort.sweep(claude_fake.sweeper) is True
        assert claude_fake.calls == ["list"]
        assert await _count(session, RecommendationBatch) == 0

    async def test_a_failed_sweep_fails_the_run_and_stops_nothing(
        self, session, catalog, claude, claude_fake
    ):
        await _users(session, 1)
        claude_fake.listed = [
            _listed(f"lost-{n}", BatchStatus.COMPLETED, "ended")
            for n in range(cohort.SWEEP_LIMIT + 1)
        ]

        assert await _submit(claude, claude_fake, claude_fake.sweeper) == 1
        assert "create" in claude_fake.calls

    def test_the_setting_off_builds_no_sweeper(self, claude, monkeypatch):
        assert cohort.sweeper_factory(claude) is None
        monkeypatch.setenv("ANTHROPIC_BATCH_SWEEP", "true")
        get_settings.cache_clear()
        assert cohort.sweeper_factory(get_settings()) is not None
