import { describe, expect, it } from "vitest";
import { hasAired } from "./aired";

describe("hasAired", () => {
  const now = new Date("2026-08-12T23:30:00Z");

  it.each([
    ["2026-08-11", true],
    ["2026-08-12", true],
    ["2026-08-13", false],
    [null, false],
  ])("answers %s with %s on 2026-08-12 UTC", (airdate, expected) => {
    expect(hasAired({ airdate }, now)).toBe(expected);
  });
});
