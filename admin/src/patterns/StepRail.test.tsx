import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { StepRail, type RailStep } from "./StepRail";

const STEPS: RailStep[] = [
  { key: "connection", label: "Confluence site", complete: true, summary: "wiki.example.com" },
  { key: "scope", label: "Pages to sync", errorCount: 2 },
  { key: "details", label: "Details" },
];

function renderRail(onSelect = vi.fn(), current = "scope") {
  render(<StepRail aria-label="Setup steps" steps={STEPS} current={current} onSelect={onSelect} />);
  return onSelect;
}

test("marks the current step, completed steps and each step's issue count", () => {
  renderRail();

  const rail = screen.getByRole("navigation", { name: "Setup steps" });
  expect(rail).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Pages to sync, 2 issues" })).toHaveAttribute("aria-current", "step");
  expect(screen.getByRole("button", { name: "Confluence site, complete" })).toHaveTextContent("wiki.example.com");
  expect(screen.getByRole("button", { name: "Details" })).not.toHaveAttribute("aria-current");
});

test("only the current step is in the tab order", async () => {
  renderRail();

  await userEvent.tab();

  expect(screen.getByRole("button", { name: /Pages to sync/ })).toHaveFocus();
});

test("the arrow keys, Home and End move between steps, and Enter opens one", async () => {
  const onSelect = renderRail();
  screen.getByRole("button", { name: /Pages to sync/ }).focus();

  await userEvent.keyboard("{ArrowDown}");
  expect(screen.getByRole("button", { name: /Details/ })).toHaveFocus();
  await userEvent.keyboard("{ArrowDown}");
  expect(screen.getByRole("button", { name: /Details/ })).toHaveFocus();
  await userEvent.keyboard("{Home}");
  expect(screen.getByRole("button", { name: /Confluence site/ })).toHaveFocus();
  await userEvent.keyboard("{End}");
  expect(screen.getByRole("button", { name: /Details/ })).toHaveFocus();
  await userEvent.keyboard("{ArrowUp}{Enter}");

  expect(onSelect).toHaveBeenCalledWith("scope");
});

test("clicking a step opens it", async () => {
  const onSelect = renderRail();

  await userEvent.click(screen.getByRole("button", { name: /Confluence site/ }));

  expect(onSelect).toHaveBeenCalledWith("connection");
});

test("a long summary stays on one line within the rail and is whole in its tooltip", () => {
  const jql = "Advanced (JQL); project = PAYR AND type not in (Epic, Sub-task, Test Execution) ORDER BY updated DESC";
  render(<StepRail aria-label="Setup steps" steps={[{ key: "scope", label: "Issues to sync", complete: true, summary: jql }]} current="scope" onSelect={vi.fn()} />);

  const summary = screen.getByText(jql);
  expect(summary).toHaveAttribute("title", jql);
  expect(summary).toHaveClass("truncate");
  expect(screen.getByRole("navigation", { name: "Setup steps" })).toHaveClass("min-w-0");
});

test("a step not reached yet cannot be opened, and the arrow keys pass over it", async () => {
  const onSelect = vi.fn();
  const steps: RailStep[] = [
    { key: "connection", label: "Confluence site", complete: true },
    { key: "scope", label: "Pages to sync" },
    { key: "details", label: "Details", disabled: true },
  ];
  render(<StepRail aria-label="Setup steps" steps={steps} current="connection" onSelect={onSelect} />);

  expect(screen.getByRole("button", { name: "Details" })).toBeDisabled();
  screen.getByRole("button", { name: /Confluence site/ }).focus();
  await userEvent.keyboard("{End}");
  expect(screen.getByRole("button", { name: /Pages to sync/ })).toHaveFocus();
  await userEvent.click(screen.getByRole("button", { name: "Details" }));
  expect(onSelect).not.toHaveBeenCalled();
});
