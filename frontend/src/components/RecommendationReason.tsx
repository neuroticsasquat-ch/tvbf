import { Fragment } from "react";
import { Link } from "react-router";
import { useRecommendationReason } from "@/api/me";
import { anchorList } from "@/lib/anchorList";

/** The show page's one line saying why a show was recommended (NEU-3033).
 *
 * Rendered only for a show on the viewer's Recommended for you grid: the
 * server answers `recommended: false` for everything else, including ranks
 * past the twelve, and this renders nothing then. Nothing renders while the
 * request is pending or has failed either, so the line appears late rather
 * than flashing and disappearing.
 *
 * "Because you liked" is true because the server stores only shows the viewer
 * rated 3.5 or more, or watched at least half of (spec D3, D4). A
 * recommendation with no stored anchors, which includes every set written
 * before NEU-3033, reads "Recommended for you". */
export function RecommendationReason({ showId }: { showId: number }) {
  const { data } = useRecommendationReason(showId);
  if (!data?.recommended) return null;

  return (
    <p className="text-sm text-muted-foreground" data-recommendation-reason>
      {data.because.length === 0 ? (
        "Recommended for you"
      ) : (
        <>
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
        </>
      )}
    </p>
  );
}
