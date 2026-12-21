import { describe, expect, it } from "vitest";
import type { MyShowEntry, ShowSummary, WatchedEntry } from "@/api/types";
import { compareLibraryEntries, type LibraryEntry } from "./librarySort";

function makeShow(name: string): ShowSummary {
  return {
    id: name.charCodeAt(0),
    name,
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
  };
}

function makeEntry(name: string, my_rating: number | null = null): MyShowEntry {
  return {
    show: makeShow(name),
    watched_episode_count: 0,
    total_episode_count: 0,
    aired_episode_count: 0,
    upcoming_episode_count: 0,
    last_aired: null,
    last_watched_at: null,
    first_watched_at: null,
    next_episode: null,
    added_at: "2026-01-01T00:00:00Z",
    my_rating,
  };
}

function sortBy(entries: LibraryEntry[], sort: "my_rating_desc" | "my_rating_asc"): string[] {
  return [...entries].sort((a, b) => compareLibraryEntries(a, b, sort)).map((e) => e.show.name);
}

describe("compareLibraryEntries — my_rating sort", () => {
  it("my_rating_desc sorts rated rows first, then by stars descending", () => {
    const entries = [
      makeEntry("Bravo", 3),
      makeEntry("Charlie", null),
      makeEntry("Alpha", 5),
      makeEntry("Delta", 4),
    ];
    expect(sortBy(entries, "my_rating_desc")).toEqual(["Alpha", "Delta", "Bravo", "Charlie"]);
  });

  it("my_rating_asc sorts rated rows first, ascending by stars; unrated last", () => {
    const entries = [
      makeEntry("Bravo", 3),
      makeEntry("Charlie", null),
      makeEntry("Alpha", 5),
      makeEntry("Delta", 1),
    ];
    expect(sortBy(entries, "my_rating_asc")).toEqual(["Delta", "Bravo", "Alpha", "Charlie"]);
  });

  it("tie-breaks equal ratings by name ascending", () => {
    const entries = [makeEntry("Bravo", 4), makeEntry("Alpha", 4), makeEntry("Charlie", 4)];
    expect(sortBy(entries, "my_rating_desc")).toEqual(["Alpha", "Bravo", "Charlie"]);
    expect(sortBy(entries, "my_rating_asc")).toEqual(["Alpha", "Bravo", "Charlie"]);
  });

  it("sinks unrated rows to the bottom in both directions", () => {
    const entries = [makeEntry("Bravo", null), makeEntry("Alpha", 2), makeEntry("Charlie", null)];
    expect(sortBy(entries, "my_rating_desc")).toEqual(["Alpha", "Bravo", "Charlie"]);
    expect(sortBy(entries, "my_rating_asc")).toEqual(["Alpha", "Bravo", "Charlie"]);
  });
});

function counted(name: string, aired: number, watched: number): MyShowEntry {
  return { ...makeEntry(name), aired_episode_count: aired, watched_episode_count: watched };
}

describe("compareLibraryEntries — unwatched sorts", () => {
  const run = (entries: LibraryEntry[], sort: "unwatched_desc" | "unwatched_asc") =>
    [...entries].sort((a, b) => compareLibraryEntries(a, b, sort)).map((e) => e.show.name);

  const entries = [
    counted("Zero", 5, 5),
    counted("One", 5, 4),
    counted("Five", 9, 4),
    counted("Twelve", 12, 0),
  ];

  it("unwatched_desc is most first, zero last", () => {
    expect(run(entries, "unwatched_desc")).toEqual(["Twelve", "Five", "One", "Zero"]);
  });

  it("unwatched_asc is fewest first, zero still last", () => {
    expect(run(entries, "unwatched_asc")).toEqual(["One", "Five", "Twelve", "Zero"]);
  });

  it("breaks equal counts, and orders several zeros, by title in both directions", () => {
    const tied = [
      counted("Charlie", 3, 3),
      counted("Bravo", 6, 3),
      counted("Alpha", 9, 6),
      counted("Delta", 0, 0),
    ];
    expect(run(tied, "unwatched_desc")).toEqual(["Alpha", "Bravo", "Charlie", "Delta"]);
    expect(run(tied, "unwatched_asc")).toEqual(["Alpha", "Bravo", "Charlie", "Delta"]);
  });

  it("sorts the Watched row shape", () => {
    const watched = (name: string, aired: number, w: number): WatchedEntry =>
      ({
        ...makeEntry(name),
        aired_episode_count: aired,
        watched_episode_count: w,
      }) as unknown as WatchedEntry;
    expect(
      run([watched("A", 4, 4), watched("B", 4, 1), watched("C", 4, 3)], "unwatched_desc"),
    ).toEqual(["B", "C", "A"]);
  });
});
