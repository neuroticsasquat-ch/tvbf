"""The batch wait (NEU-2564), with `outstanding` and collect faked.

The successor a run schedules is real: it is created through `run_deployment` on the
test server, against a `tvbf-batch-wait/scheduled` deployment made here, so the slot's
idempotency is the server's own and not a fake's. Ported from ss.fm's
`orchestration/tests/test_batch_wait.py` (NEU-2520).
"""

import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from prefect import get_client
from prefect.client.schemas.filters import DeploymentFilter, DeploymentFilterId
from prefect.client.schemas.objects import FlowRun, State, StateType
from prefect.states import Completed, Failed

from flows import batch_wait, command, jobs
from flows.batch_wait import AnswerError, parse_answer
from flows.command import state_for_exit
from flows.deployments import BY_FLOW, OUTSTANDING_MODULE
from flows.late import missed_run_state

ROW = BY_FLOW["tvbf-batch-wait"]
URL = "https://kuma.example/api/push/recommendations"
NOW = datetime(2026, 12, 7, 12, 20, tzinfo=UTC)
NEXT_POLL = datetime(2026, 12, 7, 12, 25, tzinfo=UTC)
LATER_POLL = datetime(2026, 12, 7, 12, 30, tzinfo=UTC)


def _answer(outstanding: bool, *, next_poll_at: datetime | None = None) -> str:
    """`outstanding`'s stdout: a log line, then the answer on the last line."""
    answer = {
        "outstanding": outstanding,
        "open_batches": int(outstanding),
        "undeleted_batches": 0,
        "next_poll_at": next_poll_at.isoformat() if next_poll_at else None,
    }
    return f"INFO tvbf.jobs: reading outstanding work\n{json.dumps(answer)}\n"


class FakeOutstanding:
    """Answers each call with the next of `answers`: a stdout, or a state and one."""

    def __init__(self, *answers: str | tuple[State, str]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> tuple[State, str]:
        self.calls.append((argv, kwargs))
        answer = self.answers.pop(0)
        return answer if isinstance(answer, tuple) else (Completed(), answer)


class FakeCollect:
    def __init__(self, state: State | None = None) -> None:
        self.state = state or Completed()
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> State:
        self.calls.append((argv, kwargs))
        return self.state


def _runs(deployment_id: UUID) -> list[FlowRun]:
    with get_client(sync_client=True) as client:
        return client.read_flow_runs(
            deployment_filter=DeploymentFilter(id=DeploymentFilterId(any_=[deployment_id]))
        )


def _delete_runs(deployment_id: UUID) -> None:
    with get_client(sync_client=True) as client:
        for run in _runs(deployment_id):
            client.delete_flow_run(run.id)


def _delete_deployment(name: str) -> None:
    with get_client(sync_client=True) as client:
        try:
            existing = client.read_deployment_by_name(name)
        except Exception:
            return
        for run in _runs(existing.id):
            client.delete_flow_run(run.id)
        client.delete_deployment(existing.id)


async def _apply() -> UUID:
    deployment = await batch_wait.tvbf_batch_wait.ato_deployment(name=ROW.deployment)
    return await deployment.aapply()


@pytest.fixture(scope="module")
def deployment() -> Iterator[UUID]:
    """`tvbf-batch-wait/scheduled` on the test server, as `run_deployment` names it."""
    _delete_deployment(ROW.name)
    deployment_id = asyncio.run(_apply())
    yield deployment_id
    # Registering's tests refuse a name held off their pool, so leave none behind.
    _delete_deployment(ROW.name)


@pytest.fixture
def runs(deployment: UUID, monkeypatch: pytest.MonkeyPatch) -> Iterator[UUID]:
    """The deployment, with no flow run of it left from another test."""
    monkeypatch.setenv(ROW.deadman_env, URL)
    _delete_runs(deployment)
    yield deployment
    _delete_runs(deployment)


def _fake(
    monkeypatch: pytest.MonkeyPatch,
    outstanding: FakeOutstanding,
    collect: FakeCollect | None = None,
) -> FakeCollect:
    collect = collect or FakeCollect()
    monkeypatch.setattr(batch_wait, "run_command_capturing", outstanding)
    monkeypatch.setattr(batch_wait, "run_command", collect)
    return collect


def test_nothing_outstanding_runs_no_collect_and_schedules_nothing(
    monkeypatch: pytest.MonkeyPatch, runs: UUID
) -> None:
    outstanding = FakeOutstanding(_answer(False))
    collect = _fake(monkeypatch, outstanding)

    state = batch_wait.tvbf_batch_wait(return_state=True)

    assert (state.type, state.name) == (StateType.COMPLETED, "Nothing outstanding")
    assert collect.calls == []
    assert _runs(runs) == []
    [(argv, kwargs)] = outstanding.calls
    assert argv == [command.WRAPPER, command.PYTHON, "-m", OUTSTANDING_MODULE]
    assert kwargs["timeout_seconds"] == batch_wait.OUTSTANDING_TIMEOUT_SECONDS == 300
    assert kwargs["deadman_env"] == ROW.deadman_env


def test_an_open_batch_collects_once_then_schedules_one_successor_at_the_apps_time(
    monkeypatch: pytest.MonkeyPatch, runs: UUID
) -> None:
    outstanding = FakeOutstanding(
        _answer(True, next_poll_at=NEXT_POLL), _answer(True, next_poll_at=LATER_POLL)
    )
    collect = _fake(monkeypatch, outstanding)

    state = batch_wait.tvbf_batch_wait(return_state=True)

    assert (state.type, state.name) == (StateType.COMPLETED, "Waiting")
    [(argv, kwargs)] = collect.calls
    assert argv == [command.WRAPPER, command.PYTHON, "-m", "tvbf.jobs.recommendations_collect"]
    assert (kwargs["job"], kwargs["timeout_seconds"], kwargs["deadman_env"]) == (
        "recommendations_collect",
        ROW.timeout_seconds,
        ROW.deadman_env,
    )
    assert len(outstanding.calls) == 2
    # The second answer's time, not the first's: every successor's time is the app's.
    [successor] = _runs(runs)
    assert successor.expected_start_time == LATER_POLL
    assert successor.auto_scheduled is False


def test_nothing_left_after_collect_schedules_nothing(
    monkeypatch: pytest.MonkeyPatch, runs: UUID
) -> None:
    collect = _fake(
        monkeypatch, FakeOutstanding(_answer(True, next_poll_at=NEXT_POLL), _answer(False))
    )

    state = batch_wait.tvbf_batch_wait(return_state=True)

    assert (state.type, state.name) == (StateType.COMPLETED, "Collected")
    assert len(collect.calls) == 1
    assert _runs(runs) == []


def test_two_runs_in_one_slot_leave_one_successor(
    monkeypatch: pytest.MonkeyPatch, runs: UUID
) -> None:
    still = _answer(True, next_poll_at=NEXT_POLL)
    _fake(monkeypatch, FakeOutstanding(still, still, still, still))

    first = batch_wait.tvbf_batch_wait(return_state=True)
    second = batch_wait.tvbf_batch_wait(return_state=True)

    assert first.name == second.name == "Waiting"
    [successor] = _runs(runs)
    assert successor.expected_start_time == NEXT_POLL


def test_a_failed_collect_fails_the_run_and_still_schedules_the_successor(
    monkeypatch: pytest.MonkeyPatch, runs: UUID
) -> None:
    still = _answer(True, next_poll_at=NEXT_POLL)
    _fake(monkeypatch, FakeOutstanding(still, still), FakeCollect(state_for_exit(1)))

    state = batch_wait.tvbf_batch_wait(return_state=True)

    assert state.is_failed()
    assert len(_runs(runs)) == 1


@pytest.mark.parametrize(
    "asked",
    [
        (state_for_exit(1), ""),
        (Failed(name="Timed out", message="killed"), ""),
        (Completed(), "Traceback (most recent call last)\n"),
    ],
    ids=["exit 1", "timed out", "bad answer"],
)
def test_a_failed_ask_fails_the_run_runs_no_collect_and_schedules_nothing(
    monkeypatch: pytest.MonkeyPatch, runs: UUID, asked: tuple[State, str]
) -> None:
    sent: list[object] = []
    monkeypatch.setattr(command.httpx, "get", lambda *a, **k: sent.append(a))
    collect = _fake(monkeypatch, FakeOutstanding(asked))

    state = batch_wait.tvbf_batch_wait(return_state=True)

    assert state.is_failed()
    assert collect.calls == []
    assert _runs(runs) == []
    # The flow's own code pings nothing; the command contract's pings are the command's.
    assert sent == []


def test_an_unreadable_answer_is_named_bad_answer(
    monkeypatch: pytest.MonkeyPatch, runs: UUID
) -> None:
    _fake(monkeypatch, FakeOutstanding("not json\n"))

    state = batch_wait.tvbf_batch_wait(return_state=True)

    assert (state.type, state.name) == (StateType.FAILED, "Bad answer")
    assert "could not read outstanding's answer" in (state.message or "")


def test_a_failed_second_ask_after_a_good_collect_fails_and_schedules_nothing(
    monkeypatch: pytest.MonkeyPatch, runs: UUID
) -> None:
    _fake(
        monkeypatch,
        FakeOutstanding(_answer(True, next_poll_at=NEXT_POLL), (state_for_exit(1), "")),
    )

    state = batch_wait.tvbf_batch_wait(return_state=True)

    assert state.is_failed()
    assert _runs(runs) == []


def test_outstanding_with_no_next_poll_schedules_nothing(
    monkeypatch: pytest.MonkeyPatch, runs: UUID
) -> None:
    _fake(
        monkeypatch,
        FakeOutstanding(_answer(True, next_poll_at=NEXT_POLL), _answer(True)),
    )

    state = batch_wait.tvbf_batch_wait(return_state=True)

    assert state.is_completed()
    # No successor was scheduled, so the run does not say it is waiting on one.
    assert state.name not in {"Waiting", "Collected"}
    assert _runs(runs) == []


def test_a_successor_that_cannot_be_scheduled_leaves_the_state_alone(
    monkeypatch: pytest.MonkeyPatch, runs: UUID
) -> None:
    def refuse(*_: object, **__: object) -> FlowRun:
        raise RuntimeError("the server is away")

    still = _answer(True, next_poll_at=NEXT_POLL)
    _fake(monkeypatch, FakeOutstanding(still, still))
    monkeypatch.setattr(batch_wait, "run_deployment", refuse)

    state = batch_wait.tvbf_batch_wait(return_state=True)

    assert (state.type, state.name) == (StateType.COMPLETED, "Waiting")
    assert _runs(runs) == []


def test_a_run_two_hours_late_still_asks(monkeypatch: pytest.MonkeyPatch, runs: UUID) -> None:
    late = FlowRun.model_validate(
        {
            "flow_id": uuid.uuid4(),
            "auto_scheduled": True,
            "expected_start_time": NOW - timedelta(hours=2),
        }
    )
    outstanding = FakeOutstanding(_answer(False))
    _fake(monkeypatch, outstanding)

    # The row is exempt from the rule the jobs' flows apply, so a late look is no
    # missed run, and the flow asks as it would on time.
    assert ROW.tolerance_minutes is None
    assert missed_run_state(late, tolerance_minutes=ROW.tolerance_minutes, now=NOW) is None
    assert missed_run_state(late, tolerance_minutes=30, now=NOW) is not None
    # And the flow does not consult the rule at all, so no later edit to the row's
    # tolerance can make it skip a late poll.
    assert "missed_run_state" not in vars(batch_wait)
    state = batch_wait.tvbf_batch_wait(return_state=True)

    assert state.is_completed()
    assert len(outstanding.calls) == 1


@pytest.fixture
def weekly(monkeypatch: pytest.MonkeyPatch) -> None:
    """The weekly flow with no upstream to wait for: the wait reads the server's runs."""
    monkeypatch.setattr(jobs, "wait_for_upstream", lambda row: None)


@pytest.mark.parametrize("command_state", [Completed(), state_for_exit(1)], ids=["0", "1"])
def test_the_weekly_flow_starts_one_batch_wait_after_its_command_exits(
    monkeypatch: pytest.MonkeyPatch, runs: UUID, weekly: None, command_state: State
) -> None:
    submit = FakeCollect(command_state)
    monkeypatch.setattr(jobs, "run_command", submit)

    state = jobs.tvbf_weekly_recommendations(return_state=True)

    assert state.type == command_state.type
    assert [argv[-1] for argv, _ in submit.calls] == ["tvbf.jobs.recommendations_submit"]
    [started] = _runs(runs)
    # Started now, not at a poll time: no idempotency key, no scheduled instant.
    assert started.auto_scheduled is False


@pytest.mark.parametrize("command_state", [Completed(), state_for_exit(1)], ids=["0", "1"])
def test_a_batch_wait_that_will_not_start_leaves_the_weekly_state_alone(
    monkeypatch: pytest.MonkeyPatch, runs: UUID, weekly: None, command_state: State
) -> None:
    def refuse(*_: object, **__: object) -> FlowRun:
        raise RuntimeError("the server is away")

    monkeypatch.setattr(jobs, "run_command", FakeCollect(command_state))
    monkeypatch.setattr(batch_wait, "run_deployment", refuse)

    state = jobs.tvbf_weekly_recommendations(return_state=True)

    assert state.type == command_state.type
    assert _runs(runs) == []


def test_the_answer_is_read_from_the_last_non_empty_line() -> None:
    answer = parse_answer(_answer(True, next_poll_at=NEXT_POLL) + "\n\n")

    assert answer.outstanding is True
    assert answer.next_poll_at == NEXT_POLL
    assert (answer.open_batches, answer.undeleted_batches) == (1, 0)


def test_a_null_next_poll_is_none() -> None:
    assert parse_answer(_answer(False)).next_poll_at is None


@pytest.mark.parametrize(
    "output",
    [
        "",
        "\n\n",
        "not json\n",
        "[1, 2]\n",
        '{"outstanding": "yes"}\n',
        '{"next_poll_at": null}\n',
        '{"outstanding": true, "next_poll_at": "2026-12-07T12:25:00"}\n',
        '{"outstanding": true, "next_poll_at": "soon"}\n',
        '{"outstanding": true, "next_poll_at": 1765110300}\n',
    ],
)
def test_an_answer_that_is_not_the_promised_one_is_refused(output: str) -> None:
    with pytest.raises(AnswerError):
        parse_answer(output)
