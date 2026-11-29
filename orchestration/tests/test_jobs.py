"""The jobs' flows (project spec §4.3, §4.4)."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from prefect import Flow
from prefect.client.schemas.objects import FlowRun, State, StateType

from flows import batch_wait, command, jobs
from flows.deployments import BY_FLOW, DEPLOYMENTS, Deployment

# The rows whose flow is a job's own, in jobs.py; the batch wait's is tested apart.
JOB_ROWS = [row for row in DEPLOYMENTS if row.file == "flows/jobs.py"]


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> State:
        self.calls.append((argv, kwargs))
        return State(type=StateType.COMPLETED)


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wait is tested in test_wait.py; here it would read the shared server's runs."""
    monkeypatch.setattr(jobs, "wait_for_upstream", lambda row: None)


class Starts:
    def __init__(self) -> None:
        self.count = 0

    def __call__(self) -> None:
        self.count += 1


@pytest.fixture(autouse=True)
def starts(monkeypatch: pytest.MonkeyPatch) -> Starts:
    """The batch wait's start, counted: it is tested against the server in test_batch_wait.py."""
    fake = Starts()
    monkeypatch.setattr(batch_wait, "start_batch_wait", fake)
    return fake


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    fake = FakeRunner()
    monkeypatch.setattr(jobs, "run_command", fake)
    return fake


def _flows(*modules: object) -> dict[str, Flow[[], State]]:
    return {
        v.name: v
        for module in modules or (jobs,)
        for v in vars(module).values()
        if isinstance(v, Flow)
    }


def _late_scheduled_run() -> FlowRun:
    return FlowRun.model_validate(
        {
            "flow_id": uuid.uuid4(),
            "auto_scheduled": True,
            "expected_start_time": datetime.now(UTC) - timedelta(hours=2),
        }
    )


def test_every_table_row_has_a_flow_and_no_flow_retries() -> None:
    flows = _flows(jobs, batch_wait)

    assert sorted(flows) == sorted(BY_FLOW)
    assert all(f.retries == 0 for f in flows.values())
    for row in DEPLOYMENTS:
        assert row.entrypoint == f"{row.file}:{flows[row.flow].fn.__name__}"
    assert sorted(_flows(batch_wait)) == ["tvbf-batch-wait"]


@pytest.mark.parametrize("row", JOB_ROWS, ids=lambda row: row.flow)
def test_a_flow_runs_its_rows_command(row: Deployment, runner: FakeRunner) -> None:
    state = _flows()[row.flow](return_state=True)

    assert state.is_completed()
    assert runner.calls == [
        (
            [command.WRAPPER, command.PYTHON, "-m", row.module],
            {
                "job": row.job,
                "timeout_seconds": row.timeout_seconds,
                "deadman_env": row.deadman_env,
            },
        )
    ]


@pytest.mark.parametrize("row", JOB_ROWS, ids=lambda row: row.flow)
def test_a_late_scheduled_run_is_missed_and_runs_nothing(
    row: Deployment, runner: FakeRunner, starts: Starts, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jobs, "_current_flow_run", _late_scheduled_run)

    state = _flows()[row.flow](return_state=True)

    assert (state.type, state.name) == (StateType.CANCELLED, "Missed")
    assert runner.calls == []
    # A missed weekly run ran no submit, so it starts no batch wait.
    assert starts.count == 0


def test_the_weekly_flow_starts_the_batch_wait_after_its_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    def submit(argv: list[str], **_: object) -> State:
        events.append("command")
        return State(type=StateType.FAILED)

    monkeypatch.setattr(jobs, "run_command", submit)
    monkeypatch.setattr(batch_wait, "start_batch_wait", lambda: events.append("start"))

    state = jobs.tvbf_weekly_recommendations(return_state=True)

    assert state.is_failed()
    assert events == ["command", "start"]


@pytest.mark.parametrize("row", JOB_ROWS, ids=lambda row: row.flow)
def test_only_the_weekly_flow_starts_a_batch_wait(
    row: Deployment, runner: FakeRunner, starts: Starts
) -> None:
    _flows()[row.flow](return_state=True)

    assert starts.count == (1 if row.flow == "tvbf-weekly-recommendations" else 0)


def test_the_weekly_row_submits_the_batch() -> None:
    row = BY_FLOW["tvbf-weekly-recommendations"]

    assert (row.module, row.timeout_seconds) == ("tvbf.jobs.recommendations_submit", 3600)
    assert (row.cron, row.runs_after) == ("15 12 * * 1", ("tvbf-catalog-delta",))


def test_the_job_name_is_the_modules_last_part() -> None:
    assert BY_FLOW["tvbf-catalog-delta"].job == "catalog_update"
