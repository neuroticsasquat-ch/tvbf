import { describe, expect, it } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import { delay, http, HttpResponse } from "msw";
import { env } from "@/env";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/renderWithProviders";
import type { RecommendationReason as Reason, ShowRef } from "@/api/types";
import { RecommendationReason } from "./RecommendationReason";

const SHOW_ID = 200;

function ref(id: number, name: string): ShowRef {
  return { id, name, image_medium: null, premiered: null };
}

function serve(respond: () => Response | Promise<Response>): { called: () => boolean } {
  let called = false;
  server.use(
    http.get(`${env.apiBaseUrl}/me/recommendations/${SHOW_ID}`, () => {
      called = true;
      return respond();
    }),
  );
  return { called: () => called };
}

function answer(because: ShowRef[], recommended = true): Reason {
  return { recommended, because };
}

function block(): HTMLElement | null {
  return document.querySelector("[data-recommendation-reason]");
}

function line(): HTMLElement | null {
  return document.querySelector("[data-recommendation-because]");
}

describe("RecommendationReason", () => {
  it("renders nothing for a show that is not recommended", async () => {
    const request = serve(() => HttpResponse.json(answer([], false)));
    renderWithProviders(<RecommendationReason showId={SHOW_ID} />);

    await waitFor(() => expect(request.called()).toBe(true));
    expect(block()).toBeNull();
  });

  it("renders nothing while pending, or when the request fails", async () => {
    serve(async () => {
      await delay("infinite");
      return HttpResponse.json(answer([]));
    });
    const { unmount } = renderWithProviders(<RecommendationReason showId={SHOW_ID} />);
    expect(block()).toBeNull();
    unmount();

    const failed = serve(() => HttpResponse.json({ detail: "boom" }, { status: 500 }));
    renderWithProviders(<RecommendationReason showId={SHOW_ID} />);
    await waitFor(() => expect(failed.called()).toBe(true));
    expect(block()).toBeNull();
  });

  it("shows the header alone when the recommendation has no anchors", async () => {
    serve(() => HttpResponse.json(answer([])));
    renderWithProviders(<RecommendationReason showId={SHOW_ID} />);

    const header = await screen.findByText("Recommended for you");
    expect(header.querySelector("svg")).not.toBeNull();
    expect(line()).toBeNull();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("puts the header above the 'Because you liked' line", async () => {
    serve(() => HttpResponse.json(answer([ref(1, "Line of Duty")])));
    renderWithProviders(<RecommendationReason showId={SHOW_ID} />);

    await screen.findByRole("link", { name: "Line of Duty" });
    expect(block()).toHaveTextContent(/^Recommended for youBecause you liked Line of Duty$/);
  });

  it("names one anchor as a link to its show page", async () => {
    serve(() => HttpResponse.json(answer([ref(1, "Line of Duty")])));
    renderWithProviders(<RecommendationReason showId={SHOW_ID} />);

    const link = await screen.findByRole("link", { name: "Line of Duty" });
    expect(link).toHaveAttribute("href", "/shows/1");
    expect(line()).toHaveTextContent(/^Because you liked Line of Duty$/);
  });

  it("joins two anchors with 'and'", async () => {
    serve(() => HttpResponse.json(answer([ref(1, "Line of Duty"), ref(2, "Happy Valley")])));
    renderWithProviders(<RecommendationReason showId={SHOW_ID} />);

    await screen.findByRole("link", { name: "Happy Valley" });
    expect(line()).toHaveTextContent(/^Because you liked Line of Duty and Happy Valley$/);
  });

  it("joins three anchors with no Oxford comma, each a link", async () => {
    serve(() =>
      HttpResponse.json(
        answer([ref(1, "Line of Duty"), ref(2, "Happy Valley"), ref(3, "Broadchurch")]),
      ),
    );
    renderWithProviders(<RecommendationReason showId={SHOW_ID} />);

    await screen.findByRole("link", { name: "Broadchurch" });
    expect(line()).toHaveTextContent(
      /^Because you liked Line of Duty, Happy Valley and Broadchurch$/,
    );
    expect(screen.getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual([
      "/shows/1",
      "/shows/2",
      "/shows/3",
    ]);
  });
});
