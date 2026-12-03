import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { ReadOnlyValue } from "./ReadOnlyValue";

afterEach(() => {
  vi.unstubAllGlobals();
});

function secureContext(writeText: (value: string) => Promise<void>) {
  vi.stubGlobal("isSecureContext", true);
  vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
}

test("a value shows its label, its hint and any issue, and copies on a secure origin", async () => {
  const writeText = vi.fn(() => Promise.resolve());
  secureContext(writeText);
  render(<ReadOnlyValue id="site" label="Wiki URL" value="https://wiki.example.com" hint="Set when the source was created." error="Use https." />);

  const group = screen.getByRole("group", { name: "Wiki URL" });
  expect(group).toHaveTextContent("https://wiki.example.com");
  expect(group).toHaveAccessibleDescription("Set when the source was created. Use https.");
  await userEvent.click(screen.getByRole("button", { name: "Copy Wiki URL" }));
  expect(writeText).toHaveBeenCalledWith("https://wiki.example.com");
});

test("a value offers no Copy where the page cannot copy, or where copying is not wanted", () => {
  vi.stubGlobal("isSecureContext", false);
  const { unmount } = render(<ReadOnlyValue id="site" label="Wiki URL" value="http://10.0.0.5" hint="Set when the source was created." />);
  expect(screen.queryByRole("button", { name: "Copy Wiki URL" })).not.toBeInTheDocument();
  unmount();

  secureContext(() => Promise.resolve());
  render(<ReadOnlyValue id="access" label="Who can use this source" value="Only me" hint="Set by the source owner." copyable={false} />);
  expect(screen.queryByRole("button", { name: /Copy/ })).not.toBeInTheDocument();
});
