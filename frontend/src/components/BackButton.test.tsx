import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createBrowserRouter, Link, Outlet, useLocation } from "react-router";
import { RouterProvider } from "react-router/dom";
import { BackButton } from "./BackButton";

function Shell({ onBack }: { onBack?: () => void }) {
  const { pathname } = useLocation();
  return (
    <>
      <BackButton onBack={onBack} />
      <p data-testid="path">{pathname}</p>
      <Link to="/shows/1">show</Link>
      <Link to="/shows/1/episodes">episodes</Link>
      <Outlet />
    </>
  );
}

// A browser router, not `MemoryRouter`: what is under test is which entries
// of the real `window.history` are ours.
function openAt(path: string, onBack?: () => void) {
  window.history.replaceState(null, "", path);
  const router = createBrowserRouter([{ path: "*", element: <Shell onBack={onBack} /> }]);
  const view = render(<RouterProvider router={router} />);
  return () => {
    view.unmount();
    router.dispose();
  };
}

const back = () => screen.queryByRole("button", { name: "Back" });
const path = () => screen.getByTestId("path").textContent;

describe("BackButton", () => {
  beforeEach(() => window.history.replaceState(null, "", "/"));

  it.each(["/", "/upcoming", "/discover", "/my-shows", "/my-shows/", "/friends", "/login"])(
    "is absent on the top-level page %s",
    (route) => {
      openAt(route);
      expect(back()).not.toBeInTheDocument();
    },
  );

  it.each([
    "/shows/1",
    "/shows/1/episodes",
    "/episodes/1",
    "/people/1",
    "/users/u1",
    "/settings",
    "/admin",
    "/about",
    "/signup",
  ])("is present on %s", (route) => {
    openAt(route);
    expect(back()).toBeInTheDocument();
  });

  it("goes back through history, one page at a time", async () => {
    openAt("/discover");
    await userEvent.click(screen.getByRole("link", { name: "show" }));
    await userEvent.click(screen.getByRole("link", { name: "episodes" }));
    expect(path()).toBe("/shows/1/episodes");

    await userEvent.click(back()!);
    await waitFor(() => expect(path()).toBe("/shows/1"));
    await userEvent.click(back()!);
    await waitFor(() => expect(path()).toBe("/discover"));
    expect(back()).not.toBeInTheDocument();
  });

  it("still knows its history after a reload", async () => {
    const close = openAt("/discover");
    await userEvent.click(screen.getByRole("link", { name: "show" }));
    close();

    // A reload keeps the entry and its state, and builds a new router on it.
    const router = createBrowserRouter([{ path: "*", element: <Shell /> }]);
    render(<RouterProvider router={router} />);
    await userEvent.click(back()!);
    await waitFor(() => expect(path()).toBe("/discover"));
  });

  // Opened from a notification or a shared link: nothing of ours is behind it.
  it.each([
    ["/shows/7/episodes", "/shows/7"],
    ["/users/u1", "/friends"],
    ["/shows/7", "/"],
    ["/episodes/9", "/"],
  ])("falls back from %s to %s when the app was opened there", async (from, to) => {
    openAt(from);
    const length = window.history.length;
    await userEvent.click(back()!);
    await waitFor(() => expect(path()).toBe(to));
    // Replaced, not pushed: the page left is not the new "back".
    expect(window.history.length).toBe(length);
  });

  it("hands the tap to onBack instead of navigating", async () => {
    const onBack = vi.fn();
    openAt("/shows/1", onBack);
    await userEvent.click(back()!);
    expect(onBack).toHaveBeenCalledOnce();
    expect(path()).toBe("/shows/1");
  });
});
