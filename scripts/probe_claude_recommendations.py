"""Does a Claude model answer the weekly recommendation prompt as well as the production model?

NEU-3016, the benchmark that opens NEU-3015's story. tvbf has no Anthropic
adapter (NEU-1098 left it out of the port), and this probe needs none: it calls
DeepInfra with the body `llm/client._to_wire` builds and Claude through the
official `anthropic` SDK, a dev dependency only.

## What it sends

The payloads of the three accounts NEU-2409 measured — the owner's, the largest
library and a small one — each `--runs` times (3), synchronously, to four arms:
the production model on DeepInfra (`--model`) and `claude-haiku-5-5`,
`claude-sonnet-5-5` and `claude-opus-5-5`. That is 36 calls, all in one run, so
every arm answers the same bytes on the same day.

**The DeepInfra request** is the pass's own: `build_prompt` then `_to_wire`,
JSON mode and `max_tokens` included.

**The Claude request** carries the same two texts unchanged: `system` is
`prompt.INSTRUCTION` and the user message is the payload's bytes. Claude has no
`response_format` JSON mode, so `output_config.format` carries a JSON schema of
§7's output contract (`OUTPUT_SCHEMA`). `max_tokens` is the production 8,192,
because Claude's thinking counts against it exactly as DeepSeek's reasoning does
(NEU-2542). Thinking is adaptive and `output_config.effort` is `medium` on all
three models, both set explicitly because the models' defaults differ. **No
refusal fallback is set**: a fallback would answer with another model and the
benchmark would score the wrong one, so a refusal is recorded as an answer that
did not parse. Every call is one try (`max_retries=0`): one try is the sample.

Both arms wait `--timeout` (600 s) rather than the client's 150 s, so a slow
model's latency is measured instead of cut off. The 150 s is applied by the
pass rule below.

## How it scores

Every answer goes through the pass's own read-back: `client._parse_object`,
then `answer.read_response` against the local catalog with that account's
never-recommend set. Per answer it records:

* whether it **parsed**, and whether it was **cut off** at `max_tokens`
  (`finish_reason='length'` on DeepInfra, `stop_reason='max_tokens'` on Claude);
* **stored**: the rows the pass would write — resolved, past the never-recommend
  filter and duplicate removal — and whether the pass would believe the answer
  (`Attempt.believable`; an unbelievable one is asked again in production);
* **usable**: NEU-2409's measure, distinct returned titles absent from the
  payload under a loose fold, so the result compares with earlier probes;
* **unresolved** and **recovered** titles, and the excluded and duplicate counts;
* latency, input tokens, output tokens (thinking included) and the cost at list
  price, synchronous and batch.

An answer that did not parse stores 0 rows.

## The pass rule, fixed before any run

A Claude candidate **passes** when every one of its answers parses and none is
cut off, its slowest call is under `MAX_SECONDS` (150 s, the client's timeout),
and for each payload its worst run stores no fewer rows than the production
model's worst run on that payload. The verdict is printed per candidate.

Passing is the first stage only. `.claude/docs/patterns-recommendations.md`
requires a human read for any model change, because the best-complying model
once gave the worst answers (NEU-1180): `--show-answers <label>` prints that
payload's stored rows — show name and reason — for the production model and
every candidate that passed, and the owner picks among them.

## Payloads and answers never leave the machine except to the providers

Without `--show-answers` the script prints no title and no reason: only counts,
timings, token usage and error *kinds* (never a provider's error text, which can
quote the request). It writes nothing to disk. Its own log lines name titles
(`answer.resolve_all` logs drops at INFO), so the `tvbf` loggers are held at
WARNING. A payload is a user's complete watch history; delete the payload files
once the run ends, and never commit them or the answers.

## Running it

Against a local database refreshed from production with both schemas, so the
catalog is whole and the accounts exist: `task db:refresh:both`. Compile the
payloads and run the probe against the **same database state, with no refresh
in between**, because the never-recommend set is read from the database at run
time and must match the payload. Set `RECOMMENDATION_MODEL`, `DEEPINFRA_API_KEY`
and `ANTHROPIC_API_KEY` in `.env`, then `task restart`.

    docker compose exec -T tvbf-backend sh -c \\
        'python -m tvbf.jobs.weekly_recommendations --dry-run --user <uuid> > /tmp/owner.json'
    # ... and /tmp/largest.json, /tmp/small.json, each with its own account

    docker compose exec tvbf-backend sh -c \\
        'python scripts/probe_claude_recommendations.py --model "$RECOMMENDATION_MODEL" \\
            --payload /tmp/owner.json:<uuid> --payload /tmp/largest.json:<uuid> \\
            --payload /tmp/small.json:<uuid>'

    # For the human read, add  --show-answers owner  to that same run.

    docker compose exec -T tvbf-backend rm /tmp/owner.json /tmp/largest.json /tmp/small.json

Each `--payload` is `<path>:<user uuid>`, and the file's stem is its label. A
payload without a user id, or with an id no local account has, is refused before
any call is made. The single quotes matter: `$RECOMMENDATION_MODEL` is the
container's, from `.env`, not the host shell's. An empty `--model` is refused.

**Give `--show-answers owner` on the one run** rather than on a second one: no
answer is kept between runs, so a second run would repeat all 36 calls, double the
spend, and put the human read on a different sample from the verdict.

Pass `--production-price IN,OUT` (dollars per million tokens, from DeepInfra's
model page) to price the production arm; without it that arm's cost prints as
`n/a`.

Expected spend: under $3. The probe spends no rate budget, on
`probe_deepinfra_batch.py`'s argument: at most `--concurrency` (3) calls are in
flight, each taking seconds to minutes, far under the 5/s
`DEEPINFRA_RATE_LIMIT_REQUESTS` ceiling.

## Where the verdict goes

A dated paragraph in `.claude/docs/patterns-recommendations.md`. **Record "the
production model", never its id**: this repository is public, and
`probe_deepinfra_capacity.py` keeps the running id out of it for that reason.
This script never prints the id either.
"""

import argparse
import asyncio
import json
import logging
import os
import statistics
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import anthropic
import httpx
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.app.models import User
from tvbf.catalog.models import Show
from tvbf.config import get_settings
from tvbf.db import SessionLocal
from tvbf.llm.api_payloads import ChatCompletion
from tvbf.llm.client import _message_content, _parse_object, _to_wire
from tvbf.llm.registry import DEEPINFRA, base_url_for
from tvbf.llm.retry import DEFAULT_RETRY_POLICY
from tvbf.llm.types import LLMResponse, LLMResponseInvalid, Prompt
from tvbf.recommendations.answer import Attempt, read_response
from tvbf.recommendations.exclusion import load_show_ids_never_to_recommend
from tvbf.recommendations.prompt import INSTRUCTION, build_prompt, parse_suggestions

PRODUCTION = "production"
"""The DeepInfra arm's label. Its model id is never printed (see the docstring)."""

CLAUDE_MODELS = ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5")

EFFORT = "medium"
"""Set explicitly: the three models' defaults differ. An effort sweep is out of scope."""

MAX_TOKENS = Prompt(system="", user="").max_tokens
"""The production ceiling, 8,192 (NEU-2542), read from `Prompt` rather than restated."""

MAX_SECONDS = DEFAULT_RETRY_POLICY.timeout
"""The pass rule's latency bar: the client's own timeout (150 s), which NEU-1180's
model could not answer inside."""

CLAUDE_PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}
"""List price in dollars per million tokens, input and output, as recorded on
2026-12-12. Haiku 5.5's applies to prompts up to 100K tokens, which every payload
is far under. Check Anthropic's pricing page before writing a figure up."""

CLAUDE_BATCH_DISCOUNT = 0.5
"""A Message Batch is half price on every token."""

SHORT_PROMPT_TOKENS = 100_000
"""The prompt length `CLAUDE_PRICES` holds up to: Haiku 5.5 costs more past it."""

DEEPINFRA_BATCH_DISCOUNT = 0.2
"""A DeepInfra batch is 20% off (`probe_deepinfra_batch.py`)."""

WEEKS_PER_YEAR = 52
"""One call per user per week: the weekly pass."""

GROUPS = ("liked", "not_liked", "interested", "exclude")

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "recommendations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "release_year": {"type": "integer"},
                    "reason": {"type": "string"},
                },
                "required": ["title", "release_year", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["recommendations"],
    "additionalProperties": False,
}
"""§7's output contract, the shape `INSTRUCTION` asks for and `parse_suggestions` reads."""


@dataclass
class Payload:
    label: str
    user_id: UUID
    text: str
    named: set[str]
    excluded_show_ids: frozenset[int]


@dataclass
class Answer:
    """One call's outcome. Holds the model's answer in memory for scoring only."""

    arm: str
    label: str
    run: int
    response: LLMResponse | None = None
    cut_off: bool = False
    seconds: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    error: str | None = None
    attempt: Attempt | None = None
    usable: int = 0
    names: list[str] = field(default_factory=list)
    """The stored rows' show names, filled only for `--show-answers`."""

    @property
    def parsed(self) -> bool:
        return self.attempt is not None

    @property
    def stored(self) -> int:
        return len(self.attempt.rows) if self.attempt is not None else 0


def fold(title: str) -> str:
    """`probe_deepinfra_capacity.fold`, restated: scripts are not a package.

    Loose title equality for the usable count only, deliberately not
    `sql_fold.folded` — this count is NEU-2409's measure, and changing the fold
    would make it incomparable with the earlier probes'.
    """
    stripped = unicodedata.normalize("NFKD", str(title).casefold())
    return "".join(c for c in stripped if c.isalnum())


def named_in(payload: dict[str, Any]) -> set[str]:
    """Every title the payload names, folded — `probe_deepinfra_capacity.named_in`."""
    return {fold(row[0]) for group in GROUPS for row in payload.get(group, [])}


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


def parse_price(value: str) -> tuple[float, float]:
    try:
        price_in, price_out = (float(part) for part in value.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not IN,OUT dollars per MTok") from None
    return price_in, price_out


async def load_payloads(db: AsyncSession, args: list[tuple[Path, UUID]]) -> list[Payload]:
    """Read every payload and its account's never-recommend set, or refuse before any call."""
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
        payloads.append(
            Payload(
                label=label,
                user_id=user_id,
                text=text,
                named=named_in(json.loads(text)),
                excluded_show_ids=await load_show_ids_never_to_recommend(db, user_id=user_id),
            )
        )
    return payloads


async def ask_production(
    client: httpx.AsyncClient, model: str, payload: Payload, answer: Answer, timeout: float
) -> None:
    """One DeepInfra call with the pass's own body. No retry: one try is the sample."""
    started = time.monotonic()
    try:
        response = await client.post(
            "/chat/completions", json=_to_wire(model, build_prompt(payload.text)), timeout=timeout
        )
        response.raise_for_status()
        body = response.json()
    except httpx.HTTPStatusError as exc:
        answer.error = f"HTTP {exc.response.status_code}"
        return
    except httpx.HTTPError as exc:
        answer.error = type(exc).__name__
        return
    except ValueError:
        answer.error = "the body did not decode as JSON"
        return
    finally:
        answer.seconds = time.monotonic() - started
    try:
        completion = ChatCompletion.model_validate(body)
    except ValidationError:
        answer.error = "the body is not a chat-completions envelope"
        return
    if completion.usage is not None:
        answer.tokens_in = completion.usage.prompt_tokens
        answer.tokens_out = completion.usage.completion_tokens
    if completion.choices:
        answer.cut_off = completion.choices[0].finish_reason == "length"
    try:
        text = _message_content(completion)
        answer.response = LLMResponse(
            parsed=_parse_object(text),
            text=text,
            input_tokens=answer.tokens_in,
            output_tokens=answer.tokens_out,
        )
    except LLMResponseInvalid as exc:
        # The messages name a key list, a type or a decoder position — never content.
        answer.error = str(exc)


async def ask_claude(
    client: anthropic.AsyncAnthropic, model: str, payload: Payload, answer: Answer, timeout: float
) -> None:
    """One Claude call: the same instruction and bytes, the contract as a JSON schema."""
    started = time.monotonic()
    try:
        message = await client.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            system=INSTRUCTION,
            messages=[{"role": "user", "content": payload.text}],
            thinking={"type": "adaptive"},
            output_config={
                "effort": EFFORT,
                "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
            },
            timeout=timeout,
        )
    except anthropic.APIStatusError as exc:
        # The status and the error type only: the message can quote the request.
        answer.error = f"HTTP {exc.status_code} ({type(exc).__name__})"
        return
    except anthropic.APIConnectionError as exc:
        answer.error = type(exc).__name__
        return
    finally:
        answer.seconds = time.monotonic() - started
    answer.tokens_in = message.usage.input_tokens
    answer.tokens_out = message.usage.output_tokens
    answer.cut_off = message.stop_reason == "max_tokens"
    if message.stop_reason == "refusal":
        category = message.stop_details.category if message.stop_details else None
        answer.error = f"refused ({category})"
        return
    text = next((block.text for block in message.content if block.type == "text"), "")
    if not text:
        answer.error = f"the response carried no text (stop_reason={message.stop_reason!r})"
        return
    try:
        answer.response = LLMResponse(
            parsed=_parse_object(text),
            text=text,
            input_tokens=answer.tokens_in,
            output_tokens=answer.tokens_out,
        )
    except LLMResponseInvalid as exc:
        answer.error = str(exc)


async def score(db: AsyncSession, answer: Answer, payload: Payload, show_names: bool) -> None:
    """Read one answer back exactly as the pass would, against the local catalog."""
    if answer.response is None:
        return
    try:
        answer.attempt = await read_response(
            db, answer.response, excluded_show_ids=payload.excluded_show_ids
        )
    except LLMResponseInvalid:
        # Not `str(exc)`: `parse_suggestions` names the object's keys, which in
        # JSON mode the model chose and could be titles.
        answer.error = "the object is not the output contract"
        return
    suggestions, _ = parse_suggestions(answer.response.parsed)
    answer.usable = len({fold(s.title) for s in suggestions} - payload.named)
    if show_names:
        ids = [row.show_id for row in answer.attempt.rows]
        result = await db.execute(select(Show.id, Show.name).where(Show.id.in_(ids)))
        names = {show_id: name for show_id, name in result.all()}
        answer.names = [names.get(show_id, f"<show {show_id}>") for show_id in ids]


def cost(arm: str, tokens_in: int, tokens_out: int, production_price: Any) -> tuple[float, float]:
    """Synchronous and batch dollars for one call, or NaN when the arm is unpriced."""
    if arm == PRODUCTION:
        if production_price is None:
            return float("nan"), float("nan")
        (price_in, price_out), discount = production_price, DEEPINFRA_BATCH_DISCOUNT
    else:
        (price_in, price_out), discount = CLAUDE_PRICES[arm], CLAUDE_BATCH_DISCOUNT
    sync = (tokens_in * price_in + tokens_out * price_out) / 1_000_000
    return sync, sync * (1 - discount)


def money(value: float) -> str:
    return "n/a" if value != value else f"${value:.4f}"


def line(answer: Answer, production_price: Any) -> str:
    head = f"  {answer.label:<12} #{answer.run}  {answer.seconds:6.1f}s"
    tokens = f"tokens={answer.tokens_in}/{answer.tokens_out}"
    sync, batch = cost(answer.arm, answer.tokens_in, answer.tokens_out, production_price)
    priced = f"cost={money(sync)} sync / {money(batch)} batch"
    if answer.attempt is None:
        cut = "  CUT OFF" if answer.cut_off else ""
        return f"{head}  NOT PARSED{cut}  ({answer.error})  {tokens}  {priced}"
    a = answer.attempt
    return (
        f"{head}  parsed{'  CUT OFF' if answer.cut_off else ''}"
        f"  stored={answer.stored:>2}{'' if a.believable else ' (UNBELIEVABLE)'}"
        f"  usable={answer.usable:>2}  named={a.named:>2}  unresolved={len(a.unresolved)}"
        f"  recovered={a.recovered}  excluded={a.excluded}  duplicates={a.duplicates}"
        f"  dropped={len(a.dropped)}  {tokens}  {priced}"
    )


def verdict(arm: str, answers: list[Answer], labels: list[str]) -> tuple[bool, list[str]]:
    """The pass rule, as the docstring fixes it."""
    mine = [a for a in answers if a.arm == arm]
    reasons: list[str] = []
    unparsed = [a for a in mine if not a.parsed]
    if unparsed:
        reasons.append(f"{len(unparsed)} of {len(mine)} answers did not parse")
    cut = [a for a in mine if a.cut_off]
    if cut:
        reasons.append(f"{len(cut)} of {len(mine)} answers were cut off at max_tokens")
    slowest = max((a.seconds for a in mine), default=0.0)
    if slowest >= MAX_SECONDS:
        reasons.append(f"slowest call {slowest:.1f}s, not under {MAX_SECONDS:.0f}s")
    for label in labels:
        worst = min((a.stored for a in mine if a.label == label), default=0)
        bar = min(
            (a.stored for a in answers if a.arm == PRODUCTION and a.label == label), default=0
        )
        if worst < bar:
            reasons.append(f"{label}: worst run stored {worst}, production's worst {bar}")
    return not reasons, reasons


def unreliable_bars(answers: list[Answer], labels: list[str]) -> list[str]:
    """Payloads whose production bar is an answer that did not parse, so it stores 0.

    The rule still applies as written, but a bar of 0 passes every candidate on
    that payload: such a run is worth repeating rather than recording.
    """
    return [
        label
        for label in labels
        if any(a.arm == PRODUCTION and a.label == label and not a.parsed for a in answers)
    ]


def summary(arm: str, answers: list[Answer], production_price: Any) -> None:
    mine = [a for a in answers if a.arm == arm]
    if not mine:
        return
    for label in sorted({a.label for a in mine}):
        runs = [a for a in mine if a.label == label]
        parsed = sum(a.parsed for a in runs)
        cut = sum(a.cut_off for a in runs)
        print(f"  {label:<12} parsed {parsed} of {len(runs)}, cut off {cut} of {len(runs)}")
    seconds = [a.seconds for a in mine]
    tokens_in = statistics.mean(a.tokens_in for a in mine)
    tokens_out = statistics.mean(a.tokens_out for a in mine)
    sync, batch = cost(arm, round(tokens_in), round(tokens_out), production_price)
    if arm in CLAUDE_PRICES and max(a.tokens_in for a in mine) > SHORT_PROMPT_TOKENS:
        print(f"  a prompt ran over {SHORT_PROMPT_TOKENS} tokens: the list price above is low")
    print(
        f"  latency median {statistics.median(seconds):.1f}s, max {max(seconds):.1f}s;"
        f"  mean tokens {tokens_in:.0f} in / {tokens_out:.0f} out per call"
    )
    print(
        f"  mean cost per call {money(sync)} sync / {money(batch)} batch;"
        f"  per user per year {money(sync * WEEKS_PER_YEAR)} sync"
        f" / {money(batch * WEEKS_PER_YEAR)} batch"
    )


async def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--model", required=True, help="the id RECOMMENDATION_MODEL names in prod")
    parser.add_argument(
        "--payload",
        action="append",
        required=True,
        type=parse_payload_arg,
        help="a --dry-run payload and its account: <path>:<user uuid>",
    )
    parser.add_argument("--runs", type=int, default=3, help="calls per arm per payload")
    parser.add_argument("--concurrency", type=int, default=3, help="calls in flight")
    parser.add_argument("--timeout", type=float, default=600.0, help="seconds each call may take")
    parser.add_argument(
        "--production-price",
        type=parse_price,
        help="IN,OUT dollars per million tokens for the production model",
    )
    parser.add_argument(
        "--show-answers",
        metavar="LABEL",
        help="print this payload's stored rows for production and every passing candidate",
    )
    args = parser.parse_args()
    if not args.model.strip():
        parser.error("--model is empty: was $RECOMMENDATION_MODEL expanded by the host shell?")
    labels = [path.stem for path, _ in args.payload]
    if args.show_answers is not None and args.show_answers not in labels:
        parser.error(f"--show-answers {args.show_answers!r} names no payload ({', '.join(labels)})")

    deepinfra_key = get_settings().deepinfra_api_key
    if not deepinfra_key:
        print("DEEPINFRA_API_KEY must be set", file=sys.stderr)
        return 1
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY must be set (in .env, then `task restart`)", file=sys.stderr)
        return 1

    # `answer.resolve_all` logs every dropped and recovered title at INFO. Held at
    # WARNING so that, without --show-answers, nothing a user watched is printed.
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("tvbf").setLevel(logging.WARNING)

    async with SessionLocal() as db:
        payloads = await load_payloads(db, args.payload)
    by_label = {p.label: p for p in payloads}
    for p in payloads:
        print(
            f"  payload {p.label:<12} {len(p.named):>4} titles named,"
            f" {len(p.excluded_show_ids):>4} shows never to recommend"
        )

    arms = (PRODUCTION, *CLAUDE_MODELS)
    # Interleaved so every arm's calls spread across the same stretch of time.
    answers = [
        Answer(arm, p.label, run)
        for run in range(1, args.runs + 1)
        for p in payloads
        for arm in arms
    ]
    print(f"\n--- {len(answers)} calls, at most {args.concurrency} in flight ---")
    semaphore = asyncio.Semaphore(args.concurrency)

    async with (
        httpx.AsyncClient(
            base_url=base_url_for(DEEPINFRA), headers={"Authorization": f"Bearer {deepinfra_key}"}
        ) as deepinfra,
        anthropic.AsyncAnthropic(max_retries=0) as claude,
    ):

        async def ask(answer: Answer) -> None:
            payload = by_label[answer.label]
            async with semaphore:
                try:
                    if answer.arm == PRODUCTION:
                        await ask_production(deepinfra, args.model, payload, answer, args.timeout)
                    else:
                        await ask_claude(claude, answer.arm, payload, answer, args.timeout)
                except Exception as exc:  # one call must not lose the whole paid run
                    # The type only: a message could quote the request.
                    answer.error = f"raised {type(exc).__name__}"

        await asyncio.gather(*(ask(a) for a in answers))

    # Scored after every call returns, on one session: resolution reads the
    # catalog, and one AsyncSession must not serve concurrent queries.
    async with SessionLocal() as db:
        for answer in answers:
            show = args.show_answers == answer.label
            await score(db, answer, by_label[answer.label], show)

    for arm in arms:
        print(f"\n--- {'the production model' if arm == PRODUCTION else arm} ---")
        for answer in sorted((a for a in answers if a.arm == arm), key=lambda a: (a.label, a.run)):
            print(line(answer, args.production_price))
        summary(arm, answers, args.production_price)

    print(f"\n--- verdict (pass rule: all parse, none cut off, slowest < {MAX_SECONDS:.0f}s,")
    print("    each payload's worst run stores no fewer rows than production's worst) ---")
    passed: list[str] = []
    for arm in CLAUDE_MODELS:
        ok, reasons = verdict(arm, answers, labels)
        print(f"  {arm:<18} {'PASS' if ok else 'FAIL'}")
        for reason in reasons:
            print(f"      {reason}")
        if ok:
            passed.append(arm)
    for label in unreliable_bars(answers, labels):
        print(
            f"  WARNING {label}: a production answer did not parse, so its bar is 0 rows"
            " and passes every candidate. Rerun the whole probe before recording this."
        )
    print(
        "  An answer that did not parse fails its candidate whatever the cause, a 429 or"
        " 529 included: read the NOT PARSED reasons above before recording a FAIL."
    )

    if args.show_answers is not None:
        print(f"\n--- answers for {args.show_answers}: stored rows, in rank order ---")
        for arm in (PRODUCTION, *passed):
            for answer in (a for a in answers if a.arm == arm and a.label == args.show_answers):
                name = "the production model" if arm == PRODUCTION else arm
                print(f"\n  {name}, run {answer.run}:")
                if answer.attempt is None:
                    print(f"    not parsed ({answer.error})")
                    continue
                for rank, (show, row) in enumerate(
                    zip(answer.names, answer.attempt.rows, strict=True), start=1
                ):
                    print(f"    {rank:>2}. {show} — {row.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
