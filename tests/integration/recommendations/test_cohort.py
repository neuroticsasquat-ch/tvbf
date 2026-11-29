"""The weekly cohort as a batch: submit, collect, outstanding (NEU-2562).

The seam is the batch client (spec §9): every test passes `FakeBatchClient`,
which records its calls and returns scripted states and results, through the
job modules' `make_client` argument. No test reaches DeepInfra, and `respx`
wraps every submit and collect with no routes, so any HTTP request at all —
a chat call included — fails the test.

The job modules' `run()` is what the tests drive, so the lock, the revision
check and the exit codes are exercised as the process runs them. `main()` is
not, for `test_reconcile_cli.py`'s reason: its `asyncio.run` would rebuild the
loop under the shared engine's pooled connections.
"""

import json
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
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
    UserRecommendationSet,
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
from tvbf.llm.types import (
    BatchRequest,
    BatchState,
    BatchStatus,
    LLMError,
    LLMModelNotFound,
    LLMRequestFailed,
    LLMResponse,
    LLMResponseInvalid,
)
from tvbf.recommendations import answer, cohort
from tvbf.recommendations.payload import PROMPT_VERSION, build_payload

MODEL = "deepseek-ai/DeepSeek-V4-Pro-0813"

TRACKED = 982_000
"""The first of the ten shows every seeded user tracks: enough to clear the floor."""

CANDIDATE = 983_000
"""The first of the shows nothing tracks: what an answer may resolve to."""

PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHQ$not-a-real-hash"


class FakeBatchClient:
    """The five batch operations, scripted, recording what was asked of them."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.uploaded: list[BatchRequest] = []
        self.deleted: list[list[str]] = []
        self.create_raises: Exception | None = None
        self.delete_raises: Exception | None = None
        self.state_raises: Exception | None = None
        self.status = BatchStatus.COMPLETED
        self.results: dict[str, LLMResponse | LLMError] = {}

    async def __aenter__(self) -> "FakeBatchClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def upload(self, requests: Sequence[BatchRequest]) -> str:
        self.calls.append("upload")
        self.uploaded = list(requests)
        return "file-input"

    async def create(self, input_file_id: str) -> BatchState:
        self.calls.append("create")
        if self.create_raises is not None:
            raise self.create_raises
        return self._state(BatchStatus.VALIDATING)

    async def state(self, batch_id: str) -> BatchState:
        self.calls.append("state")
        if self.state_raises is not None:
            raise self.state_raises
        return self._state(self.status)

    async def download(self, state: BatchState) -> dict[str, LLMResponse | LLMError]:
        self.calls.append("download")
        return dict(self.results)

    async def delete_files(self, file_ids: Iterable[str]) -> None:
        self.calls.append("delete_files")
        self.deleted.append(list(file_ids))
        if self.delete_raises is not None:
            raise self.delete_raises

    def _state(self, status: BatchStatus) -> BatchState:
        finished = status == BatchStatus.COMPLETED
        return BatchState(
            id="batch-provider",
            status=status,
            raw_status=status.value,
            input_file_id="file-input",
            output_file_id="file-output" if finished else None,
            error_file_id="file-error" if finished else None,
        )

    def factory(self, model: str) -> "FakeBatchClient":
        assert model == MODEL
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


async def _submit(settings, fake: FakeBatchClient) -> int:
    with respx.mock:
        return await recommendations_submit.run(settings, make_client=fake.factory)


async def _collect(settings, fake: FakeBatchClient) -> int:
    with respx.mock:
        return await recommendations_collect.run(settings, make_client=fake.factory)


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

        assert fake.calls == ["upload", "create"]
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
                    status=status, model=MODEL, prompt_version=PROMPT_VERSION, request_count=1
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
        assert fake.calls == ["delete_files"]
        (batch,) = await _batches(session)
        assert batch.files_deleted_at is not None

    @pytest.mark.parametrize("cleaner", ["submit", "collect"])
    async def test_a_dead_submit_is_cleaned(self, session, catalog, provider, fake, cleaner):
        (user,) = await _users(session, 1)
        dead = RecommendationBatch(
            status=batches.SUBMITTING,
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

        async def spy(db, response, *, excluded_show_ids):
            read.append(response)
            return await original(db, response, excluded_show_ids=excluded_show_ids)

        monkeypatch.setattr(answer, "read_response", spy)

        assert await _collect(provider, fake) == 0

        assert len(read) == 1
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
            assert after[user.id].state == batches.UNANSWERED
            assert after[user.id].compiled_payload is not None
            assert await _sets(session, user.id) == []
        (batch,) = await _batches(session)
        assert batch.status == batches.COLLECTED and batch.closed_at is not None

    async def test_answers_that_cannot_be_believed_are_marked(
        self, session, catalog, provider, fake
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

        assert await _collect(provider, fake) == 0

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

        async def flaky(db, response, *, excluded_show_ids):
            if response.parsed["recommendations"][0]["title"] == "Shōgun":
                raise RuntimeError("resolution fell over")
            return await original(db, response, excluded_show_ids=excluded_show_ids)

        monkeypatch.setattr(answer, "read_response", flaky)

        assert await _collect(provider, fake) == 0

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

        assert fake.calls == ["delete_files"]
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
        assert await _collect(provider, fake) == 0

        (batch,) = await _batches(session)
        assert batch.status == batches.COLLECTED
        assert {r.state for r in (await _requests(session)).values()} == {batches.UNANSWERED}
        assert fake.deleted == [["file-input"]]

    async def test_an_unreadable_state_before_48_hours_exits_1(
        self, session, catalog, provider, fake
    ):
        await _submitted(session, provider, fake, 1)
        fake.state_raises = LLMRequestFailed("503 from the model provider (no error code)")

        assert await _collect(provider, fake) == 1

        assert (await _batches(session))[0].status == batches.OPEN

    async def test_a_withdrawn_model_leaves_requests_unanswered_and_exits_1(
        self, session, catalog, provider, fake
    ):
        (user,) = await _submitted(session, provider, fake, 1)
        requests = await _requests(session)
        fake.results = {str(requests[user.id].id): LLMModelNotFound("not served")}

        assert await _collect(provider, fake) == 1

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
        assert await _collect(provider, fake) == 0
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

        assert await _collect(provider, fake) == 0

        assert {r.state for r in (await _requests(session)).values()} == {batches.UNANSWERED}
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

        assert await _collect(provider, fake) == (0 if old else 1)

        (batch,) = await _batches(session)
        assert batch.status == (batches.COLLECTED if old else batches.OPEN)
        (request,) = (await _requests(session)).values()
        assert request.state == (batches.UNANSWERED if old else batches.PENDING)

    async def test_an_unreadable_state_at_48_hours_is_given_up(
        self, session, catalog, provider, fake
    ):
        await _submitted(session, provider, fake, 1)
        await _age_past_the_give_up(session)
        fake.state_raises = LLMRequestFailed("503 from the model provider (no error code)")

        assert await _collect(provider, fake) == 0

        assert (await _batches(session))[0].status == batches.COLLECTED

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
