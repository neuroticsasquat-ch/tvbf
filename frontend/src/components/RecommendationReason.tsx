import { Fragment } from "react";
import { ThumbsUp } from "lucide-react";
import { Link } from "react-router";
import { useRecommendationReason } from "@/api/me";
import { anchorList } from "@/lib/anchorList";

/** The show page's "Recommended for you" block (NEU-3033).
 *
 * Rendered only for a show on the viewer's Recommended for you grid: the
 * server answers `recommended: false` for everything else, including ranks
 * past the twelve, and this renders nothing then. Nothing renders while the
 * request is pending or has failed either, so the block appears late rather
 * than flashing and disappearing.
 *
 * A bold "Recommended for you" header with a thumbs-up, then, when the
 * recommendation has stored anchors, a "Because you liked X, Y and Z" line
 * under it. "Because you liked" is true because the server stores only shows
 * the viewer rated 3.5 or more, or watched at least half of (spec D3, D4). A
 * recommendation with no anchors, which includes every set written before
 * NEU-3033, shows the header alone. */
export function RecommendationReason({ showId }: { showId: number }) {
  const { data } = useRecommendationReason(showId);
  if (!data?.recommended) return null;

  return (
    <div className="space-y-0.5 text-sm" data-recommendation-reason>
      <p className="flex items-center gap-1.5 font-semibold">
        <ThumbsUp className="size-4" aria-hidden />
        Recommended for you
      </p>
      {data.because.length > 0 ? (
        <p className="text-muted-foreground" data-recommendation-because>
          Because you liked{" "}
          {anchorList(data.because).map(({ item, separator }) => (
            <Fragment key={item.id}>
              {separator}
              <Link
                to={`/shows/${item.id}`}
                className="font-medium text-foreground hover:underline"
              >
                {item.name}
              </Link>
            </Fragment>
          ))}
        </p>
      ) : null}
    </div>
  );
}
