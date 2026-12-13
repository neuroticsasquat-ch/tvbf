import { describe, expect, it } from "vitest";
import { anchorList } from "./anchorList";

function joined(names: string[]): string {
  return anchorList(names)
    .map(({ item, separator }) => separator + item)
    .join("");
}

describe("anchorList", () => {
  it("leaves one name alone", () => {
    expect(joined(["Line of Duty"])).toBe("Line of Duty");
  });

  it("joins two with 'and'", () => {
    expect(joined(["Line of Duty", "Happy Valley"])).toBe("Line of Duty and Happy Valley");
  });

  it("joins three with a comma and 'and', and no Oxford comma", () => {
    expect(joined(["Line of Duty", "Happy Valley", "Broadchurch"])).toBe(
      "Line of Duty, Happy Valley and Broadchurch",
    );
  });

  it("is empty for no names", () => {
    expect(anchorList([])).toEqual([]);
  });
});
