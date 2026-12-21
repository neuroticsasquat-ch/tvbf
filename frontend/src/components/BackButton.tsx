import { matchPath, useLocation, useNavigate } from "react-router";
import { ChevronLeft } from "lucide-react";

/** The five primary tabs, plus `/login`, the signed-out root. Everything else
 * is somewhere a user navigated *into*, and so has a way back out. */
const TOP_LEVEL = new Set(["/", "/upcoming", "/discover", "/my-shows", "/friends", "/login"]);

function isTopLevel(pathname: string): boolean {
  return TOP_LEVEL.has(pathname.replace(/\/+$/, "") || "/");
}

/** Whether the entry before this one is ours. React Router keeps each entry's
 * position in `history.state.idx`, which survives a reload; `history.length`
 * cannot answer this, because it also counts forward and off-site entries. */
function hasAppHistory(): boolean {
  const idx = (window.history.state as { idx?: number } | null)?.idx;
  return typeof idx === "number" && idx > 0;
}

/** Where back goes when the app was opened on this page, from a notification
 * or a shared link, and there is nothing to go back to. */
function parentOf(pathname: string): string {
  const episodes = matchPath("/shows/:id/episodes", pathname);
  if (episodes) return `/shows/${episodes.params.id}`;
  if (matchPath("/users/:userId", pathname)) return "/friends";
  return "/";
}

interface Props {
  ref?: React.Ref<HTMLButtonElement>;
  /** Runs instead of navigating, while something covers the page. */
  onBack?: () => void;
}

/** The header's back control, on every page below the top level. An installed
 * PWA has no browser toolbar, so without it the only way back is a swipe.
 *
 * It goes back through *history*, the same place the swipe goes; the "up"
 * links on the season and episode pages stay what they are. */
export function BackButton({ ref, onBack }: Props) {
  const { pathname } = useLocation();
  const navigate = useNavigate();

  if (isTopLevel(pathname)) return null;

  function goBack() {
    if (onBack) onBack();
    else if (hasAppHistory()) navigate(-1);
    // `replace`, so the page being left does not become the new "back".
    else navigate(parentOf(pathname), { replace: true });
  }

  return (
    <button
      ref={ref}
      type="button"
      onClick={goBack}
      aria-label="Back"
      className="-ml-2 -mr-2 inline-flex h-9 w-9 shrink-0 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground"
    >
      <ChevronLeft className="h-6 w-6" aria-hidden />
    </button>
  );
}
