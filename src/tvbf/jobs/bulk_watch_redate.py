"""The one-off re-date of past bulk marks, as a CLI (NEU-3491, ADR-0018).

    python -m tvbf.jobs.bulk_watch_redate report
    python -m tvbf.jobs.bulk_watch_redate redate

Bulk marks used to stamp every episode with the moment of the click, which put a
show somebody caught up on at the top of every Last Watched sort. New ones are
dated by air date; this corrects the rows already written, and moves the Next
Episode import's midnight rows to noon so that one convention covers both.
`tvbf.app.watch_dates` holds the rule and the two functions; this is argparse over
them, on the shape of `jobs/episode_repoint.py`: run by hand, no run row, no
deadman, no schedule.

**Run `report` first, and dump `app.user_episode_watch` before `redate`.** The
re-date overwrites the moment of each past bulk mark, which otherwise survives only
in the activity ledger, and only for activities not since collapsed or cancelled.
The dump is the way back.

**Both modes write one JSON object to stdout and nothing else**, so it travels over
`ssh 'docker exec ...'`: `report` what would change, `redate` what it changed. It
holds counts only. Logs go to stderr. `redate` is one transaction and safe to
repeat: a second run changes nothing.

**Exit codes: 0 = done, 1 = it raised, and nothing was written.**
"""

import argparse
import asyncio
import json
import logging
import sys

from tvbf.app import watch_dates
from tvbf.config import get_settings
from tvbf.db import SessionLocal
from tvbf.logging_config import configure_logging
from tvbf.telemetry import record_handled_exception

log = logging.getLogger(__name__)


async def run(args: argparse.Namespace) -> int:
    """The whole job, minus argument parsing. Returns the process exit code.

    Split out from `main` so tests can await it on their own event loop, as in
    `jobs/episode_repoint.py`.
    """
    async with SessionLocal() as session:
        if args.mode == "redate":
            counts = await watch_dates.redate(session)
            await session.commit()
        else:
            counts = await watch_dates.report(session)

    sys.stdout.write(json.dumps(counts.to_dict(), indent=2) + "\n")
    log.info(
        "%s %d row(s) of %d in %d bulk mark(s), and %d import row(s), for %d user(s)",
        "re-dated" if args.mode == "redate" else "would re-date",
        counts.rows_to_redate,
        counts.bulk_rows,
        counts.bulk_groups,
        counts.import_rows_to_shift,
        counts.users_affected,
    )
    return 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m tvbf.jobs.bulk_watch_redate")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("report", help="count what the re-date would change (JSON); writes nothing")
    modes.add_parser("redate", help="date past bulk marks by air date, once (JSON)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    configure_logging(get_settings().log_level)
    try:
        return asyncio.run(run(args))
    except Exception as exc:
        log.exception("bulk watch re-date failed")
        record_handled_exception(exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
