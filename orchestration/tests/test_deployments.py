"""The deployments table (project spec §4.5)."""

import ast
import sys
from pathlib import Path

from flows import deployments
from flows.deployments import BY_FLOW, DEPLOYMENTS


def test_every_flow_name_starts_with_tvbf() -> None:
    # The server is shared by every app on the box: the prefix is tvbf's namespace.
    assert all(row.flow.startswith("tvbf-") for row in DEPLOYMENTS)


def test_flow_names_are_unique() -> None:
    assert len(BY_FLOW) == len(DEPLOYMENTS)


def test_every_row_has_a_timeout() -> None:
    assert all(row.timeout_seconds > 0 for row in DEPLOYMENTS)


def test_every_row_is_active() -> None:
    # The cutover is done (spec §4.13, stage 4 was NEU-2561): Prefect schedules every
    # job, and Coolify none.
    assert [row.flow for row in DEPLOYMENTS if not row.active] == []


def test_every_runs_after_name_is_a_flow_in_the_table() -> None:
    for row in DEPLOYMENTS:
        assert set(row.runs_after) <= set(BY_FLOW), row.flow


def test_the_runs_after_graph_has_no_cycle() -> None:
    done: set[str] = set()

    def visit(flow: str, path: tuple[str, ...]) -> None:
        assert flow not in path, f"cycle: {' -> '.join((*path, flow))}"
        if flow in done:
            return
        for upstream in BY_FLOW[flow].runs_after:
            visit(upstream, (*path, flow))
        done.add(flow)

    for row in DEPLOYMENTS:
        visit(row.flow, ())


def test_every_row_is_on_the_one_pool() -> None:
    assert {row.pool for row in DEPLOYMENTS} == {"tvbf-jobs"}


def test_the_table_imports_only_the_standard_library() -> None:
    tree = ast.parse(Path(deployments.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import is not the standard library"
            imported.add((node.module or "").split(".")[0])

    assert imported, "no imports found: the check read the wrong file"
    assert imported <= sys.stdlib_module_names, imported - sys.stdlib_module_names


def test_the_batch_wait_row_is_the_daily_look_and_has_no_missed_run_tolerance() -> None:
    row = BY_FLOW["tvbf-batch-wait"]

    assert row.module == "tvbf.jobs.recommendations_collect"
    assert (row.cron, row.timeout_seconds) == ("7 18 * * *", 36000)
    assert row.deadman_env == "HEALTHCHECK_RECOMMENDATIONS_URL"
    assert row.tolerance_minutes is None
    assert row.runs_after == ()
    assert row.entrypoint == "flows/batch_wait.py:tvbf_batch_wait"
    # Off the app's 5-minute poll grid, so the look never shares a chain run's instant.
    assert int(row.cron.split()[0]) % 5 != 0


def test_outstanding_has_a_module_and_no_row() -> None:
    assert deployments.OUTSTANDING_MODULE == "tvbf.jobs.recommendations_outstanding"
    assert deployments.OUTSTANDING_MODULE not in {row.module for row in DEPLOYMENTS}
