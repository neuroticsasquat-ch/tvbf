"""Does a Claude Message Batch answer the weekly prompt as the synchronous call does?

NEU-3017, the probe that opens that ticket (spec §9, decision N4). NEU-3016
chose Claude Opus 5.5 on synchronous calls. The weekly cohort goes as one batch
(NEU-2562), and whether a batch request honours structured outputs
(`output_config.format`) the way a synchronous one did is a measurement, not a
reading of the documentation. If it does not, the batch client NEU-3017's
second pull request adds is worthless, so this runs first, on the raw
`anthropic` SDK, before that client exists.

## What it sends

The payloads of the three accounts NEU-3016 measured — the owner's, the largest
library and a small one — each `--runs` times (3), as **one batch** to the
model `--model` names (`claude-opus-5-5`). Each request carries exactly what
NEU-3016's synchronous call carried: `system` is `prompt.INSTRUCTION`, the user
message is the payload's bytes, `output_config.format` is `prompt.OUTPUT_SCHEMA`,
thinking is adaptive, effort is `medium` and `max_tokens` is the production
8,192. No fallback model is set (spec N5).

Each `custom_id` is a UUID derived from the payload's label and the run number,
so `collect` maps a line back to its payload from the same `--payload`
arguments and the provider never sees a label.

`submit --bad-model` sends one request naming a model that does not exist, as a
batch of its own, with `{}` as its payload: no watch history goes with it, and
it costs nothing. It shows how a withdrawn model appears in a batch — a refused
create, or an `errored` line and its error type (spec §9).

## Two commands, because the provider ends a batch, not this script

A batch ends when the provider ends it, usually within minutes and at most 24
hours, and nothing ends it sooner with its answers. No process is held open
between the two commands.

* `submit` prints the batch id and exits.
* `collect <batch id>` takes the same `--payload` arguments. If the batch has
  not ended it prints the status and counts and **exits 2**: run it again
  later. Once it has ended it prints, per request, the result type, the stop
  reason, whether the pass's read-back accepted the answer, the rows the pass
  would store (NEU-3016's count: resolved, past the never-recommend filter and
  duplicate removal) and the tokens in and out. Then the totals and the time
  from creation to end. Then it **deletes the batch**, whatever the verdict,
  and checks that retrieving the batch and its results both answer 404, and
  whether the deleted id is still listed.

## `--via-client`: the same batch through `AnthropicBatchClient`

NEU-3017's second pull request added the client the pass and collect use. With
`--via-client` on both commands the same requests go through it instead of the
raw SDK: `submit` is `stage` then `create`; `collect` is `state`, `download`
(each line read back by the client's own `read_message`), then the client's
`delete`, then the same two 404 checks on the raw SDK. The verdict is the same.
The client is given an in-process limiter, so the probe still takes no rate
budget.

**Always run `collect` to the end.** A batch that is never collected keeps
every payload at the provider for 29 days.

## The verdict

**Pass**: every submitted request has a line, every line `succeeded`, none was
cut off at `max_tokens`, none refused, every answer parses as the output
contract, and both the batch and its results answer 404 after the delete.
Anything else is **fail** (exit 1): write what happened on NEU-3017 and replan
before the second pull request starts. A bad-model batch has no verdict: its
outcome is printed, and recorded in `.claude/docs/patterns-recommendations.md`.

## Payloads and answers never leave the machine except to the provider

It prints no title and no reason: only counts, statuses, stop reasons, token
usage and error *types* (never a provider's error message, which can quote the
request). It writes nothing to disk. `answer.resolve_all` logs dropped titles at
INFO, so the loggers are held at WARNING. A payload is a user's complete watch
history: delete the payload files once `collect` has run, and never commit them.

## Running it

Against the local database the payloads were compiled from, with no refresh in
between, because the never-recommend set is read at `collect` time and must
match the payload. Put `ANTHROPIC_API_KEY` in `.env` (never on the command
line), then `task restart`. Use a key from a workspace other than the one tvbf
will run in (spec §7).

    docker compose exec -T tvbf-backend sh -c \\
        'python -m tvbf.jobs.weekly_recommendations --dry-run --user <uuid> > /tmp/owner.json'
    # ... and /tmp/largest.json, /tmp/small.json, each with its own account

    docker compose exec tvbf-backend python scripts/probe_claude_batch.py submit \\
        --payload /tmp/owner.json:<uuid> --payload /tmp/largest.json:<uuid> \\
        --payload /tmp/small.json:<uuid>

    docker compose exec tvbf-backend python scripts/probe_claude_batch.py collect <batch id> \\
        --payload /tmp/owner.json:<uuid> --payload /tmp/largest.json:<uuid> \\
        --payload /tmp/small.json:<uuid>

    docker compose exec tvbf-backend python scripts/probe_claude_batch.py submit --bad-model
    docker compose exec tvbf-backend python scripts/probe_claude_batch.py collect <batch id>

    docker compose exec -T tvbf-backend rm /tmp/owner.json /tmp/largest.json /tmp/small.json

Each `--payload` is `<path>:<user uuid>`, and the file's stem is its label. A
payload with an id no local account has is refused before any call is made.

Expected spend: under $1, at half the synchronous price. The probe takes no rate
budget: it makes a handful of control calls, far under any ceiling.
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

import anthropic
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.app.models import User
from tvbf.db import SessionLocal
from tvbf.llm.anthropic_batch import AnthropicBatchClient
from tvbf.llm.client import parse_object
from tvbf.llm.types import (
    BatchRequest,
    BatchState,
    LLMError,
    LLMResponse,
    LLMResponseInvalid,
    Prompt,
)
from tvbf.rate_budget import RateLimiter
from tvbf.recommendations.answer import read_response
from tvbf.recommendations.exclusion import load_show_ids_never_to_recommend
from tvbf.recommendations.prompt import INSTRUCTION, OUTPUT_SCHEMA

MODEL = "claude-opus-5-5"
"""The model NEU-3016 chose."""

BAD_MODEL = "claude-no-such-model-neu-3017"
"""A model the provider does not serve, for `submit --bad-model`."""

EFFORT = "medium"
"""NEU-3016's measured effort (spec N8)."""

MAX_TOKENS = Prompt(system="", user="").max_tokens
"""The production ceiling, 8,192 (NEU-2542), read from `Prompt` rather than restated."""

NAMESPACE = UUID("6e7e0daa-dffb-4635-9b87-ae059e48c265")
"""NEU-3017's Linear id: the namespace each `custom_id` is derived in."""

BAD_MODEL_ID = str(uuid5(NAMESPACE, "bad-model"))

LIST_LIMIT = 100
"""One page of the workspace's batches, newest first."""


@dataclass
class Payload:
    label: str
    user_id: UUID
    text: str
    excluded_show_ids: frozenset[int]


def custom_id(label: str, run: int) -> str:
    """A UUID per (payload, run). The provider allows `[a-zA-Z0-9_-]{1,64}`."""
    return str(uuid5(NAMESPACE, f"{label}:{run}"))


def parse_payload_arg(value: str) -> tuple[Path, UUID]:
    """`<path>:<user uuid>`, split on the last colon so a path may carry one."""
    path, sep, raw_id = value.rpartition(":")
    if not sep or not path:
        raise argparse.ArgumentTypeError(f"{value!r} is not <path>:<user uuid>")
    try:
        user_id = UUID(raw_id)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw_id!r} is not a user uuid") from None
    return Path(path), user_id


async def load_payloads(db: AsyncSession, args: list[tuple[Path, UUID]]) -> list[Payload]:
    """Read every payload and its account's never-recommend set, or refuse before any call.

    `probe_claude_recommendations.load_payloads`, restated: scripts are not a package.
    """
    payloads: list[Payload] = []
    for path, user_id in args:
        label = path.stem
        if any(p.label == label for p in payloads):
            raise SystemExit(f"two payloads share the label {label!r}; rename one file")
        if await db.scalar(select(User.id).where(User.id == user_id)) is None:
            raise SystemExit(f"{label}: no local account has id {user_id}")
        # The dry run prints `payload.json + "\n"`; the pass sends the bytes
        # without that newline, so strip exactly the whitespace around them.
        text = path.read_text(encoding="utf-8").strip()
        json.loads(text)  # refuse a file that is not a payload before paying for it
        payloads.append(
            Payload(
                label=label,
                user_id=user_id,
                text=text,
                excluded_show_ids=await load_show_ids_never_to_recommend(db, user_id=user_id),
            )
        )
    return payloads


def params(model: str, user: str) -> dict[str, Any]:
    """The request NEU-3016's synchronous call made, as a batch request's `params`."""
    return {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": INSTRUCTION,
        "messages": [{"role": "user", "content": user}],
        "thinking": {"type": "adaptive"},
        "output_config": {
            "effort": EFFORT,
            "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
        },
    }


def error_type(exc: anthropic.APIStatusError) -> str:
    """The provider's error type from the parsed body, never its message."""
    body = exc.body
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("type"), str):
            return error["type"]
    return "unknown"


def describe(exc: Exception) -> str:
    if isinstance(exc, anthropic.APIStatusError):
        return f"HTTP {exc.status_code} {error_type(exc)}"
    # The type only: a message could quote the request.
    return type(exc).__name__


def counts(batch: Any) -> str:
    c = batch.request_counts
    return (
        f"processing={c.processing} succeeded={c.succeeded} errored={c.errored}"
        f" canceled={c.canceled} expired={c.expired}"
    )


def batch_client(model: str) -> AnthropicBatchClient:
    """The client the pass and collect use (NEU-3017), on an in-process limiter."""
    return AnthropicBatchClient(
        api_key=os.environ["ANTHROPIC_API_KEY"],
        model=model,
        output_schema=OUTPUT_SCHEMA,
        effort=EFFORT,
        rate_calls=5,
        rate_window=1,
        limiter=RateLimiter(5, 1),
    )


def state_counts(state: BatchState) -> str:
    return f"total={state.total} completed={state.completed} failed={state.failed}"


async def submit_via_client(args: argparse.Namespace) -> int:
    """`submit`, through `AnthropicBatchClient.stage` and `create`."""
    if args.bad_model:
        model = BAD_MODEL
        requests = [BatchRequest(BAD_MODEL_ID, Prompt(system=INSTRUCTION, user="{}"))]
    else:
        if not args.payload:
            print("submit needs --payload (or --bad-model)", file=sys.stderr)
            return 1
        model = args.model
        async with SessionLocal() as db:
            payloads = await load_payloads(db, args.payload)
        requests = [
            BatchRequest(custom_id(p.label, run), Prompt(system=INSTRUCTION, user=p.text))
            for run in range(1, args.runs + 1)
            for p in payloads
        ]
    async with batch_client(model) as client:
        try:
            state = await client.create(await client.stage(requests))
        except (LLMError, ValueError) as exc:
            # The client's messages carry statuses and error types, never the provider's.
            print(f"create refused: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    print(f"submitted {len(requests)} request(s) via the client: {state.raw_status}")
    print(f"batch id: {state.id}")
    print("run `collect --via-client` with that id (and the same --payload arguments)")
    return 0


async def submit(client: anthropic.AsyncAnthropic, args: argparse.Namespace) -> int:
    if args.bad_model:
        requests = [{"custom_id": BAD_MODEL_ID, "params": params(BAD_MODEL, "{}")}]
    else:
        if not args.payload:
            print("submit needs --payload (or --bad-model)", file=sys.stderr)
            return 1
        async with SessionLocal() as db:
            payloads = await load_payloads(db, args.payload)
        requests = [
            {"custom_id": custom_id(p.label, run), "params": params(args.model, p.text)}
            for run in range(1, args.runs + 1)
            for p in payloads
        ]
    try:
        # One try: a retried create after a lost answer could start a second batch.
        batch = await client.messages.batches.create(requests=requests)  # type: ignore[arg-type]
    except anthropic.APIError as exc:
        print(f"create refused: {describe(exc)}", file=sys.stderr)
        return 1
    print(f"submitted {len(requests)} request(s): {counts(batch)}")
    print(f"batch id: {batch.id}")
    print("run `collect` with that id (and the same --payload arguments) until it exits 0 or 1")
    return 0


@dataclass
class Line:
    label: str
    run: int
    result: str
    stop_reason: str | None = None
    detail: str = ""
    parsed: bool = False
    stored: int = 0
    tokens_in: int = 0
    tokens_out: int = 0

    @property
    def ok(self) -> bool:
        return self.result == "succeeded" and self.stop_reason == "end_turn" and self.parsed


async def read_line(db: AsyncSession, entry: Any, payload: Payload | None, line: Line) -> None:
    """One result line, read back as the pass would read a synchronous answer."""
    result = entry.result
    if result.type == "errored":
        line.detail = f"error type {result.error.error.type}"
        return
    if result.type != "succeeded":
        return
    message = result.message
    line.stop_reason = message.stop_reason
    line.tokens_in = message.usage.input_tokens
    line.tokens_out = message.usage.output_tokens
    if message.stop_reason == "refusal":
        category = message.stop_details.category if message.stop_details else None
        line.detail = f"refused ({category})"
        return
    text = next((block.text for block in message.content if block.type == "text"), "")
    if not text:
        line.detail = "no text block"
        return
    try:
        response = LLMResponse(
            parsed=parse_object(text),
            text=text,
            input_tokens=line.tokens_in,
            output_tokens=line.tokens_out,
        )
    except LLMResponseInvalid as exc:
        # The messages name a key list, a type or a decoder position — never content.
        line.detail = str(exc)
        return
    if payload is None:
        line.detail = "no --payload names this request; not read back"
        return
    try:
        attempt = await read_response(db, response, excluded_show_ids=payload.excluded_show_ids)
    except LLMResponseInvalid:
        # Not `str(exc)`: `parse_suggestions` names the object's keys.
        line.detail = "the object is not the output contract"
        return
    line.parsed = True
    line.stored = len(attempt.rows)
    if not attempt.believable:
        line.detail = "UNBELIEVABLE"


async def read_outcome(
    db: AsyncSession, outcome: LLMResponse | LLMError, payload: Payload | None, line: Line
) -> None:
    """One `download` value, read back as the pass reads it."""
    if not isinstance(outcome, LLMResponse):
        line.detail = f"{type(outcome).__name__}: {outcome}"
        return
    line.stop_reason = "end_turn"  # `read_message` believes no other
    line.tokens_in, line.tokens_out = outcome.input_tokens, outcome.output_tokens
    if payload is None:
        line.detail = "no --payload names this request; not read back"
        return
    try:
        attempt = await read_response(db, outcome, excluded_show_ids=payload.excluded_show_ids)
    except LLMResponseInvalid:
        line.detail = "the object is not the output contract"
        return
    line.parsed = True
    line.stored = len(attempt.rows)
    if not attempt.believable:
        line.detail = "UNBELIEVABLE"


async def expect_404(what: str, call: Any) -> bool:
    try:
        await call
    except anthropic.NotFoundError:
        print(f"  {what}: 404, as expected")
        return True
    except anthropic.APIError as exc:
        print(f"  {what}: {describe(exc)}, not 404")
        return False
    print(f"  {what}: answered, not 404")
    return False


def expected_lines(
    payloads: list[Payload], runs: int
) -> dict[str, tuple[str, int, Payload | None]]:
    expected: dict[str, tuple[str, int, Payload | None]] = {
        custom_id(p.label, run): (p.label, run, p)
        for run in range(1, runs + 1)
        for p in payloads
    }
    expected[BAD_MODEL_ID] = ("bad-model", 1, None)
    return expected


async def collect_via_client(client: anthropic.AsyncAnthropic, args: argparse.Namespace) -> int:
    """`collect`, through `AnthropicBatchClient.state`, `download` and `delete`."""
    payloads: list[Payload] = []
    if args.payload:
        async with SessionLocal() as db:
            payloads = await load_payloads(db, args.payload)
    # The client's model only names what it would ask; reading a batch asks nothing.
    async with batch_client(MODEL) as via:
        try:
            state = await via.state(args.batch_id)
        except LLMError as exc:
            print(f"state failed: {exc}", file=sys.stderr)
            return 1
        if not state.terminal:
            print(f"status {state.raw_status}: {state_counts(state)}")
            print("not ended yet: run `collect --via-client` again later")
            return 2
        outcomes = await via.download(state)
        expected = expected_lines(payloads, args.runs)
        lines: dict[str, Line] = {}
        async with SessionLocal() as db:
            for cid, outcome in outcomes.items():
                label, run, payload = expected.get(cid, ("unknown", 0, None))
                result = "succeeded" if isinstance(outcome, LLMResponse) else "failed"
                line = Line(label=label, run=run, result=result)
                await read_outcome(db, outcome, payload, line)
                lines[cid] = line
        print(f"\n--- {len(lines)} result line(s) via the client, {state_counts(state)} ---")
        print_lines(lines)
        print("\n--- delete (via the client) ---")
        deleted = True
        try:
            await via.delete(state.id, [])
            print("  delete: done")
        except LLMError as exc:
            deleted = False
            print(f"  delete failed: {exc}: the batch is still at the provider")
    return await after_delete(client, state.id, deleted, lines, expected, payloads)


def print_lines(lines: dict[str, Line]) -> None:
    for line in sorted(lines.values(), key=lambda x: (x.label, x.run)):
        state = "parsed" if line.parsed else "NOT PARSED"
        print(
            f"  {line.label:<12} #{line.run}  {line.result:<9}  stop={line.stop_reason}"
            f"  {state}  stored={line.stored:>2}  tokens={line.tokens_in}/{line.tokens_out}"
            f"{'  (' + line.detail + ')' if line.detail else ''}"
        )
    tokens_in = sum(line.tokens_in for line in lines.values())
    tokens_out = sum(line.tokens_out for line in lines.values())
    print(f"  total tokens {tokens_in} in / {tokens_out} out")


async def collect(client: anthropic.AsyncAnthropic, args: argparse.Namespace) -> int:
    batches = client.messages.batches
    payloads: list[Payload] = []
    if args.payload:
        async with SessionLocal() as db:
            payloads = await load_payloads(db, args.payload)

    try:
        batch = await batches.retrieve(args.batch_id)
    except anthropic.APIError as exc:
        print(f"retrieve failed: {describe(exc)}", file=sys.stderr)
        return 1
    if batch.processing_status != "ended":
        print(f"status {batch.processing_status}: {counts(batch)}")
        print("not ended yet: run `collect` again later")
        return 2

    expected = expected_lines(payloads, args.runs)
    lines: dict[str, Line] = {}
    async with SessionLocal() as db:
        async for entry in await batches.results(batch.id):
            label, run, payload = expected.get(entry.custom_id, ("unknown", 0, None))
            line = Line(label=label, run=run, result=entry.result.type)
            await read_line(db, entry, payload, line)
            lines[entry.custom_id] = line

    print(f"\n--- {len(lines)} result line(s), {counts(batch)} ---")
    print_lines(lines)
    if batch.ended_at is not None:
        minutes = (batch.ended_at - batch.created_at).total_seconds() / 60
        print(f"  created to ended: {minutes:.1f} min (provider timestamps)")

    print("\n--- delete ---")
    deleted = True
    try:
        await batches.delete(batch.id)
        print("  delete: done")
    except anthropic.APIError as exc:
        deleted = False
        print(f"  delete failed: {describe(exc)}: the batch is still at the provider")
    return await after_delete(client, batch.id, deleted, lines, expected, payloads)


async def after_delete(
    client: anthropic.AsyncAnthropic,
    batch_id: str,
    deleted: bool,
    lines: dict[str, Line],
    expected: dict[str, tuple[str, int, Payload | None]],
    payloads: list[Payload],
) -> int:
    """The two 404 checks, the list check and the verdict, for either path."""
    batches = client.messages.batches
    gone = await expect_404("retrieve after delete", batches.retrieve(batch_id))
    results_gone = await expect_404(
        "results after delete",
        # Straight to the results endpoint: `batches.results` retrieves the batch
        # first, so its 404 would say nothing about the results themselves.
        client.get(f"/v1/messages/batches/{batch_id}/results", cast_to=str),
    )
    try:
        page = await batches.list(limit=LIST_LIMIT)
        listed = any(b.id == batch_id for b in page.data)
        print(f"  deleted id still listed in the first page: {'yes' if listed else 'no'}")
    except anthropic.APIError as exc:
        print(f"  list failed: {describe(exc)}")

    if not payloads and set(lines) <= {BAD_MODEL_ID}:
        print("\n--- bad-model batch: no verdict; record the line above ---")
        return 0 if deleted else 1

    print("\n--- verdict (every request answered, succeeded, end_turn, parsed; both 404s) ---")
    reasons: list[str] = []
    missing = set(expected) - {BAD_MODEL_ID} - set(lines)
    if missing:
        reasons.append(f"{len(missing)} submitted request(s) have no result line")
    if not payloads:
        reasons.append("no --payload given: nothing was read back")
    failed = [line for line in lines.values() if not line.ok]
    if failed:
        reasons.append(f"{len(failed)} of {len(lines)} line(s) not succeeded/end_turn/parsed")
    if not (deleted and gone and results_gone):
        reasons.append("the batch or its results did not answer 404 after the delete")
    print(f"  {'FAIL' if reasons else 'PASS'}")
    for reason in reasons:
        print(f"      {reason}")
    return 1 if reasons else 0


async def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("submit", "collect"):
        command = sub.add_parser(name)
        command.add_argument(
            "--payload",
            action="append",
            default=[],
            type=parse_payload_arg,
            help="a --dry-run payload and its account: <path>:<user uuid>",
        )
        command.add_argument("--runs", type=int, default=3, help="requests per payload")
        command.add_argument(
            "--via-client",
            action="store_true",
            help="go through AnthropicBatchClient rather than the raw SDK",
        )
        if name == "submit":
            command.add_argument("--model", default=MODEL, help="the Claude model to ask")
            command.add_argument(
                "--bad-model", action="store_true", help="one request naming no real model"
            )
        else:
            command.add_argument("batch_id", help="the id `submit` printed")
    args = parser.parse_args()

    # `answer.resolve_all` logs every dropped and recovered title at INFO, and the
    # HTTP client logs every URL there: held at WARNING.
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("tvbf").setLevel(logging.WARNING)

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY must be set (in .env, then `task restart`)", file=sys.stderr)
        return 1
    if args.command == "submit" and args.via_client:
        return await submit_via_client(args)
    async with anthropic.AsyncAnthropic(max_retries=0) as client:
        if args.command == "submit":
            return await submit(client, args)
        if args.via_client:
            return await collect_via_client(client, args)
        return await collect(client, args)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
