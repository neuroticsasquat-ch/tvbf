"""Does a DeepInfra batch honour JSON mode, and answer as well as a synchronous call?

NEU-2558, the probe that can stop NEU-2550's story (project spec §4.14, item 1).
The batch path parses every answer as JSON, and DeepInfra's docs (read
2026-11-27) do not say whether a batch honours `response_format`. If it does
not, the other five tickets of the story are worthless, so this runs before any
of them.

## What it sends

The payloads of the three accounts NEU-2409 measured — the owner's, the largest
library and a small one — each `--runs` times (3), as **one batch** of one-user
requests to the model `--model` names, and **the same requests synchronously**
in the same run, while the batch is in flight. Both sides send the body
`llm/client._to_wire` builds from `recommendations/prompt.build_prompt`, so the
instruction, `max_tokens` and `response_format` are the pass's own rather than a
copy of them. `--model` should be the id `RECOMMENDATION_MODEL` names in
production; a probe of any other model answers a question nobody asked.

## How it scores

Both sides run every answer through the pass's own read-back: the envelope
(`llm/api_payloads.ChatCompletion`), the content and object checks
(`llm/client`), then `prompt.parse_suggestions`. An answer **parses** when that
chain raises nothing. **Usable** is NEU-2409's measure, and
`probe_deepinfra_capacity.py`'s: distinct returned titles absent from the
payload, under the same loose fold. It counts the titles the contract kept, not
the entries it dropped, because a dropped entry is not one the pass could store.

**The verdict is pass** only if every batch answer parses and, for each
payload, the batch answers' median usable count is no more than
`MAX_MEDIAN_SHORTFALL` (3) below the synchronous median. Otherwise it is
**fail** — except when a payload has no synchronous answer that parsed, which
leaves nothing to compare against and is reported **inconclusive**: a
synchronous failure says nothing about the batch, and reading it as a fail
would cancel five tickets on the wrong side's hiccup. Exit 0, 1 and 2.

## What else it records

The time from submit to a terminal status, by the clock and by the provider's
own timestamps; the shape of one output-file line, its values replaced by their
types; the token usage, per answer and as the batch reports it; and, for the
input file and every file the batch produced, whether `DELETE` succeeded and a
later `GET` answered 404.

**It deletes every provider file before it exits, whatever the verdict** — a
crash or Ctrl-C included, through `finally`. A batch still running at that
point is cancelled first and watched for a few minutes until it says
`cancelled`, so the files the cancel writes are deleted too. If it never says
so, its id is printed and whatever it writes later is **not** deleted: check it
by hand. Every file is also created with a short expiry (`--expiry-seconds`,
two days) as a second line, so a delete that fails is not a 30-day copy of
three watch histories.

## Payloads and answers never leave the machine except to the provider

This script writes nothing to disk, and prints nothing a user watched or the
model said: only counts, statuses, the provider's error *codes* (never its error
text, which could quote a request line or name the model) and a type-only line
shape. A payload is a user's complete watch history, which is why `--dry-run`
has no HTTP surface either. The payload files the dry run writes below live in
the container's `/tmp`, which a recreate clears; delete them once the run ends.

## Running it

Compile the three payloads with the job's dry run, against a local database
refreshed from production (`task db:refresh` keeps user ids). The dry run
refuses without `RECOMMENDATION_MODEL`, so set it in `.env` beside
`DEEPINFRA_API_KEY` and `task restart`. Name each file for its account: the stem
is the payload's label in every line printed and the `custom_id` prefix sent.

    docker compose exec -T tvbf-backend sh -c \\
        'python -m tvbf.jobs.weekly_recommendations --dry-run --user <uuid> > /tmp/owner.json'
    # ... and /tmp/largest.json, /tmp/small.json

    docker compose exec tvbf-backend sh -c \\
        'python scripts/probe_deepinfra_batch.py --model "$RECOMMENDATION_MODEL" \\
            --payload /tmp/owner.json --payload /tmp/largest.json --payload /tmp/small.json'

    docker compose exec -T tvbf-backend rm /tmp/owner.json /tmp/largest.json /tmp/small.json

The single quotes matter: `$RECOMMENDATION_MODEL` is the container's, from
`.env`, not the host shell's. An empty `--model` is refused.

**An inconclusive verdict means rerun the whole probe**, batch included, not
proceed: the batch half is only comparable with synchronous answers taken the
same day.

Expected spend: under $1 (18 calls at account scale, the batch half at 20% off).
Raw calls spend no rate budget, on `probe_deepinfra_capacity.py`'s argument: at
most `--concurrency` (3) synchronous calls are ever in flight, each taking tens
of seconds, which is far under the 5/s `DEEPINFRA_RATE_LIMIT_REQUESTS` ceiling;
batch usage does not count against real-time limits at all.

## Where the verdict goes

`.claude/docs/patterns-recommendations.md`, beside the other measured DeepInfra
findings, and a comment on NEU-2550. **Record "the production model", never its
id**: this repository is public, and `probe_deepinfra_capacity.py` keeps the
running id out of it for that reason. This script never prints the id either.
"""

import argparse
import asyncio
import json
import statistics
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from tvbf.config import get_settings
from tvbf.llm.api_payloads import ChatCompletion, ErrorEnvelope
from tvbf.llm.client import _message_content, _parse_object, _to_wire
from tvbf.llm.registry import DEEPINFRA, base_url_for
from tvbf.llm.retry import DEFAULT_RETRY_POLICY
from tvbf.llm.types import LLMResponseInvalid
from tvbf.recommendations.prompt import build_prompt, parse_suggestions

MAX_MEDIAN_SHORTFALL = 3
"""How far below the synchronous median a payload's batch median may fall (NEU-2558)."""

CHAT_ENDPOINT = "/v1/chat/completions"
TERMINAL = frozenset({"completed", "failed", "expired", "cancelled"})
GROUPS = ("liked", "not_liked", "interested", "exclude")
MIN_EXPIRY_SECONDS, MAX_EXPIRY_SECONDS = 3600, 2_592_000
"""The range DeepInfra accepts for a file's `expires_after` and a batch's `output_expires_after`."""
MAX_POLL_FAILURES = 5
"""Consecutive failed reads of the batch before the wait gives up — and cancels it."""
CANCEL_WAIT_SECONDS = 300.0
"""How long a cancelled batch is watched for the files its cancel writes."""


@dataclass
class Answer:
    """One request's outcome, on one side. Counts only — never content."""

    side: str
    label: str
    run: int
    parsed: bool = False
    usable: int = 0
    already_had: int = 0
    dropped: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    seconds: float | None = None
    error: str | None = None

    @property
    def custom_id(self) -> str:
        return f"{self.label}-{self.run}"

    def line(self) -> str:
        head = f"{self.side:<5} {self.label:<12} #{self.run}"
        if not self.parsed:
            return f"{head}  NOT PARSED  {self.error}"
        took = f"  {self.seconds:5.1f}s" if self.seconds is not None else ""
        return (
            f"{head}  parsed  usable={self.usable:>2}  already_had={self.already_had:>2}"
            f"  dropped={self.dropped}  tokens={self.tokens_in}/{self.tokens_out}{took}"
        )


def fold(title: str) -> str:
    """`probe_deepinfra_capacity.fold`, restated: scripts are not a package.

    Loose title equality for counting only, deliberately not `sql_fold.folded`,
    which runs in Postgres — this script opens no database. Over-matches rather
    than under, so `already_had` errs toward reporting a problem.
    """
    stripped = unicodedata.normalize("NFKD", str(title).casefold())
    return "".join(c for c in stripped if c.isalnum())


def named_in(payload: dict[str, Any]) -> set[str]:
    """Every title the payload names, folded — `probe_deepinfra_capacity.named_in`."""
    return {fold(row[0]) for group in GROUPS for row in payload.get(group, [])}


def shape(value: Any) -> Any:
    """`value` with every leaf replaced by its type name: a line's shape, not its content."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    if value is None:
        return "null"
    return type(value).__name__


def score(answer: Answer, body: Any, banned: set[str]) -> None:
    """Read one chat-completions body back exactly as the pass would, and count it."""
    try:
        completion = ChatCompletion.model_validate(body)
    except ValidationError:
        answer.error = "the body is not a chat-completions envelope"
        return
    if completion.usage is not None:
        answer.tokens_in = completion.usage.prompt_tokens
        answer.tokens_out = completion.usage.completion_tokens
    try:
        suggestions, dropped = parse_suggestions(_parse_object(_message_content(completion)))
    except LLMResponseInvalid as exc:
        # The messages name a key list, a type or a decoder position — never content.
        answer.error = str(exc)
        return
    titles = {fold(s.title) for s in suggestions}
    answer.parsed = True
    answer.usable = len(titles - banned)
    answer.already_had = len(titles & banned)
    answer.dropped = len(dropped)


async def sync_call(
    client: httpx.AsyncClient,
    body: dict[str, Any],
    answer: Answer,
    banned: set[str],
    semaphore: asyncio.Semaphore,
) -> None:
    """One synchronous request at the pass's own timeout. No retry: one try is the sample."""
    async with semaphore:
        started = time.monotonic()
        try:
            response = await client.post(
                "/chat/completions", json=body, timeout=DEFAULT_RETRY_POLICY.timeout
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            answer.error = f"HTTP {exc.response.status_code}"
            return
        except httpx.HTTPError as exc:
            answer.error = type(exc).__name__
            return
        finally:
            answer.seconds = time.monotonic() - started
        try:
            body = response.json()
        except ValueError:
            answer.error = "the body did not decode as JSON"
            return
        score(answer, body, banned)


async def upload(client: httpx.AsyncClient, jsonl: bytes, expiry: int) -> str:
    response = await client.post(
        "/files",
        files={"file": ("neu-2558-probe.jsonl", jsonl, "application/jsonl")},
        data={
            "purpose": "batch",
            "expires_after[anchor]": "created_at",
            "expires_after[seconds]": str(expiry),
        },
        timeout=120.0,
    )
    refuse_unless_ok(response, "upload")
    return response.json()["id"]


async def create_batch(client: httpx.AsyncClient, input_file_id: str, expiry: int) -> str:
    response = await client.post(
        "/batches",
        json={
            "input_file_id": input_file_id,
            "endpoint": CHAT_ENDPOINT,
            "completion_window": "24h",
            "output_expires_after": {"anchor": "created_at", "seconds": expiry},
            "metadata": {"ticket": "NEU-2558"},
        },
        timeout=60.0,
    )
    refuse_unless_ok(response, "create batch")
    return response.json()["id"]


def refuse_unless_ok(response: httpx.Response, step: str) -> None:
    """Raise naming the status and the provider's error code — never its error text.

    The text of a 4xx on upload or create could quote one of the request lines,
    which is a payload, and a `model_not_found` names the model; the code says
    which failure it was without either.
    """
    if response.is_success:
        return
    raise RuntimeError(f"{step} answered {response.status_code} ({provider_code(response)})")


def provider_code(response: httpx.Response) -> str:
    try:
        envelope = ErrorEnvelope.model_validate(response.json())
    except ValueError:  # a body that is not JSON, or not the envelope (ValidationError)
        return "no error envelope"
    code = envelope.error.code if envelope.error is not None else None
    return code or "no error code"


async def wait_for(
    client: httpx.AsyncClient, batch_id: str, poll: float, max_wait: float, since: float
) -> tuple[dict[str, Any], float]:
    """Poll until the batch is terminal. Returns it and the seconds since `since`, the submit.

    A failed read is retried, up to `MAX_POLL_FAILURES` in a row: the wait can
    run for hours, and one transient 5xx must not cancel a batch that is fine.
    """
    last: str | None = None
    failures = 0
    while True:
        try:
            response = await client.get(f"/batches/{batch_id}", timeout=60.0)
            refuse_unless_ok(response, "read batch")
            batch = response.json()
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            failures += 1
            print(f"  reading the batch failed ({failures} in a row): {type(exc).__name__}: {exc}")
            if failures >= MAX_POLL_FAILURES:
                raise
            await asyncio.sleep(poll)
            continue
        failures = 0
        status = batch.get("status")
        elapsed = time.monotonic() - since
        if status != last:
            print(f"  {elapsed / 60:6.1f} min  {status}  {batch.get('request_counts')}")
            last = status
        if status in TERMINAL:
            return batch, elapsed
        if elapsed > max_wait:
            raise TimeoutError(f"the batch was still {status} after {max_wait / 3600:.1f}h")
        await asyncio.sleep(poll)


async def file_text(client: httpx.AsyncClient, file_id: str) -> str:
    response = await client.get(f"/files/{file_id}/content", timeout=120.0)
    refuse_unless_ok(response, f"download {file_id}")
    return response.text


def read_lines(text: str, by_id: dict[str, Answer], banned: dict[str, set[str]]) -> Any:
    """Score every output- or error-file line onto its answer; return the first line's shape."""
    first_shape = None
    for raw in text.splitlines():
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
        except ValueError:
            print("  a line did not decode as JSON")
            continue
        if not isinstance(line, dict):
            print(f"  a line decoded as {type(line).__name__}, not an object")
            continue
        if first_shape is None:
            first_shape = shape(line)
        answer = by_id.get(str(line.get("custom_id")))
        if answer is None:
            print(f"  a line carried an unknown custom_id: {line.get('custom_id')!r}")
            continue
        response = line.get("response") or {}
        error = line.get("error")
        if error:
            code = error.get("code") if isinstance(error, dict) else error
            answer.parsed = False
            answer.error = f"the line carried an error ({code})"
        elif response.get("status_code") != 200:
            answer.parsed = False
            answer.error = f"the line answered {response.get('status_code')}"
        else:
            answer.error = None
            score(answer, response.get("body"), banned[answer.label])
    return first_shape


async def delete_and_confirm(client: httpx.AsyncClient, files: dict[str, str]) -> bool:
    """DELETE each file, then GET it expecting 404. True only if every file is gone."""
    gone = True
    for file_id, role in files.items():
        try:
            deleted = await client.delete(f"/files/{file_id}", timeout=60.0)
            after = await client.get(f"/files/{file_id}", timeout=60.0)
        except httpx.HTTPError as exc:
            print(f"  {role:<6} {file_id}  delete raised {type(exc).__name__} — LEFT IN PLACE")
            gone = False
            continue
        flag = deleted_flag(deleted)
        ok = deleted.is_success and flag is True and after.status_code == 404
        gone = gone and ok
        print(
            f"  {role:<6} {file_id}  DELETE {deleted.status_code} deleted={flag}"
            f"  then GET {after.status_code}  {'ok' if ok else 'NOT CONFIRMED GONE'}"
        )
    return gone


def deleted_flag(response: httpx.Response) -> object:
    """The `deleted` field of a DELETE's answer, or `None` when it carries none."""
    if not response.is_success:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("deleted") if isinstance(body, dict) else None


def files_of(batch: dict[str, Any]) -> dict[str, str]:
    """File id -> role, for the files a batch has written so far."""
    roles = (("output_file_id", "output"), ("error_file_id", "error"))
    return {batch[key]: role for key, role in roles if batch.get(key)}


async def cancel_and_collect(
    client: httpx.AsyncClient, batch_id: str, poll: float
) -> dict[str, str]:
    """Cancel a batch the run is abandoning, and return the files the cancel wrote.

    A cancel moves finished requests to the output file and the rest to the error
    file, so a run that stopped without watching it to `cancelled` would leave
    both behind undeleted.
    """
    print(f"\nthe run ended before batch {batch_id} did — cancelling it")
    try:
        cancelled = await client.post(f"/batches/{batch_id}/cancel", timeout=60.0)
        print(f"  cancel answered {cancelled.status_code}")
        batch, _ = await wait_for(
            client, batch_id, min(poll, 15.0), CANCEL_WAIT_SECONDS, time.monotonic()
        )
    except (httpx.HTTPError, RuntimeError, ValueError, TimeoutError) as exc:
        print(f"  {type(exc).__name__}: {exc}")
        print(f"  files batch {batch_id} writes after this are NOT deleted: check it by hand")
        return {}
    return files_of(batch)


def verdict(batch: list[Answer], sync: list[Answer], labels: list[str]) -> tuple[str, list[str]]:
    reasons: list[str] = []
    unparsed = [a for a in batch if not a.parsed]
    if unparsed:
        reasons.append(f"{len(unparsed)} of {len(batch)} batch answers did not parse")
    inconclusive = False
    too_far = False
    for label in labels:
        batch_usable = [a.usable for a in batch if a.label == label and a.parsed]
        sync_usable = [a.usable for a in sync if a.label == label and a.parsed]
        if not sync_usable:
            inconclusive = True
            reasons.append(f"{label}: no synchronous answer parsed, nothing to compare against")
            continue
        sync_median = statistics.median(sync_usable)
        batch_median = statistics.median(batch_usable) if batch_usable else 0
        shortfall = sync_median - batch_median
        mark = "ok" if shortfall <= MAX_MEDIAN_SHORTFALL else "TOO FAR BELOW"
        print(
            f"  {label:<12} median usable: batch {batch_median:>4}  sync {sync_median:>4}  {mark}"
        )
        if shortfall > MAX_MEDIAN_SHORTFALL:
            too_far = True
            reasons.append(f"{label}: batch median {shortfall} below synchronous")
    if unparsed or too_far:
        return "fail", reasons
    if inconclusive:
        return "inconclusive", reasons
    return "pass", reasons


def load_payloads(paths: list[str]) -> dict[str, str]:
    """Label -> the payload's canonical bytes, as the dry run printed them."""
    payloads: dict[str, str] = {}
    for path in paths:
        label = Path(path).stem
        if label in payloads:
            raise SystemExit(f"two payloads share the label {label!r}; rename one file")
        # The dry run prints `payload.json + "\n"`; the hash and the pass use the
        # bytes without that newline, so strip exactly the whitespace around them.
        payloads[label] = Path(path).read_text(encoding="utf-8").strip()
    return payloads


async def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--model", required=True, help="the id RECOMMENDATION_MODEL names in prod")
    parser.add_argument("--payload", action="append", required=True, help="a --dry-run payload")
    parser.add_argument("--runs", type=int, default=3, help="requests per payload, each side")
    parser.add_argument("--concurrency", type=int, default=3, help="synchronous calls in flight")
    parser.add_argument("--poll-seconds", type=float, default=30.0)
    parser.add_argument("--max-wait-hours", type=float, default=25.0)
    parser.add_argument("--expiry-seconds", type=int, default=2 * 24 * 3600)
    args = parser.parse_args()
    if not args.model.strip():
        parser.error("--model is empty: was $RECOMMENDATION_MODEL expanded by the host shell?")
    if not MIN_EXPIRY_SECONDS <= args.expiry_seconds <= MAX_EXPIRY_SECONDS:
        parser.error(f"--expiry-seconds must be {MIN_EXPIRY_SECONDS} to {MAX_EXPIRY_SECONDS}")

    key = get_settings().deepinfra_api_key
    if not key:
        print("DEEPINFRA_API_KEY must be set", file=sys.stderr)
        return 1

    payloads = load_payloads(args.payload)
    labels = list(payloads)
    banned = {label: named_in(json.loads(text)) for label, text in payloads.items()}
    bodies = {label: _to_wire(args.model, build_prompt(text)) for label, text in payloads.items()}
    for label in labels:
        print(f"  payload {label:<12} {len(banned[label]):>4} titles named")

    batch_answers = [
        Answer("batch", label, run) for label in labels for run in range(1, args.runs + 1)
    ]
    sync_answers = [
        Answer("sync", label, run) for label in labels for run in range(1, args.runs + 1)
    ]
    by_id = {a.custom_id: a for a in batch_answers}
    for answer in batch_answers:
        answer.error = "no line for this request in the output or error file"
    jsonl = "".join(
        json.dumps(
            {
                "custom_id": a.custom_id,
                "method": "POST",
                "url": CHAT_ENDPOINT,
                "body": bodies[a.label],
            },
            ensure_ascii=False,
        )
        + "\n"
        for a in batch_answers
    ).encode("utf-8")

    files: dict[str, str] = {}
    batch_id: str | None = None
    batch: dict[str, Any] = {}
    finished = False
    line_shape: Any = None
    deleted_ok = False
    waited = 0.0
    async with httpx.AsyncClient(
        base_url=base_url_for(DEEPINFRA), headers={"Authorization": f"Bearer {key}"}
    ) as client:
        try:
            files[await upload(client, jsonl, args.expiry_seconds)] = "input"
            batch_id = await create_batch(client, next(iter(files)), args.expiry_seconds)
            submitted = time.monotonic()
            print(f"\nbatch {batch_id} submitted: {len(batch_answers)} requests")

            print(f"\n--- {len(sync_answers)} synchronous requests, while the batch runs ---")
            semaphore = asyncio.Semaphore(args.concurrency)
            await asyncio.gather(
                *(
                    sync_call(client, bodies[a.label], a, banned[a.label], semaphore)
                    for a in sync_answers
                )
            )
            for answer in sync_answers:
                print(answer.line())

            print("\n--- waiting for the batch ---")
            batch, waited = await wait_for(
                client, batch_id, args.poll_seconds, args.max_wait_hours * 3600, submitted
            )
            finished = True
            files.update(files_of(batch))
            for file_id, role in files.items():
                if role != "input":
                    found = read_lines(await file_text(client, file_id), by_id, banned)
                    if role == "output" and found is not None:
                        line_shape = found
        finally:
            if batch_id is not None and not finished:
                files.update(await cancel_and_collect(client, batch_id, args.poll_seconds))
            print("\n--- deleting the provider's files ---")
            deleted_ok = await delete_and_confirm(client, files)

    print("\n--- batch answers ---")
    for answer in batch_answers:
        print(answer.line())

    print("\n--- timing, shape, usage ---")
    print(f"  submit to {batch.get('status')}: {waited / 60:.1f} min by the clock")
    created, done = batch.get("created_at"), batch.get("completed_at")
    if isinstance(created, int) and isinstance(done, int):
        print(f"  created_at to completed_at: {(done - created) / 60:.1f} min by the provider")
    print(f"  request_counts: {batch.get('request_counts')}")
    print(f"  batch usage: {json.dumps(batch.get('usage'))}")
    for side, answers in (("batch", batch_answers), ("sync", sync_answers)):
        tokens_in = sum(a.tokens_in for a in answers)
        tokens_out = sum(a.tokens_out for a in answers)
        print(f"  {side:<5} tokens summed over answers: {tokens_in} in / {tokens_out} out")
    print(f"  output line shape: {json.dumps(line_shape)}")
    print(f"  files deleted and confirmed gone: {'yes' if deleted_ok else 'NO'}")

    print("\n--- verdict ---")
    result, reasons = verdict(batch_answers, sync_answers, labels)
    for reason in reasons:
        print(f"  {reason}")
    print(f"verdict: {result}")
    return {"pass": 0, "fail": 1}.get(result, 2)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
