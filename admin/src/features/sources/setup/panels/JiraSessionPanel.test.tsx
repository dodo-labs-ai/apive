import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { OSS_EDITION_ROUTE } from "@/test/fakeApi";
import { renderWithApi } from "@/test/renderWithApi";
import { setupJobRoutes } from "@/test/setupJobs";
import JiraSessionPanel from "./JiraSessionPanel";

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

afterEach(() => {
  vi.unstubAllGlobals();
});

const BASE_URL = "https://jira.example.com";
const ACTIVE = { origin: BASE_URL, status: "active", principal_name: "Ada Lovelace", browser: "chrome", principal_changed: false, provider: "jira", sources_reset: [] };

test("an active session needs no installation or refresh", async () => {
  const { calls } = renderWithApi(<JiraSessionPanel sourceType="jira" config={{ base_url: BASE_URL }} />, {
    "GET /api/v1/auth/jira-session": () => ACTIVE,
  });

  expect(await screen.findByText("Active")).toBeInTheDocument();
  expect(screen.getByText("Signed in as Ada Lovelace through chrome.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Sign in again" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Confirm address" })).not.toBeInTheDocument();
  expect(new URL(calls[0]!.url).searchParams.get("base_url")).toBe(BASE_URL);
});

test.each([
  { edition: "Cloud", command: "uv tool install --python 3.12 'apive-collector[browser]'" },
  { edition: "OSS", command: "uv tool install --python 3.12 'apive[browser]'" },
])("$edition copies the browser install only after the API address is confirmed", async ({ edition, command }) => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
  renderWithApi(<JiraSessionPanel sourceType="jira" config={{ base_url: BASE_URL }} />, {
    ...(edition === "OSS" ? OSS_EDITION_ROUTE : {}),
    "GET /api/v1/auth/jira-session": () => ({ ...ACTIVE, status: "expired" }),
  });

  if (edition === "OSS") {
    await screen.findByDisplayValue("http://127.0.0.1:8765");
  } else {
    await userEvent.type(await screen.findByLabelText("Apive API address"), "https://apive.example.com");
  }
  expect(screen.queryByText(/uv tool install/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Confirm address" }));
  expect(screen.getByText(/Google Chrome.*only if you installed Apive with \[browser\]/)).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: `Copy ${command}` }));
  expect(writeText).toHaveBeenCalledWith(command);
});

test("an existing source signs in again through local sync, then reads the session again", async () => {
  let reads = 0;
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderWithApi(<JiraSessionPanel sourceType="jira" sourceId="src-jira" config={{ base_url: BASE_URL }} />, {
    "GET /api/v1/auth/jira-session": () => (++reads === 1 ? { ...ACTIVE, status: "expired" } : ACTIVE),
    ...setupJobRoutes({ credential_check: { status: "succeeded", result: { operation: "credential_check", authenticated: true, origin: BASE_URL } } }, created),
  });

  expect(await screen.findByText("Expired")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Sign in again" }));

  expect(await screen.findByText("Active")).toBeInTheDocument();
  expect(created).toEqual([
    { source_id: "src-jira", source_type: "jira", operation: "credential_check", payload: {} },
  ]);
});
