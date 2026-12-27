import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { AVAILABLE_UPDATE } from "@/test/fakeApi";
import { ServerUpdateDialog } from "./ServerUpdateDialog";

test("close leaves the update available and dismissal is explicit", async () => {
  const user = userEvent.setup();
  const change = vi.fn();
  const dismiss = vi.fn();
  render(<ServerUpdateDialog status={AVAILABLE_UPDATE} open onOpenChange={change} onDismiss={dismiss} />);
  const dialog = await screen.findByRole("dialog", { name: "Update Apive to 0.6.1" });
  expect(dialog).toHaveAccessibleDescription("This server runs Apive 0.6.0. Run this command on your computer to update it.");
  expect(screen.getByRole("link", { name: "View release notes" })).toHaveAttribute("rel", "noreferrer");
  await user.click(screen.getByRole("button", { name: "Close" }));
  expect(change).toHaveBeenCalledWith(false);
  expect(dismiss).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Dismiss" }));
  expect(dismiss).toHaveBeenCalledOnce();
});

test("omits an unknown release link", () => {
  render(<ServerUpdateDialog status={{ ...AVAILABLE_UPDATE, release_notes_url: null }} open onOpenChange={vi.fn()} onDismiss={vi.fn()} />);
  expect(screen.queryByRole("link")).not.toBeInTheDocument();
});
