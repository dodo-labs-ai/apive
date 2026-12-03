import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { SectionNav } from "./SectionNav";

const SECTIONS = [
  { key: "connection", label: "Confluence site" },
  { key: "scope", label: "Pages to sync", errorCount: 2 },
  { key: "details", label: "Details" },
];

test("marks the section in view and each section's issue count, without numbering them", () => {
  render(<SectionNav aria-label="Settings sections" sections={SECTIONS} current="details" onSelect={vi.fn()} />);

  expect(screen.getByRole("navigation", { name: "Settings sections" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Details" })).toHaveAttribute("aria-current", "location");
  expect(screen.getByRole("button", { name: "Pages to sync, 2 issues" })).not.toHaveAttribute("aria-current");
  expect(screen.getByRole("navigation", { name: "Settings sections" })).not.toHaveTextContent(/\d(?! issue)/);
});

test("choosing a section moves to it", async () => {
  const onSelect = vi.fn();
  render(<SectionNav aria-label="Settings sections" sections={SECTIONS} current="connection" onSelect={onSelect} />);

  await userEvent.click(screen.getByRole("button", { name: /Pages to sync/ }));

  expect(onSelect).toHaveBeenCalledWith("scope");
});
