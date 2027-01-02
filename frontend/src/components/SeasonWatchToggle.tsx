import { CheckCircle2, Circle } from "lucide-react";
import { useAuth } from "./AuthContext";
import { useMarkSeason, useUnmarkSeason, useWatchedEpisodes } from "@/api/me";
import { useShowEpisodes } from "@/api/shows";
import { Button } from "@/components/ui/button";
import { hasAired } from "@/lib/aired";

export function SeasonWatchToggle({ showId, season }: { showId: number; season: number }) {
  const { user } = useAuth();
  const { data: episodes } = useShowEpisodes(showId, season);
  const { data: watched } = useWatchedEpisodes(showId, !!user);
  const mark = useMarkSeason();
  const unmark = useUnmarkSeason();

  if (!user) return null;

  // Aired episodes only, which is what a season mark covers (NEU-3491): a season
  // still airing reads watched once everything out so far is ticked.
  const aired = episodes?.filter((ep) => hasAired(ep)) ?? [];
  const fullyWatched = aired.length > 0 && aired.every((ep) => watched?.has(ep.id));

  function onClick() {
    if (fullyWatched) unmark.mutate({ showId, season });
    else mark.mutate({ showId, season });
  }

  return (
    <Button
      type="button"
      variant={fullyWatched ? "outline" : "default"}
      size="sm"
      onClick={onClick}
      disabled={aired.length === 0}
      aria-pressed={fullyWatched}
      title={
        fullyWatched ? "Season fully watched — click to unmark" : "Click to mark season watched"
      }
      className={fullyWatched ? "text-emerald-700" : undefined}
    >
      {fullyWatched ? <CheckCircle2 aria-hidden /> : <Circle aria-hidden />}
      {fullyWatched ? "Season watched" : "Mark season watched"}
    </Button>
  );
}
