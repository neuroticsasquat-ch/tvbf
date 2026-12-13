import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { PrivacyPage } from "./PrivacyPage";

describe("PrivacyPage", () => {
  it("names the privacy@ address in its Contact section (NEU-1568)", () => {
    render(
      <MemoryRouter>
        <PrivacyPage />
      </MemoryRouter>,
    );
    const link = screen.getByRole("link", { name: "privacy@tvbingefriend.com" });
    expect(link).toHaveAttribute("href", "mailto:privacy@tvbingefriend.com");
  });

  it("names the recommendation provider and says the batch is deleted once collected (NEU-3018)", () => {
    render(
      <MemoryRouter>
        <PrivacyPage />
      </MemoryRouter>,
    );
    expect(screen.getByRole("link", { name: "Anthropic" })).toHaveAttribute(
      "href",
      "https://www.anthropic.com",
    );
    expect(screen.queryByText(/DeepInfra/)).not.toBeInTheDocument();
    expect(
      screen.getByText(/The Service\s+then deletes the batch at the provider\./),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/rest at the provider until the Service collects the answers/),
    ).toBeInTheDocument();
  });
});
