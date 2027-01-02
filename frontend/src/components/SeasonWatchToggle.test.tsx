import { beforeEach, describe, expect, it } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { delay, http, HttpResponse } from "msw";
import { env } from "@/env";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/renderWithProviders";
import { SeasonWatchToggle } from "./SeasonWatchToggle";

const base = env.apiBaseUrl;
const SHOW_ID = 7;
const DAY = 86_400_000;

function utcDay(offset: number): string {
  return new Date(Date.now() + offset * DAY).toISOString().slice(0, 10);
}

/** A season still airing: two episodes out, one a week off, one undated. */
const AIRED = [
  { id: 1, airdate: utcDay(-14) },
  { id: 2, airdate: utcDay(-7) },
];
const UNAIRED = [
  { id: 3, airdate: utcDay(7) },
  { id: 4, airdate: null },
];

function serve(episodes: { id: number; airdate: string | null }[], watched: number[]) {
  server.use(
    http.get(`${base}/shows/${SHOW_ID}/episodes`, () => HttpResponse.json(episodes)),
    http.get(`${base}/me/shows/${SHOW_ID}/episodes/watched`, () => HttpResponse.json(watched)),
  );
}

beforeEach(() => {
  server.use(
    http.get(`${base}/me`, () =>
      HttpResponse.json({ id: "u1", email: "a@b.com", display_name: "A" }),
    ),
  );
});

describe("SeasonWatchToggle", () => {
  it("reads watched once every aired episode is ticked", async () => {
    serve([...AIRED, ...UNAIRED], [1, 2]);
    renderWithProviders(<SeasonWatchToggle showId={SHOW_ID} season={1} />);

    const button = await screen.findByRole("button", { name: "Season watched" });
    expect(button).toBeEnabled();
    expect(button).toHaveAttribute("aria-pressed", "true");
  });

  it("is disabled while nothing has aired", async () => {
    serve(UNAIRED, []);
    const { queryClient } = renderWithProviders(<SeasonWatchToggle showId={SHOW_ID} season={1} />);

    const button = await screen.findByRole("button", { name: "Mark season watched" });
    // It is also disabled before the episodes load, so wait for them first.
    await waitFor(() =>
      expect(queryClient.getQueryData(["show-episodes", SHOW_ID, 1])).toHaveLength(2),
    );
    expect(button).toBeDisabled();
  });

  it("ticks only the aired episodes while the mark is in flight", async () => {
    serve([...AIRED, ...UNAIRED], []);
    server.use(
      http.post(`${base}/me/shows/${SHOW_ID}/season/1/watched`, async () => {
        await delay("infinite");
        return HttpResponse.json({ marked: 2 });
      }),
    );
    const { queryClient } = renderWithProviders(<SeasonWatchToggle showId={SHOW_ID} season={1} />);

    const button = await screen.findByRole("button", { name: "Mark season watched" });
    await waitFor(() => expect(button).toBeEnabled());
    await userEvent.click(button);

    expect(await screen.findByRole("button", { name: "Season watched" })).toBeInTheDocument();
    expect(queryClient.getQueryData(["watched-episodes", SHOW_ID])).toEqual(new Set([1, 2]));
  });
});
