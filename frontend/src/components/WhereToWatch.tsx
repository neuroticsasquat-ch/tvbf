import { useShowWatchProviders } from "@/api/shows";

/** The show page's "Where to watch" section (NEU-1061).
 *
 * Three states, decided by the API's answer and nothing else:
 *
 * - **Streaming providers:** the heading, one logo per provider (its name is
 *   the image's alt text and tooltip, and is shown as text only when the
 *   provider has no logo), the TMDB link, the credit.
 * - **Purchasable only:** the heading, "Available to buy or rent." with the
 *   TMDB link, the credit. Buy and rent stores are never listed — the same
 *   four would sit on nearly every show.
 * - **Neither:** nothing at all. So too while the request is pending or has
 *   failed, on `SimilarShows`'s rule: a heading must not appear and then
 *   disappear.
 *
 * **The JustWatch credit is part of this component, not of the page, so the
 * section cannot render without it.** TMDB's terms require it on each media
 * item, in addition to TMDB's own footer credit, and name revoked API access as
 * the penalty (spec §7). The logo is bundled at `/justwatch-logo.svg`, never
 * hot-linked. Any new surface that shows a provider needs its own credit.
 *
 * Providers are not links: TMDB provides no deep links and asks that apps link
 * to its watch page instead, which "All options on TMDB" does.
 */
export function WhereToWatch({ showId }: { showId: number }) {
  const { data } = useShowWatchProviders(showId);
  if (!data) return null;
  const { providers, purchasable, link } = data;
  if (providers.length === 0 && !purchasable) return null;

  return (
    <section aria-labelledby="where-to-watch-heading" className="space-y-2">
      <h2 id="where-to-watch-heading" className="text-base font-semibold">
        Where to watch
      </h2>

      {providers.length > 0 ? (
        <ul className="flex flex-wrap items-center gap-2">
          {providers.map((provider) => (
            <li key={provider.id} className="flex items-center text-sm">
              {provider.image_medium ? (
                <img
                  src={provider.image_medium}
                  alt={provider.name}
                  title={provider.name}
                  width={40}
                  height={40}
                  loading="lazy"
                  className="size-10 rounded-md"
                />
              ) : (
                <span>{provider.name}</span>
              )}
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-sm">Available to buy or rent.</p>
      )}

      {link ? (
        <p className="text-sm">
          <a
            href={link}
            target="_blank"
            rel="noopener noreferrer"
            className="underline underline-offset-4 hover:text-foreground"
          >
            All options on TMDB
          </a>
        </p>
      ) : null}

      <p className="flex items-center gap-2 text-xs text-muted-foreground">
        <span>Streaming data by</span>
        <a href="https://www.justwatch.com" target="_blank" rel="noopener noreferrer">
          <img
            src="/justwatch-logo.svg"
            alt="JustWatch"
            width={80}
            height={12}
            className="h-3 w-auto"
          />
        </a>
      </p>
    </section>
  );
}
