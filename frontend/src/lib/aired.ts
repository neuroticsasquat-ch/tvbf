/** Whether an episode has aired: dated, and on or before today's **UTC** date.
 *
 * That is the server's rule for what a season or show mark covers (NEU-3491), so
 * the controls that judge a season "watched" ask the same question. It is not
 * `localToday`, which answers what the viewer's calendar says. */
export function hasAired(episode: { airdate: string | null }, now: Date = new Date()): boolean {
  return episode.airdate !== null && episode.airdate <= now.toISOString().slice(0, 10);
}
