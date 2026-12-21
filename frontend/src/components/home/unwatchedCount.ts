type UnwatchedInput = { aired_episode_count: number; watched_episode_count: number };

/** Aired regular episodes the user has not watched: the gap the progress bar
 * shows. Floored at 0 because the watched count can include an episode with a
 * missing or future air date (CONTEXT.md: Unwatched count). */
export function unwatchedCount(entry: UnwatchedInput): number {
  return Math.max(0, entry.aired_episode_count - entry.watched_episode_count);
}

/** Shows with nothing left sink to the bottom in both directions. Returns 0 on
 * a tie so the caller's title tiebreak decides. */
export function compareUnwatched(a: UnwatchedInput, b: UnwatchedInput, desc: boolean): number {
  const av = unwatchedCount(a);
  const bv = unwatchedCount(b);
  if (av === 0 && bv === 0) return 0;
  if (av === 0) return 1;
  if (bv === 0) return -1;
  return desc ? bv - av : av - bv;
}
