import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { apiFetch } from "./client";
import type { ApiError } from "./client";
import { hasAired } from "@/lib/aired";
import { offerPushNudge } from "@/lib/pushNudge";
import { localToday } from "./today";
import type {
  AuthedUser,
  BulkSeasonResult,
  EpisodeOut,
  EpisodeRating,
  EpisodeWatchOut,
  FeedPage,
  MyShowEntry,
  MyShowsSort,
  PopularWithFriends,
  PreferencesPatch,
  RecommendationReason,
  RecommendationsResponse,
  SeasonProgress,
  ShowDetail,
  ShowListPage,
  ShowRating,
  UpcomingEntry,
  UpcomingSeasonEntry,
  UpcomingShowEntry,
  UpcomingSort,
  WatchedEntry,
  WatchNextEntry,
} from "./types";

const FIVE_MINUTES = 5 * 60 * 1000;

export function fetchMyShows(opts: {
  sort: MyShowsSort;
  today: string;
  ratedOnly?: boolean;
}): Promise<MyShowEntry[]> {
  const params = new URLSearchParams({ sort: opts.sort, today: opts.today });
  if (opts.ratedOnly) params.set("rated_only", "true");
  return apiFetch<MyShowEntry[]>(`/me/shows?${params.toString()}`);
}

export function useMyShows(
  sort: MyShowsSort = "recent_activity",
  options: { ratedOnly?: boolean } = {},
) {
  const today = localToday();
  const ratedOnly = options.ratedOnly ?? false;
  return useQuery<MyShowEntry[]>({
    queryKey: ["my-shows", sort, today, ratedOnly],
    queryFn: () => fetchMyShows({ sort, today, ratedOnly }),
    staleTime: FIVE_MINUTES,
  });
}

export function fetchWatchNext(opts: { today: string }): Promise<WatchNextEntry[]> {
  return apiFetch<WatchNextEntry[]>(`/me/watch-next?today=${opts.today}`);
}

export function useWatchNext() {
  const today = localToday();
  return useQuery<WatchNextEntry[]>({
    queryKey: ["watch-next", today],
    queryFn: () => fetchWatchNext({ today }),
  });
}

export function fetchUpcoming(opts: {
  sort: UpcomingSort;
  today: string;
}): Promise<UpcomingEntry[]> {
  return apiFetch<UpcomingEntry[]>(`/me/upcoming?sort=${opts.sort}&today=${opts.today}`);
}

export function useUpcoming(sort: UpcomingSort = "airdate_asc") {
  const today = localToday();
  return useQuery<UpcomingEntry[]>({
    queryKey: ["upcoming", sort, today],
    queryFn: () => fetchUpcoming({ sort, today }),
  });
}

export function fetchUpcomingSeasons(opts: {
  sort: UpcomingSort;
  today: string;
}): Promise<UpcomingSeasonEntry[]> {
  return apiFetch<UpcomingSeasonEntry[]>(
    `/me/upcoming/seasons?sort=${opts.sort}&today=${opts.today}`,
  );
}

export function useUpcomingSeasons(sort: UpcomingSort = "airdate_asc", enabled = true) {
  const today = localToday();
  return useQuery<UpcomingSeasonEntry[]>({
    queryKey: ["upcoming-seasons", sort, today],
    queryFn: () => fetchUpcomingSeasons({ sort, today }),
    enabled,
  });
}

export function fetchUpcomingShows(opts: {
  sort: UpcomingSort;
  today: string;
}): Promise<UpcomingShowEntry[]> {
  return apiFetch<UpcomingShowEntry[]>(`/me/upcoming/shows?sort=${opts.sort}&today=${opts.today}`);
}

export function useUpcomingShows(sort: UpcomingSort = "airdate_asc", enabled = true) {
  const today = localToday();
  return useQuery<UpcomingShowEntry[]>({
    queryKey: ["upcoming-shows", sort, today],
    queryFn: () => fetchUpcomingShows({ sort, today }),
    enabled,
  });
}

/** Fetch the full watched-history list for the caller. Filtering and sorting
 * happen client-side (matches the Active tab pattern). The backend's `status`
 * and `sort` params still exist for API consumers but the UI ignores them. */
export function fetchMyWatched(): Promise<WatchedEntry[]> {
  return apiFetch<WatchedEntry[]>(`/me/watched`);
}

export function useMyWatched(enabled = true) {
  return useQuery<WatchedEntry[]>({
    queryKey: ["my-watched"],
    queryFn: fetchMyWatched,
    enabled,
  });
}

export function useSeasonProgress(showId: number, enabled = true) {
  return useQuery<SeasonProgress[]>({
    queryKey: ["season-progress", showId],
    queryFn: () => apiFetch<SeasonProgress[]>(`/me/shows/${showId}/seasons/progress`),
    enabled,
  });
}

export function useWatchedEpisodes(showId: number, enabled = true) {
  return useQuery<Set<number>>({
    queryKey: ["watched-episodes", showId],
    queryFn: async () => {
      const ids = await apiFetch<number[]>(`/me/shows/${showId}/episodes/watched`);
      return new Set(ids);
    },
    enabled,
  });
}

function invalidateAll(qc: ReturnType<typeof useQueryClient>) {
  qc.invalidateQueries({ queryKey: ["my-shows"] });
  qc.invalidateQueries({ queryKey: ["watch-next"] });
  qc.invalidateQueries({ queryKey: ["upcoming"] });
  qc.invalidateQueries({ queryKey: ["watched-episodes"] });
  qc.invalidateQueries({ queryKey: ["season-progress"] });
  // Friend engagement may include the caller in the future; keep honest.
  qc.invalidateQueries({ queryKey: ["friend-activity"] });
  // Every grid surface carries a per-user `in_my_shows` mark, so adding or
  // removing a show changes all five bodies (NEU-1057, NEU-1060, NEU-1186,
  // NEU-1500).
  // Invalidation is the mechanism, not `staleTime`: `staleTime: 0` alone only
  // refetches on mount, which would leave a Discover tab showing the
  // pre-toggle mark until it remounted — and `["shows"]` / `["show-similar"]`
  // keep a five-minute `staleTime`, so for those two it is the only mechanism
  // there is.
  qc.invalidateQueries({ queryKey: ["trending"] });
  qc.invalidateQueries({ queryKey: ["anticipated"] });
  qc.invalidateQueries({ queryKey: ["popular-with-friends"] });
  qc.invalidateQueries({ queryKey: ["shows"] });
  qc.invalidateQueries({ queryKey: ["show-similar"] });
  invalidateRecommendations(qc);
}

/** `GET /me/recommendations` suppresses any stored suggestion the viewer
 * already has a record for, and the suppression is a live join rather than a
 * stored flag (NEU-1175), so every mutation that creates or removes one of
 * project spec §8's four records changes this body in one direction or the
 * other: My Shows membership, a show rating, any episode watch, any episode
 * rating. NEU-1178 added a fifth that is not one of those four and need not
 * name a show the viewer has ever seen: a dismissal
 * (`useDismissRecommendation`).
 *
 * The client **never re-implements the suppression rule** — it is one
 * definition on the server (`recommendations/exclusion.py`), cited by the
 * NEU-1112 contract §4.1, and a client-side copy is a second expression of it
 * that drifts. All the client decides is *when to refetch*.
 *
 * Called from `invalidateAll` (which covers membership and every episode-watch
 * path) and by hand from the four mutations that do not route through it.
 */
function invalidateRecommendations(qc: ReturnType<typeof useQueryClient>) {
  qc.invalidateQueries({ queryKey: ["me-recommendations"] });
}

/** Flip `in_my_shows` on every cached browse page that holds this show
 * (NEU-1192 §3.3).
 *
 * Search is the first surface where a control sits **beside** the mark on a
 * result that stays on screen through the toggle, so the lag between the chip's
 * own optimistic state and the mark's became visible: the chip reads "✓ My
 * Shows" beside a poster still saying nothing, for a `PUT` plus a refetch of a
 * fifty-item page. Both signals confirming the add is also the stronger answer
 * to "does this read as a completed action rather than a no-op?".
 *
 * A page that does **not** hold the show is returned unchanged, so a toggle
 * does not break referential equality for every cached search page and
 * re-render grids nothing happened to.
 *
 * Scoped to `["shows"]` deliberately: `["trending"]`, `["anticipated"]` and
 * `["show-similar"]` carry the same mark and the same invalidate-on-settled
 * behaviour, and the lag is only *observable* where a control sits beside a
 * mark — which is search alone until those surfaces grow one.
 */
function setBrowseMembership(
  qc: ReturnType<typeof useQueryClient>,
  showId: number,
  inMyShows: boolean,
) {
  qc.setQueriesData<ShowListPage>({ queryKey: ["shows"] }, (prev) =>
    prev?.items.some((s) => s.id === showId)
      ? {
          ...prev,
          items: prev.items.map((s) => (s.id === showId ? { ...s, in_my_shows: inMyShows } : s)),
        }
      : prev,
  );
}

function placeholderMyShowEntry(showId: number): MyShowEntry {
  return {
    show: {
      id: showId,
      name: "",
      type: null,
      status: null,
      language: null,
      premiered: null,
      ended: null,
      image_medium: null,
      image_original: null,
      network: null,
      web_channel: null,
      genres: [],
      matched_aka: null,
      rating_average: null,
      my_rating: null,
    },
    watched_episode_count: 0,
    total_episode_count: 0,
    aired_episode_count: 0,
    upcoming_episode_count: 0,
    last_aired: null,
    last_watched_at: null,
    first_watched_at: null,
    next_episode: null,
    added_at: new Date().toISOString(),
    my_rating: null,
    hide_from_activity: false,
    muted: false,
  };
}

/** What an add names: the show, and its name for the post-add push nudge. */
export interface AddShowVariables {
  showId: number;
  showName: string;
}

export function useAddShow() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ showId }: AddShowVariables) =>
      apiFetch<void>(`/me/shows/${showId}`, { method: "PUT" }),
    onMutate: async ({ showId }: AddShowVariables) => {
      // Both keys are cancelled before either is patched, for the reason the
      // `["my-shows"]` cancel already existed: an in-flight search response
      // landing after the patch would write the pre-toggle body back and
      // reintroduce exactly the flicker being removed. A cancelled search fetch
      // is not lost — `invalidateAll` refetches it in `onSettled`.
      await qc.cancelQueries({ queryKey: ["my-shows"] });
      await qc.cancelQueries({ queryKey: ["shows"] });
      const snapshots = [
        ...qc.getQueriesData<MyShowEntry[]>({ queryKey: ["my-shows"] }),
        ...qc.getQueriesData<ShowListPage>({ queryKey: ["shows"] }),
      ];
      qc.setQueriesData<MyShowEntry[]>({ queryKey: ["my-shows"] }, (prev) => {
        if (!prev) return prev;
        if (prev.some((e) => e.show.id === showId)) return prev;
        return [placeholderMyShowEntry(showId), ...prev];
      });
      setBrowseMembership(qc, showId, true);
      return { snapshots };
    },
    onError: (_err, _vars, ctx) => {
      // Snapshot-and-restore rather than an inverse flip: that is the shape
      // this mutation already used for `["my-shows"]`, and an inverse flip
      // would be a second expression of the same guess.
      ctx?.snapshots.forEach(([key, data]) => qc.setQueryData(key, data));
    },
    // Every add surface gets the nudge from here rather than by threading a
    // prop through it (push-notifications project spec §6.4). The store decides
    // whether this browser should see it; nothing here asks for permission.
    onSuccess: (_data, { showName }) => offerPushNudge(showName),
    onSettled: () => invalidateAll(qc),
  });
}

export function useRemoveShow() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (showId: number) => apiFetch<void>(`/me/shows/${showId}`, { method: "DELETE" }),
    onMutate: async (showId: number) => {
      await qc.cancelQueries({ queryKey: ["my-shows"] });
      await qc.cancelQueries({ queryKey: ["shows"] });
      const snapshots = [
        ...qc.getQueriesData<MyShowEntry[]>({ queryKey: ["my-shows"] }),
        ...qc.getQueriesData<ShowListPage>({ queryKey: ["shows"] }),
      ];
      qc.setQueriesData<MyShowEntry[]>({ queryKey: ["my-shows"] }, (prev) =>
        prev?.filter((e) => e.show.id !== showId),
      );
      setBrowseMembership(qc, showId, false);
      return { snapshots };
    },
    onError: (_err, _showId, ctx) => {
      ctx?.snapshots.forEach(([key, data]) => qc.setQueryData(key, data));
    },
    onSettled: () => invalidateAll(qc),
  });
}

type WatchedKey = readonly ["watched-episodes", number];

function snapshotWatched(qc: ReturnType<typeof useQueryClient>, showId: number) {
  const key: WatchedKey = ["watched-episodes", showId];
  const prev = qc.getQueryData<Set<number>>(key);
  return { key, prev };
}

function applyWatchedUpdate(
  qc: ReturnType<typeof useQueryClient>,
  key: WatchedKey,
  prev: Set<number> | undefined,
  fn: (next: Set<number>) => void,
) {
  const next = new Set(prev ?? []);
  fn(next);
  qc.setQueryData(key, next);
}

export function useMarkEpisode() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: { episodeId: number; showId: number }) =>
      apiFetch<EpisodeWatchOut>(`/me/episodes/${vars.episodeId}/watched`, { method: "POST" }),
    onMutate: async (vars) => {
      await qc.cancelQueries({ queryKey: ["watched-episodes", vars.showId] });
      const snap = snapshotWatched(qc, vars.showId);
      applyWatchedUpdate(qc, snap.key, snap.prev, (s) => s.add(vars.episodeId));
      return snap;
    },
    onError: (_err, _vars, ctx) => {
      if (ctx) qc.setQueryData(ctx.key, ctx.prev);
    },
    onSettled: () => invalidateAll(qc),
  });
}

export function useUnmarkEpisode() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: { episodeId: number; showId: number }) =>
      apiFetch<void>(`/me/episodes/${vars.episodeId}/watched`, { method: "DELETE" }),
    onMutate: async (vars) => {
      await qc.cancelQueries({ queryKey: ["watched-episodes", vars.showId] });
      const snap = snapshotWatched(qc, vars.showId);
      applyWatchedUpdate(qc, snap.key, snap.prev, (s) => s.delete(vars.episodeId));
      return snap;
    },
    onError: (_err, _vars, ctx) => {
      if (ctx) qc.setQueryData(ctx.key, ctx.prev);
    },
    onSettled: () => invalidateAll(qc),
  });
}

function cachedSeasonEpisodes(
  qc: ReturnType<typeof useQueryClient>,
  showId: number,
  season: number,
): EpisodeOut[] {
  return qc.getQueryData<EpisodeOut[]>(["show-episodes", showId, season]) ?? [];
}

export function useMarkSeason() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: { showId: number; season: number }) =>
      apiFetch<BulkSeasonResult>(`/me/shows/${vars.showId}/season/${vars.season}/watched`, {
        method: "POST",
      }),
    onMutate: async (vars) => {
      await qc.cancelQueries({ queryKey: ["watched-episodes", vars.showId] });
      const snap = snapshotWatched(qc, vars.showId);
      // Aired episodes only, as the server marks them (NEU-3491).
      const aired = cachedSeasonEpisodes(qc, vars.showId, vars.season).filter((ep) => hasAired(ep));
      applyWatchedUpdate(qc, snap.key, snap.prev, (s) => aired.forEach((ep) => s.add(ep.id)));
      return snap;
    },
    onError: (_err, _vars, ctx) => {
      if (ctx) qc.setQueryData(ctx.key, ctx.prev);
    },
    onSettled: () => invalidateAll(qc),
  });
}

export function useUnmarkSeason() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: { showId: number; season: number }) =>
      apiFetch<void>(`/me/shows/${vars.showId}/season/${vars.season}/watched`, {
        method: "DELETE",
      }),
    onMutate: async (vars) => {
      await qc.cancelQueries({ queryKey: ["watched-episodes", vars.showId] });
      const snap = snapshotWatched(qc, vars.showId);
      const episodes = cachedSeasonEpisodes(qc, vars.showId, vars.season);
      applyWatchedUpdate(qc, snap.key, snap.prev, (s) => episodes.forEach((ep) => s.delete(ep.id)));
      return snap;
    },
    onError: (_err, _vars, ctx) => {
      if (ctx) qc.setQueryData(ctx.key, ctx.prev);
    },
    onSettled: () => invalidateAll(qc),
  });
}

export function useMarkShow() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (showId: number) =>
      apiFetch<BulkSeasonResult>(`/me/shows/${showId}/watched`, { method: "POST" }),
    onSettled: () => invalidateAll(qc),
  });
}

/** Bulk-clear the user's watch history for a show (deletes every
 * `user_episode_watch` row). Optimistically removes the row from any cached
 * `["my-watched"]` queries and invalidates dependent caches on success. */
export function useRemoveFromHistory() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: { showId: number }) =>
      apiFetch<void>(`/me/shows/${vars.showId}/watched`, { method: "DELETE" }),
    onMutate: async (vars) => {
      await qc.cancelQueries({ queryKey: ["my-watched"] });
      const snapshots = qc.getQueriesData<WatchedEntry[]>({
        queryKey: ["my-watched"],
      });
      qc.setQueriesData<WatchedEntry[]>({ queryKey: ["my-watched"] }, (cur) =>
        cur ? cur.filter((e) => e.show.id !== vars.showId) : cur,
      );
      return { snapshots };
    },
    onError: (_err, _vars, ctx) => {
      ctx?.snapshots.forEach(([key, data]) => qc.setQueryData(key, data));
      toast.error("Could not remove watch history.");
    },
    onSuccess: (_data, vars) => {
      qc.invalidateQueries({ queryKey: ["my-shows"] });
      qc.invalidateQueries({ queryKey: ["watch-next"] });
      qc.invalidateQueries({ queryKey: ["upcoming"] });
      qc.invalidateQueries({ queryKey: ["watched-episodes", vars.showId] });
      qc.invalidateQueries({ queryKey: ["season-progress", vars.showId] });
      invalidateRecommendations(qc);
    },
  });
}

export function useUnmarkShow() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (showId: number) =>
      apiFetch<void>(`/me/shows/${showId}/watched`, { method: "DELETE" }),
    onMutate: async (showId) => {
      await qc.cancelQueries({ queryKey: ["watched-episodes", showId] });
      const snap = snapshotWatched(qc, showId);
      applyWatchedUpdate(qc, snap.key, snap.prev, (s) => s.clear());
      return snap;
    },
    onError: (_err, _showId, ctx) => {
      if (ctx) qc.setQueryData(ctx.key, ctx.prev);
    },
    onSettled: () => invalidateAll(qc),
  });
}

/** PUT/DELETE the caller's rating for a show. Pass `null` to clear; otherwise a
 * half-step value in [0.5, 5]. Optimistically updates the cached `["show", id]`
 * detail; reverts on error; invalidates rating-related caches on settle. */
export function useShowRating(showId: number) {
  const qc = useQueryClient();
  return useMutation<ShowRating | void, Error, number | null, { prev: ShowDetail | undefined }>({
    mutationFn: (stars) => {
      if (stars === null) {
        return apiFetch<void>(`/me/shows/${showId}/rating`, { method: "DELETE" });
      }
      return apiFetch<ShowRating>(`/me/shows/${showId}/rating`, {
        method: "PUT",
        body: JSON.stringify({ stars }),
      });
    },
    onMutate: async (stars) => {
      await qc.cancelQueries({ queryKey: ["show", showId] });
      const prev = qc.getQueryData<ShowDetail>(["show", showId]);
      if (prev) {
        qc.setQueryData<ShowDetail>(["show", showId], { ...prev, my_rating: stars });
      }
      return { prev };
    },
    onError: (_err, _stars, ctx) => {
      if (ctx?.prev) qc.setQueryData(["show", showId], ctx.prev);
      toast.error("Could not save your rating.");
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["show", showId] });
      qc.invalidateQueries({ queryKey: ["my-shows"] });
      qc.invalidateQueries({ queryKey: ["shows"] });
      // `/shows/{id}/similar` carries `my_rating` since NEU-1186, so a rating
      // changes that body too — and a show is routinely similar to one the
      // viewer is rating, which is the case a browse-only invalidation misses.
      qc.invalidateQueries({ queryKey: ["show-similar"] });
      // `/me/friends/popular` fills `my_rating` too, and a show friends are
      // talking about is one the viewer is likely to be rating (NEU-1500).
      qc.invalidateQueries({ queryKey: ["popular-with-friends"] });
      invalidateRecommendations(qc);
    },
  });
}

/** PUT/DELETE the caller's rating for an episode. */
export function useEpisodeRating(episodeId: number) {
  const qc = useQueryClient();
  return useMutation<EpisodeRating | void, Error, number | null, { prev: EpisodeOut | undefined }>({
    mutationFn: (stars) => {
      if (stars === null) {
        return apiFetch<void>(`/me/episodes/${episodeId}/rating`, { method: "DELETE" });
      }
      return apiFetch<EpisodeRating>(`/me/episodes/${episodeId}/rating`, {
        method: "PUT",
        body: JSON.stringify({ stars }),
      });
    },
    onMutate: async (stars) => {
      await qc.cancelQueries({ queryKey: ["episode", episodeId] });
      const prev = qc.getQueryData<EpisodeOut>(["episode", episodeId]);
      if (prev) {
        qc.setQueryData<EpisodeOut>(["episode", episodeId], { ...prev, my_rating: stars });
      }
      return { prev };
    },
    onError: (_err, _stars, ctx) => {
      if (ctx?.prev) qc.setQueryData(["episode", episodeId], ctx.prev);
      toast.error("Could not save your rating.");
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["episode", episodeId] });
      const prev = qc.getQueryData<EpisodeOut>(["episode", episodeId]);
      const showId = prev?.show_id;
      if (showId !== undefined) {
        qc.invalidateQueries({ queryKey: ["show-episodes", showId] });
      }
      invalidateRecommendations(qc);
    },
  });
}

export function fetchFeed(cursor: string | null, limit = 20): Promise<FeedPage> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (cursor) params.set("cursor", cursor);
  return apiFetch<FeedPage>(`/me/feed?${params.toString()}`);
}

export function useFeed(limit = 20) {
  return useInfiniteQuery<FeedPage>({
    queryKey: ["me-feed", limit],
    queryFn: ({ pageParam }) => fetchFeed((pageParam as string | null) ?? null, limit),
    initialPageParam: null as string | null,
    getNextPageParam: (lastPage) => lastPage.next_cursor,
    staleTime: 0,
  });
}

/** The shows the viewer's friends have been active on lately, ranked by how
 * many of them (tvbf-backend/docs/specs/tvbf-popular-with-friends-project-spec.md
 * §5.2, §6.1).
 *
 * Lives here rather than in `friends.ts` because the path is `/me/...`: the
 * body is about the viewer's own friend graph. The list arrives ranked,
 * windowed and capped — this client never slices, filters or re-sorts it, and
 * branches on `connection_count` only (§7).
 *
 * `staleTime: 0` on `useTrending`'s reasoning: the route answers `no-store`
 * because `in_my_shows` and `my_rating` make the body per-user *and*
 * user-mutable. Invalidation from `invalidateAll` and `useShowRating` is what
 * keeps those marks fresh while the tab stays mounted.
 */
export function usePopularWithFriends() {
  return useQuery<PopularWithFriends>({
    queryKey: ["popular-with-friends"],
    queryFn: () => apiFetch<PopularWithFriends>("/me/friends/popular"),
    staleTime: 0,
  });
}

export function fetchRecommendations(): Promise<RecommendationsResponse> {
  return apiFetch<RecommendationsResponse>("/me/recommendations");
}

/** The newest succeeded batch of weekly recommendations, already capped and
 * filtered by the server.
 *
 * The client never slices and never filters this list: the server caps at 12
 * *after* applying the `adult` / `deleted_upstream_at` filters, so a client
 * re-slicing a pre-filtered list would show fewer than twelve the first time a
 * tombstone landed (NEU-1112 contract §4). It never re-sorts it either — the
 * array arrives in the model's rank order, the only ordering in the payload
 * that carries information.
 */
export function useRecommendations() {
  return useQuery<RecommendationsResponse>({
    // `staleTime: 0`, matching `useFeed`: the route answers `Cache-Control:
    // no-store` because it is per-user content the weekly pass replaces out
    // from under any cache (NEU-1112 contract §1).
    queryKey: ["me-recommendations"],
    queryFn: fetchRecommendations,
    staleTime: 0,
  });
}

/** `GET /me/recommendations/{show_id}` — whether this show is on the viewer's
 * Recommended for you grid, and the shows it is attributed to (NEU-3033).
 *
 * The key starts with `"me-recommendations"` on purpose: React Query
 * invalidates by prefix, so every mutation that already refreshes the grid
 * (the never-recommend convention in `frontend.md`) refreshes this too, and
 * adding the show to My Shows from its own page removes the line without a
 * reload. `staleTime: 0` for `useRecommendations`'s reason: `no-store`,
 * per-user, replaced weekly. */
export function useRecommendationReason(showId: number) {
  return useQuery<RecommendationReason>({
    queryKey: ["me-recommendations", "reason", showId],
    queryFn: () => apiFetch<RecommendationReason>(`/me/recommendations/${showId}`),
    staleTime: 0,
    enabled: Number.isFinite(showId) && showId > 0,
  });
}

/** `POST /me/recommendations/{show_id}/dismiss` — never recommend this show to
 * this viewer again (NEU-1178, NEU-1179).
 *
 * `apiFetch` needs nothing else here: it sets `X-CSRF-Token` on any non-GET,
 * sends no `Content-Type` when there is no body, and short-circuits the `204`
 * before it would try to parse one. The endpoint is idempotent
 * (`ON CONFLICT DO NOTHING`, `204` on every repeat), so the client fires
 * without checking whether the show is already dismissed.
 *
 * **It invalidates `["me-recommendations"]` and nothing else.** A dismissal
 * creates no My Shows row, no rating, no `activity_event` and no feed item
 * (NEU-1178 AC 9), so no other key's body changes — it is the fifth
 * never-recommend source and only that.
 *
 * **`onSuccess`, not `onSettled`** — the one mutation in this file that
 * refreshes this key that way. The others invalidate on settle because they
 * carry optimistic updates whose rollback still leaves the server
 * authoritative. This one has none, so a refetch after a failure would spend a
 * request to be told the same thing, and firing only on success is what makes
 * "a failed request leaves the card in place" structural rather than
 * incidental.
 *
 * The toast is the whole of the failure feedback: there is no optimistic
 * override to visibly revert, so without it a genuinely broken endpoint reads
 * as a button that does nothing at all. It is not the page-level error a
 * background browsing surface must not show.
 */
export function useDismissRecommendation() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (showId: number) =>
      apiFetch<void>(`/me/recommendations/${showId}/dismiss`, { method: "POST" }),
    onSuccess: () => invalidateRecommendations(qc),
    onError: () => {
      toast.error("Could not remove that recommendation.");
    },
  });
}

export function patchPreferences(opts: PreferencesPatch): Promise<AuthedUser> {
  return apiFetch<AuthedUser>("/me/preferences", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(opts),
  });
}

export function useUpdatePreferences() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: patchPreferences,
    onMutate: async (vars) => {
      await qc.cancelQueries({ queryKey: ["me"] });
      const prev = qc.getQueryData<AuthedUser | null>(["me"]);
      if (prev) qc.setQueryData<AuthedUser | null>(["me"], { ...prev, ...vars });
      return { prev };
    },
    // Restore only the keys this call patched: Privacy and the notification
    // switches are separate mutations, and restoring the whole snapshot would
    // undo whichever of them landed in between.
    onError: (_e, vars, ctx) => {
      const prev = ctx?.prev;
      if (prev) {
        const restored = Object.fromEntries(
          Object.keys(vars).map((k) => [k, prev[k as keyof PreferencesPatch]]),
        );
        qc.setQueryData<AuthedUser | null>(["me"], (cur) => (cur ? { ...cur, ...restored } : cur));
      }
      toast.error("Could not update preferences.");
    },
    onSuccess: (data) => {
      qc.setQueryData<AuthedUser | null>(["me"], data);
    },
  });
}

export function patchHideFromActivity(showId: number, value: boolean): Promise<void> {
  return apiFetch<void>(`/me/shows/${showId}/hide-from-activity`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ hide_from_activity: value }),
  });
}

export function useToggleHideFromActivity(showId: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (value: boolean) => patchHideFromActivity(showId, value),
    onMutate: async (value) => {
      await qc.cancelQueries({ queryKey: ["my-shows"] });
      const snapshots = qc.getQueriesData<MyShowEntry[]>({ queryKey: ["my-shows"] });
      qc.setQueriesData<MyShowEntry[]>({ queryKey: ["my-shows"] }, (prev) =>
        prev?.map((e) => (e.show.id === showId ? { ...e, hide_from_activity: value } : e)),
      );
      return { snapshots };
    },
    onError: (_e, _v, ctx) => {
      ctx?.snapshots.forEach(([key, data]) => qc.setQueryData(key, data));
      toast.error("Could not update show privacy.");
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["my-shows"] });
    },
  });
}

/** Mute or unmute push notifications for one show in My Shows (NEU-1495,
 * push project spec §6.5) — the same shape as `useToggleHideFromActivity`, the
 * other per-row flag on `app.user_show_watch`: optimistic on `["my-shows"]`,
 * snapshot-and-restore on failure, refetch on settle.
 *
 * **It does not invalidate `["me-recommendations"]`.** A mute is not a
 * never-recommend source — `recommendations/exclusion.py` does not read it —
 * so the recommendations payload cannot change, and a refetch would spend a
 * request to be told the same thing. */
export function useMuteShow(showId: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (muted: boolean) =>
      apiFetch<void>(`/me/shows/${showId}/mute`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ muted }),
      }),
    onMutate: async (muted) => {
      await qc.cancelQueries({ queryKey: ["my-shows"] });
      const snapshots = qc.getQueriesData<MyShowEntry[]>({ queryKey: ["my-shows"] });
      qc.setQueriesData<MyShowEntry[]>({ queryKey: ["my-shows"] }, (prev) =>
        prev?.map((e) => (e.show.id === showId ? { ...e, muted } : e)),
      );
      return { snapshots };
    },
    onError: (_e, _v, ctx) => {
      ctx?.snapshots.forEach(([key, data]) => qc.setQueryData(key, data));
      toast.error("Could not update notifications for this show.");
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["my-shows"] });
    },
  });
}

export type FeedbackInput = { subject: string; body: string };

export function useSubmitFeedback() {
  return useMutation<void, ApiError, FeedbackInput>({
    mutationFn: (input) =>
      apiFetch<void>("/me/feedback", {
        method: "POST",
        body: JSON.stringify(input),
      }),
  });
}
