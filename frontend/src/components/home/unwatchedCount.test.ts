import { describe, expect, it } from "vitest";
import { compareUnwatched, unwatchedCount } from "./unwatchedCount";

const row = (aired: number, watched: number) => ({
  aired_episode_count: aired,
  watched_episode_count: watched,
});

describe("unwatchedCount", () => {
  it("is aired minus watched", () => expect(unwatchedCount(row(10, 4))).toBe(6));
  it("floors at 0 when watched exceeds aired", () => expect(unwatchedCount(row(4, 5))).toBe(0));
  it("is 0 when nothing has aired", () => expect(unwatchedCount(row(0, 0))).toBe(0));
});

describe("compareUnwatched", () => {
  it("sinks a zero below a non-zero row in both directions", () => {
    expect(compareUnwatched(row(5, 5), row(5, 4), true)).toBeGreaterThan(0);
    expect(compareUnwatched(row(5, 5), row(5, 4), false)).toBeGreaterThan(0);
    expect(compareUnwatched(row(5, 4), row(5, 5), true)).toBeLessThan(0);
    expect(compareUnwatched(row(5, 4), row(5, 5), false)).toBeLessThan(0);
  });
  it("orders by count otherwise", () => {
    expect(compareUnwatched(row(10, 0), row(3, 0), true)).toBeLessThan(0);
    expect(compareUnwatched(row(10, 0), row(3, 0), false)).toBeGreaterThan(0);
  });
  it("returns 0 for equal counts, zeros included", () => {
    expect(compareUnwatched(row(7, 4), row(3, 0), true)).toBe(0);
    expect(compareUnwatched(row(5, 5), row(0, 0), false)).toBe(0);
  });
});
