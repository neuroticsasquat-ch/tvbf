"""Reading one user's answer, and the gate before the question: shared by both callers.

The weekly pass (`jobs/weekly_recommendations.py`) asks the model in real time;
the batch's collect (`recommendations/cohort.py`, NEU-2562) reads the same
answer out of a file a day later. **One path for both** is what makes a batch
change when and at what price the model answers, never what becomes of the
answer: the believability rule, resolution, the two filters and the set write
are these functions, called by both (spec §3, B15). Moved here from the job
module with no change of behaviour, so the pass's own tests pin this too.

Four things live here:

- `gate`, the first half of a user's turn: compile the payload, skip an
  unchanged user, write an `insufficient_history` set for one below the floor.
  Submit sends exactly the users it lets through, in the same order of checks.
- `read_response`, an answer in and an `Attempt` out: §7's parser, then
  resolution against a never-recommend set the caller supplies.
- `write_answer`, an attempt in and one `write_set` out, with the two summary
  log lines.
- `record_failure`, the best-effort `failed` set for a turn that raised.
"""

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.app.models import (
    SET_STATUS_FAILED,
    SET_STATUS_INSUFFICIENT_HISTORY,
    SET_STATUS_NO_MATCHES,
    SET_STATUS_SUCCEEDED,
    UserRecommendationSet,
)
from tvbf.app.repos import recommendation_repo
from tvbf.db import SessionLocal
from tvbf.llm.types import LLMResponse
from tvbf.recommendations import anchors, resolution
from tvbf.recommendations.payload import (
    GENERATION_FLOOR,
    LIKED_WEIGHT,
    PROMPT_VERSION,
    TastePayload,
    build_payload,
)
from tvbf.recommendations.prompt import (
    Suggestion,
    describe_dropped,
    parse_suggestions,
    quoted_candidate,
)

log = logging.getLogger(__name__)

TOLERATED_FAILURE_FRACTION = Fraction(1, 5)
"""Up to this share of the users a run called for may fail and it still exits 0.

Both callers' rule (NEU-2546, NEU-2565): the synchronous pass over the users it
called for, and collect over the cohort a batch held, once that cohort is
finished. A fraction rather than a float so "exactly a fifth" is exactly a
fifth: 3 of 15 is tolerated and 4 of 15 is not, with no rounding deciding the
edge. Moved here from `jobs/weekly_recommendations.py`, which re-exports it.
"""

UNCHANGED = "unchanged"
"""`gate`'s verdict for a user whose payload hashes as their current set's does.

Not a set status: nothing is written for them, which is the point.
"""

UNBELIEVABLE_UNRESOLVED_FRACTION = 0.5
"""Above this share of named titles resolving to nothing, ask once more.

**A response can satisfy §7 structurally and still be unusable.** On 2026-08-17
a production run stored 5 of 25 because the model wrote its reasoning into
`title` (`prompt.INSTRUCTION` records the answer verbatim); every entry carried a
title, a year and a reason, so `parse_suggestions` dropped none of them and the
existing retry never fired. What the failure actually looks like is titles that
match nothing — which is why the threshold is measured on *resolution* and not on
the parse.

Half is far above anything observed: NEU-1107's recorded fixtures put unresolved
at 1 of 25 on a clean profile **and** on a deliberately obscure international one
where the AKA tier does the work, and the production run above resolved 4 of 25
the following day at 1 of 25. So this cannot fire on a user whose taste the
catalog genuinely covers badly — it takes a majority of titles failing, which is
a property of the answer rather than of the account.

**Its motivating incident is now handled a layer earlier** (NEU-1173): a title
carrying a comparison is read back out of its quotes by
`prompt.quoted_candidate`, so a recovered title counts as resolved and this
threshold no longer sees that shape. What it still stands in front of is the
answer that names shows which genuinely are not there — a hallucinating model, or
a catalog that lost its spine. Retiring it on the strength of the recovery would
be retiring the guard for a case the recovery does not cover.
"""

IGNORED_EXCLUSION_FRACTION = 0.9
"""Above this share of named titles being ones the user may never be recommended, ask again.

**A second way to answer nothing while satisfying every structural rule**, and
the one that actually happened next: on 2026-08-17 at 16:00 UTC, the run
following the title fix returned 25 clean bare titles of which **25 of 25** were
already in the payload it had been given. Everything resolved, so the unresolved
rule above saw a perfect answer; everything was then dropped by §8's filter, and
the user was recorded `no_matches` while last week's set stayed up.

The threshold is deliberately far higher than the unresolved one. Some overlap is
not disobedience: resolution is fold-exact with a ±1 year window, so a
model-authored title can legitimately land on a *different* show the user
happens to have. A large library makes that more likely, which is exactly why
NEU-1109's first version kept exclusions out of the believability question
altogether. Nine tenths is not that — it is the instruction having been ignored
wholesale, which one more call can fix and which no amount of library size
explains.

A heavy dismisser cannot realistically drift into it either, which is why
NEU-1178 added no sixth counter and no second threshold: 23 of 25 named titles
being ones this person has excluded is the instruction ignored wholesale
whichever of the five sources excluded them, and if a dismissal-heavy account
ever does trip it, one more call is the right response.
"""

MIN_JUDGED_SUGGESTIONS = 4
"""Below this many named titles, a fraction is noise and the answer stands.

Two suggestions of which one resolves is 50%, and it is also a completely
ordinary answer to a small catalog. The judgement needs a denominator before it
means anything, and a short answer is `RECOMMENDATION_COUNT`'s problem rather
than this one's.
"""


@dataclass(frozen=True, slots=True)
class Attempt:
    """One answer from the model, read all the way through to resolved rows.

    Resolution is part of an attempt rather than something the caller does
    afterwards, because `believable` is a question about the answer that only
    resolution can settle — see the pass's `_ask`.
    """

    response: LLMResponse
    rows: list[recommendation_repo.NewRecommendation]
    unresolved: list[str]
    dropped: list[Any]
    named: int
    """How many suggestions §7's parser accepted, before any of them resolved."""
    excluded: int
    """Named titles that resolved onto a show this person must not be recommended.

    The never-recommend set, not My Shows: §8's four record sources plus a
    dismissal (NEU-1178). A dismissed show is put in the payload's `exclude`
    group and named to the model exactly like the other four, so a model naming
    one is the same disobedience this counter was built for and needs no
    threshold of its own.

    Counted rather than only logged because it is the second thing that can make
    an answer unbelievable — see `IGNORED_EXCLUSION_FRACTION`. Kept apart from
    `duplicates` because two titles naming one show is the model repeating
    itself, not the model ignoring the exclusion rule.
    """
    duplicates: int
    """Named titles that resolved onto a show an earlier one already named."""
    recovered: int
    """Named titles that resolved only after the quoted segment was read out.

    Reported in the per-user summary rather than judged: recovered titles count
    as *resolved*, so they collapse `unresolved` and
    `UNBELIEVABLE_UNRESOLVED_FRACTION` stops firing on this failure mode. That is
    intended — the retry exists to obtain a usable answer and recovery makes the
    answer usable — and no threshold replaces it. A "most titles needed recovery,
    ask again" rule is worse than it looks: `_ask` keeps whichever attempt
    produced more rows, so a recovery-heavy first attempt usually produces *more*
    rows than a compliant retry of 25, and the rule would reliably spend a call
    and then discard its result. `app.user_recommendation.recovered_from` is what
    restores the observability, by query rather than by tripwire.
    """
    anchors_offered: int = 0
    """`because` titles the model offered on the rows that were stored (NEU-3033)."""
    anchors_kept: int = 0
    """Of those, how many survived `anchors` and were stored. Never judged."""

    @property
    def resolved(self) -> int:
        """Named titles that found a show — including ones later filtered out.

        Not `len(self.rows)`: the exclusion and duplicate filters are the model
        echoing the library back, which is a different complaint from a title
        that matches nothing, and folding them together would let a user with a
        large library trip the retry every week.
        """
        return self.named - len(self.unresolved)

    @property
    def believable(self) -> bool:
        """Whether the answer is worth believing, on both counts.

        Two independent ways to fail, both settled only after resolution: most of
        what was named could not be found, or most of it was the user's own
        library handed back. A short answer is judged on neither — see
        `MIN_JUDGED_SUGGESTIONS`.
        """
        if self.named < MIN_JUDGED_SUGGESTIONS:
            return True
        if len(self.unresolved) > UNBELIEVABLE_UNRESOLVED_FRACTION * self.named:
            return False
        return self.excluded <= IGNORED_EXCLUSION_FRACTION * self.named

    @property
    def complaint(self) -> str:
        """Why this answer is not believable, for the log that asks again."""
        if len(self.unresolved) > UNBELIEVABLE_UNRESOLVED_FRACTION * self.named:
            return f"only {self.resolved} of {self.named} titles could be found"
        return (
            f"{self.excluded} of {self.named} titles were series this user must not be recommended"
        )


@dataclass(frozen=True, slots=True)
class Resolved:
    """What one answer's titles became: rows, and a reason for each one lost.

    The three losses are counted apart rather than summed because they are three
    different complaints about the model, and `Attempt.believable` acts on two of
    them differently — see `IGNORED_EXCLUSION_FRACTION`.
    """

    rows: list[recommendation_repo.NewRecommendation]
    unresolved: list[str]
    excluded: int
    duplicates: int
    recovered: int
    """Titles that resolved only after the quoted segment was read out of them."""
    anchors_offered: int = 0
    anchors_kept: int = 0


async def gate(db: AsyncSession, *, user_id: UUID, model: str) -> tuple[TastePayload, str | None]:
    """Compile one user's payload and decide whether the model is worth asking.

    Returns the payload with `None` when a call is needed, with `UNCHANGED` when
    the user's current set was built from these exact bytes, or with
    `SET_STATUS_INSUFFICIENT_HISTORY` once that set has been written. Nothing
    here commits; the caller does, so the floor's set lands with the turn.
    """
    payload = await build_payload(db, user_id=user_id, model=model)

    current = await recommendation_repo.get_current_set(db, user_id=user_id)
    if current is not None and current.payload_hash == payload.hash:
        # §9.1: the payload *is* the model's entire input, so identical bytes
        # mean identical output. A user who changed nothing must not see their
        # recommendations churn week to week.
        log.info("user %s is unchanged since their current set; skipping", user_id)
        return payload, UNCHANGED

    if not payload.meets_floor:
        weighted = LIKED_WEIGHT * payload.liked_count + payload.interested_count
        log.info(
            "user %s is below the generation floor ((%d x %d) + %d = %d, floor %d)",
            user_id,
            LIKED_WEIGHT,
            payload.liked_count,
            payload.interested_count,
            weighted,
            GENERATION_FLOOR,
        )
        await recommendation_repo.write_set(
            db,
            user_id=user_id,
            status=SET_STATUS_INSUFFICIENT_HISTORY,
            payload_hash=payload.hash,
            prompt_version=PROMPT_VERSION,
            model=model,
            compiled_payload=json.loads(payload.json),
        )
        return payload, SET_STATUS_INSUFFICIENT_HISTORY

    return payload, None


async def read_response(
    db: AsyncSession,
    response: LLMResponse,
    *,
    excluded_show_ids: frozenset[int],
    anchor_candidates: anchors.AnchorCandidates,
) -> Attempt:
    """One answer, read through §7's parser and then through resolution.

    `anchor_candidates` is supplied the way `excluded_show_ids` is: the payload's
    on the synchronous side, loaded afresh at collect (NEU-3033).

    Raises `LLMResponseInvalid` when the body is not the output contract, as
    `parse_suggestions` does: a caller with a retry spends it on that.
    """
    suggestions, dropped = parse_suggestions(response.parsed)
    resolution_result = await resolve_all(
        db,
        suggestions,
        excluded_show_ids=excluded_show_ids,
        anchor_candidates=anchor_candidates,
    )
    return Attempt(
        response=response,
        rows=resolution_result.rows,
        unresolved=resolution_result.unresolved,
        dropped=dropped,
        named=len(suggestions),
        excluded=resolution_result.excluded,
        duplicates=resolution_result.duplicates,
        recovered=resolution_result.recovered,
        anchors_offered=resolution_result.anchors_offered,
        anchors_kept=resolution_result.anchors_kept,
    )


async def resolve_all(
    db: AsyncSession,
    suggestions: Sequence[Suggestion],
    *,
    excluded_show_ids: frozenset[int],
    anchor_candidates: anchors.AnchorCandidates,
) -> Resolved:
    """Resolved rows in the model's own order, and what each lost title cost.

    Two filters ride along, and both are the caller's rather than
    `resolution.resolve`'s (see that module):

    **The exclusions.** Never recommend a show the user already has a record
    for. `excluded_show_ids` is that set: the synchronous pass passes the one the
    payload was built from, so no second query is needed, and collect passes the
    set as it is at collect (B11). The prompt states the rule too, and this is
    the half that guarantees it (§8).

    **The duplicates.** Two model-authored titles can resolve to one show, and
    `uq_user_recommendation_set_rank` would not catch it — a set holding the same
    show twice is two cards of the same thing in a grid of twelve.

    One repair rides along too, and it is the caller's for the same reason
    (NEU-1173): a title the model dressed with a comparison resolves to nothing
    as written, so `prompt.quoted_candidate` reads the recommendation back out of
    its quotes and it goes through the identical `resolve` with the identical
    year. **Only after the title as written has failed** — a show whose real name
    carries quotes matches itself above and never reaches it — and a recovered
    row then passes both filters above exactly as any other row does.

    Each row carries its anchors (NEU-3033): the suggestion's `because` titles
    matched against `anchor_candidates`, folded in one query for the whole
    answer. Anchors never decide whether a row is kept.
    """
    matched_anchors = await anchors.match_each(
        db, [suggestion.because for suggestion in suggestions], anchor_candidates
    )
    anchors_offered = 0
    anchors_kept = 0
    rows: list[recommendation_repo.NewRecommendation] = []
    unresolved: list[str] = []
    excluded = 0
    duplicates = 0
    recovered = 0
    seen: set[int] = set()
    for suggestion, offered_anchors in zip(suggestions, matched_anchors, strict=True):
        resolved = await resolution.resolve(
            db, title=suggestion.title, year=suggestion.release_year
        )
        recovered_from: str | None = None
        if resolved is None:
            # Only now, and never as a preprocessing step: a show whose real name
            # carries quotes resolves as itself above, and the fallback is not
            # reached.
            candidate = quoted_candidate(suggestion.title)
            if candidate is not None:
                resolved = await resolution.resolve(
                    db, title=candidate, year=suggestion.release_year
                )
            if resolved is None:
                unresolved.append(unresolved_label(suggestion, candidate))
                continue
            recovered += 1
            recovered_from = suggestion.title
            log.info("recovered %r as %r — show %d", suggestion.title, candidate, resolved.show_id)
        # Logged rather than dropped in silence: if the model starts echoing the
        # user's own library back, the set shrinks toward `no_matches` and these
        # are the only lines that would say why.
        if resolved.show_id in excluded_show_ids:
            log.info(
                "dropped %r — show %d must not be recommended to this user",
                suggestion.title,
                resolved.show_id,
            )
            excluded += 1
            continue
        if resolved.show_id in seen:
            log.info(
                "dropped %r — an earlier recommendation already named show %d",
                suggestion.title,
                resolved.show_id,
            )
            duplicates += 1
            continue
        seen.add(resolved.show_id)
        kept = anchors.keep(offered_anchors, recommended_show_id=resolved.show_id)
        anchors_offered += len(suggestion.because)
        anchors_kept += len(kept)
        rows.append(
            recommendation_repo.NewRecommendation(
                show_id=resolved.show_id,
                reason=suggestion.reason,
                matched_via=resolved.matched_via,
                recovered_from=recovered_from,
                anchors=kept,
            )
        )
    return Resolved(
        rows=rows,
        unresolved=unresolved,
        excluded=excluded,
        duplicates=duplicates,
        recovered=recovered,
        anchors_offered=anchors_offered,
        anchors_kept=anchors_kept,
    )


def unresolved_label(suggestion: Suggestion, candidate: str | None) -> str:
    """One entry in the "resolved to nothing" log line.

    The candidate is named when there was one, because without it three
    different situations produce an identical line — no quotes in the title at
    all, quotes whose contents matched nothing, and quotes whose contents matched
    a show whose year disagreed. Those are a catalog gap, a wrong extraction
    rule, and the model sending the *leading* show's year respectively; only the
    first is expected, and this log is the one window onto which is happening.
    """
    named = f"{suggestion.title} ({suggestion.release_year})"
    return named if candidate is None else f"{named} [tried: {candidate}]"


async def write_answer(
    db: AsyncSession,
    *,
    user_id: UUID,
    attempt: Attempt,
    payload_hash: str,
    compiled_payload: dict,
    prompt_version: str,
    model: str,
) -> UserRecommendationSet:
    """Write the set one read answer produced: `succeeded` if a row survived, else `no_matches`.

    The hash, the payload, the prompt version and the model are the caller's,
    because the two callers hold them in different places: the pass compiled
    them a moment ago, and collect reads them off the request and batch rows the
    answer was asked under. The token counts are the attempt's own response's.
    Nothing here commits.
    """
    response, rows = attempt.response, attempt.rows
    if attempt.dropped:
        # §7: a recommendation without a `release_year` is dropped, because the
        # year is the only disambiguator resolution has. Logged rather than
        # counted silently — it is preserved in `raw_response` either way.
        log.warning(
            "dropped %d of %d entries that were not the output contract: %s",
            len(attempt.dropped),
            attempt.named + len(attempt.dropped),
            describe_dropped(attempt.dropped),
        )

    if attempt.unresolved:
        # A resolution failure is useful signal, not a defect (§8): an unmatched
        # title is either a hallucination or a genuine catalog gap, and both
        # belong in the logs.
        log.info(
            "user %s: %d titles resolved to nothing: %s",
            user_id,
            len(attempt.unresolved),
            attempt.unresolved,
        )

    status = SET_STATUS_SUCCEEDED if rows else SET_STATUS_NO_MATCHES
    written = await recommendation_repo.write_set(
        db,
        user_id=user_id,
        status=status,
        payload_hash=payload_hash,
        prompt_version=prompt_version,
        model=model,
        compiled_payload=compiled_payload,
        raw_response=response.parsed,
        input_tokens=response.input_tokens,
        output_tokens=response.output_tokens,
        recommendations=rows,
    )
    if rows:
        # "of the named titles", not "of the stored rows": `recovered` is counted
        # before the exclusion and duplicate filters, because it measures the
        # model's compliance rather than the set. A recovered title that is then
        # dropped as one the user already has would otherwise make this line read
        # as though a stored row carried a `recovered_from` it does not.
        log.info(
            "user %s: %d of %d recommendations stored, %d of the named titles "
            "recovered from a dressed one, %d of %d offered anchors kept "
            "(%d input / %d output tokens)",
            user_id,
            len(rows),
            attempt.named,
            attempt.recovered,
            attempt.anchors_kept,
            attempt.anchors_offered,
            response.input_tokens,
            response.output_tokens,
        )
    else:
        # Spelled out because the status cannot: `no_matches` is written whenever
        # no row survived, and "we could not find them" and "every one was
        # already off limits" are different problems with different fixes.
        log.warning(
            "user %s: none of %d named titles became a row (%d unresolved, %d "
            "excluded, %d duplicated) — recorded as %s, so their current "
            "recommendations stand",
            user_id,
            attempt.named,
            len(attempt.unresolved),
            attempt.excluded,
            attempt.duplicates,
            SET_STATUS_NO_MATCHES,
        )
    return written


async def record_failure(user_id: UUID, model: str) -> None:
    """Write a `failed` set for a user whose turn raised, on its own session.

    Its own session because the one that raised is in an unknown state — a
    `SQLAlchemyError` leaves the transaction unusable, and the row recording the
    failure is the only place one user's failure is recorded at all once the
    pass tolerates some (`TOLERATED_FAILURE_FRACTION`). A payload
    is recompiled rather than threaded through: the failure may have happened
    *while* compiling it, and there is no set row without a `compiled_payload`
    and a `payload_hash`.

    Best-effort by construction. If this raises too, the caller's own log line is
    what is left, and that is the right trade against a job that dies while
    reporting that something else died.
    """
    async with SessionLocal() as db:
        payload = await build_payload(db, user_id=user_id, model=model)
        await recommendation_repo.write_set(
            db,
            user_id=user_id,
            status=SET_STATUS_FAILED,
            payload_hash=payload.hash,
            prompt_version=PROMPT_VERSION,
            model=model,
            compiled_payload=json.loads(payload.json),
        )
        await db.commit()
