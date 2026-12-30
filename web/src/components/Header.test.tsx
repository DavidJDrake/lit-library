import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import Header from "./Header";

describe("Header section switch", () => {
  it("marks Books as current on the books section", () => {
    render(<Header section="books" onSignOut={() => {}} />);
    expect(screen.getByRole("link", { name: "Books" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "Books" })).toHaveAttribute("href", "/");
    expect(screen.getByRole("link", { name: "Models" })).not.toHaveAttribute("aria-current");
  });
  it("marks neither as current when no section is given", () => {
    render(<Header onSignOut={() => {}} />);
    expect(screen.getByRole("link", { name: "Books" })).not.toHaveAttribute("aria-current");
    expect(screen.getByRole("link", { name: "Models" })).not.toHaveAttribute("aria-current");
  });
  it("marks Models as current on the models section", () => {
    render(<Header section="models" onSignOut={() => {}} />);
    expect(screen.getByRole("link", { name: "Models" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "Models" })).toHaveAttribute("href", "/models");
    expect(screen.getByRole("link", { name: "Books" })).not.toHaveAttribute("aria-current");
  });
});
