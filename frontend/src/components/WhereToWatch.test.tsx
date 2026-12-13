import { describe, expect, it } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import { delay, http, HttpResponse } from "msw";
import { env } from "@/env";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/renderWithProviders";
import type { ShowWatchProviders } from "@/api/types";
import { WhereToWatch } from "./WhereToWatch";

const SHOW_ID = 100;
const LINK = "https://www.themoviedb.org/tv/100/watch?locale=US";

function serve(respond: () => Response | Promise<Response>): { called: () => boolean } {
  let called = false;
  server.use(
    http.get(`${env.apiBaseUrl}/shows/${SHOW_ID}/watch-providers`, () => {
      called = true;
      return respond();
    }),
  );
  return { called: () => called };
}

function answer(overrides: Partial<ShowWatchProviders> = {}): ShowWatchProviders {
  return { country: "US", link: LINK, providers: [], purchasable: false, ...overrides };
}

async function findSection(): Promise<HTMLElement> {
  const heading = await screen.findByRole("heading", { level: 2, name: "Where to watch" });
  const section = heading.closest("section");
  if (!section) throw new Error("the heading is not inside a section");
  return section;
}

/** The credit TMDB's terms require on each media item (spec §7). */
function expectJustWatchCredit(section: HTMLElement) {
  expect(within(section).getByText("Streaming data by")).toBeInTheDocument();
  const credit = within(section).getByRole("link", { name: "JustWatch" });
  expect(credit).toHaveAttribute("href", "https://www.justwatch.com");
  expect(credit).toHaveAttribute("target", "_blank");
  // Bundled on the app's own origin, never hot-linked.
  expect(within(credit).getByRole("img", { name: "JustWatch" })).toHaveAttribute(
    "src",
    "/justwatch-logo.svg",
  );
}

function expectNothingRendered() {
  expect(screen.queryByRole("heading", { name: "Where to watch" })).not.toBeInTheDocument();
  expect(screen.queryByRole("img", { name: "JustWatch" })).not.toBeInTheDocument();
  expect(screen.queryByText("Streaming data by")).not.toBeInTheDocument();
}

describe("WhereToWatch", () => {
  it("lists each streaming provider as its logo, named by alt text, with the TMDB link and the credit", async () => {
    serve(() =>
      HttpResponse.json(
        answer({
          purchasable: true,
          providers: [
            { id: 1, name: "Hulu", image_medium: "https://img.example/w92/hulu.png" },
            { id: 2, name: "Netflix", image_medium: "https://img.example/w92/netflix.png" },
            { id: 3, name: "No Logo TV", image_medium: null },
          ],
        }),
      ),
    );
    renderWithProviders(<WhereToWatch showId={SHOW_ID} />);

    const section = await findSection();
    const items = within(section).getAllByRole("listitem");
    expect(items).toHaveLength(3);
    // The API's order, untouched. A logo carries its provider's name as its
    // accessible name and tooltip, and no visible text beside it.
    const hulu = within(items[0]).getByRole("img", { name: "Hulu" });
    expect(hulu).toHaveAttribute("src", "https://img.example/w92/hulu.png");
    expect(hulu).toHaveAttribute("title", "Hulu");
    expect(items[0]).toHaveTextContent(/^$/);
    expect(within(items[1]).getByRole("img", { name: "Netflix" })).toBeInTheDocument();
    // A provider with no logo shows its name alone.
    expect(items[2].querySelector("img")).toBeNull();
    expect(items[2]).toHaveTextContent("No Logo TV");
    // Providers are not links; TMDB's watch page is the one link.
    expect(within(items[0]).queryByRole("link")).not.toBeInTheDocument();
    // Purchasable rides along silently when there is something to stream.
    expect(within(section).queryByText("Available to buy or rent.")).not.toBeInTheDocument();

    const tmdb = within(section).getByRole("link", { name: "All options on TMDB" });
    expect(tmdb).toHaveAttribute("href", LINK);
    expect(tmdb).toHaveAttribute("target", "_blank");
    expect(tmdb).toHaveAttribute("rel", "noopener noreferrer");

    expectJustWatchCredit(section);
  });

  it("says a purchasable-only show is available to buy or rent, with the link and the credit", async () => {
    serve(() => HttpResponse.json(answer({ purchasable: true })));
    renderWithProviders(<WhereToWatch showId={SHOW_ID} />);

    const section = await findSection();
    expect(within(section).getByText("Available to buy or rent.")).toBeInTheDocument();
    expect(within(section).queryByRole("list")).not.toBeInTheDocument();
    expect(within(section).getByRole("link", { name: "All options on TMDB" })).toHaveAttribute(
      "href",
      LINK,
    );
    expectJustWatchCredit(section);
  });

  it("renders nothing for a show with no offers", async () => {
    const request = serve(() => HttpResponse.json(answer({ link: null })));
    renderWithProviders(<WhereToWatch showId={SHOW_ID} />);

    await waitFor(() => expect(request.called()).toBe(true));
    // Let the query settle before asserting absence.
    await delay(10);
    expectNothingRendered();
  });

  it("renders nothing while the request is pending", async () => {
    const request = serve(async () => {
      await delay("infinite");
      return HttpResponse.json(answer());
    });
    renderWithProviders(<WhereToWatch showId={SHOW_ID} />);

    await waitFor(() => expect(request.called()).toBe(true));
    expectNothingRendered();
  });

  it("renders nothing when the request fails", async () => {
    const request = serve(() => HttpResponse.json({ detail: "boom" }, { status: 500 }));
    renderWithProviders(<WhereToWatch showId={SHOW_ID} />);

    await waitFor(() => expect(request.called()).toBe(true));
    await delay(10);
    expectNothingRendered();
  });
});
