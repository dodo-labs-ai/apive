import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ApiProvider, createApiClient, createWorkspaceController, reviewQueryKeys } from "@/api";
import { AVAILABLE_UPDATE, errorResponse, OSS_EDITION_ROUTE, fakeFetch, type Route } from "@/test/fakeApi";
import type { AdminExtension } from "../extension/contract";
import { ExtensionProvider } from "../extension/ExtensionProvider";
import { Sidebar } from "./Sidebar";

const ORIGIN = "http://admin.test";

beforeEach(() => {
  const values = new Map<string, string>();
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function renderSidebar(extension?: AdminExtension, openReviews = 0, routes: Record<string, Route> = {}) {
  const { calls } = fakeFetch({
    ...routes,
    "GET /api/cloud/local-agent/status": () => ({ status: "online", last_seen_at: null, checked_at: "", stale_after_seconds: 60 }),
    "GET /api/v1/local-agent/jobs/current": () => ({ data: [] }),
    "GET /api/v1/memory-reviews": () => ({ data: [], total: openReviews, limit: 1, offset: 0 }),
  });
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const workspace = createWorkspaceController(() => queryClient.clear());
  render(
    <ExtensionProvider extension={extension}>
      <QueryClientProvider client={queryClient}>
        <ApiProvider api={createApiClient(workspace, ORIGIN)} workspace={workspace}>
          <MemoryRouter>
            <Sidebar />
          </MemoryRouter>
        </ApiProvider>
      </QueryClientProvider>
    </ExtensionProvider>,
  );
  return { calls, queryClient };
}

function settingsRedirect(visible: boolean): AdminExtension {
  return { id: "cloud", reservedRouteRedirects: [{ from: "settings", to: "/cloud/settings", visibleWhen: () => visible }] };
}

test("a redirected product item opens the extension page", () => {
  renderSidebar(settingsRedirect(true));

  const nav = screen.getByRole("navigation", { name: "Main" });
  expect(within(nav).getByRole("link", { name: "Settings" })).toHaveAttribute("href", "/cloud/settings");
});

test("a redirected product item is hidden from users who cannot open its target", () => {
  renderSidebar(settingsRedirect(false));

  const nav = screen.getByRole("navigation", { name: "Main" });
  expect(within(nav).queryByRole("link", { name: "Settings" })).not.toBeInTheDocument();
});

test("shows the open review count and caps at 99+", async () => {
  const { calls } = renderSidebar(undefined, 120);

  const review = await within(screen.getByRole("navigation", { name: "Main" })).findByRole("link", { name: /Review/ });
  expect(screen.getByRole("link", { name: "Projects" })).toHaveAttribute("href", "/projects");
  expect(await within(review).findByText("99+")).toBeInTheDocument();
  const request = new URL(calls.find((call) => call.url.includes("/memory-reviews"))!.url);
  expect(request.searchParams.get("status")).toBe("open");
  expect(request.searchParams.get("limit")).toBe("1");
});

test("shows a count up to 99 as it is", async () => {
  renderSidebar(undefined, 7);

  const review = await within(screen.getByRole("navigation", { name: "Main" })).findByRole("link", { name: /Review/ });
  expect(await within(review).findByText("7")).toBeInTheDocument();
});

test("hides at zero", async () => {
  const { queryClient } = renderSidebar(undefined, 0);

  await waitFor(() => expect(queryClient.getQueryState(reviewQueryKeys.openCount)?.status).toBe("success"));
  const review = within(screen.getByRole("navigation", { name: "Main" })).getByRole("link", { name: /Review/ });
  expect(review).toHaveTextContent(/^Review$/);
});

test("an open-source server, which has no Memory module, shows no Memory pages and asks for no reviews", async () => {
  const { calls, queryClient } = renderSidebar(undefined, 3, OSS_EDITION_ROUTE);

  await waitFor(() => expect(queryClient.getQueryState(["capability"])?.status).toBe("success"));
  const nav = screen.getByRole("navigation", { name: "Main" });
  for (const label of ["Memories", "Entities", "Review", "Evaluation"]) {
    expect(within(nav).queryByRole("link", { name: new RegExp(label) })).not.toBeInTheDocument();
  }
  expect(within(nav).getByRole("link", { name: "Sources" })).toBeInTheDocument();
  expect(within(nav).queryByRole("link", { name: "Projects" })).not.toBeInTheDocument();
  expect(calls.some((call) => call.url.includes("/memory-reviews"))).toBe(false);
});

test.each(["cloud", "unavailable"])("never requests update status when the edition is %s", async (edition) => {
  const { calls, queryClient } = renderSidebar(undefined, 0,
    edition === "cloud" ? {} : { "GET /.well-known/apive": () => errorResponse(500, "Unavailable") });
  await waitFor(() => expect(queryClient.getQueryState(["capability"])?.fetchStatus).toBe("idle"));
  expect(calls.some((call) => call.url.includes("/update-status"))).toBe(false);
  expect(screen.queryByRole("button", { name: /Update to/ })).not.toBeInTheDocument();
});

test.each([
  ["current", OSS_EDITION_ROUTE["GET /api/v1/update-status"]!],
  ["external", () => ({ ...AVAILABLE_UPDATE, update_command: null })],
  ["disabled", () => ({ ...AVAILABLE_UPDATE, enabled: false })],
  ["older server", () => errorResponse(404, "Unavailable")],
] as const)("no sidebar update for %s", async (_, handler) => {
  const { calls, queryClient } = renderSidebar(undefined, 0, { ...OSS_EDITION_ROUTE, "GET /api/v1/update-status": handler });
  await waitFor(() => expect(queryClient.getQueryState(["update-status"])?.status).toMatch(/success|error/));
  expect(calls.filter((call) => call.url.includes("/update-status"))).toHaveLength(1);
  expect(screen.queryByRole("button", { name: /Update to/ })).not.toBeInTheDocument();
});

test.each([
  ["uv_tool", "apive update"],
  ["docker", "git fetch origin --tags && git checkout apive-v0.6.1 && docker compose up -d"],
])("shows the %s command and dismisses only this release", async (kind, command) => {
  const user = userEvent.setup();
  const status = { ...AVAILABLE_UPDATE, install_kind: kind, update_command: command };
  const { queryClient } = renderSidebar(undefined, 0, { ...OSS_EDITION_ROUTE, "GET /api/v1/update-status": () => status });
  await user.click(await screen.findByRole("button", { name: "Update to 0.6.1" }));
  const dialog = within(await screen.findByRole("dialog"));
  expect(dialog.getByText(command)).toBeInTheDocument();
  expect(dialog.getByRole("button", { name: `Copy ${command}` })).toBeInTheDocument();
  expect(dialog.getByRole("link", { name: "View release notes" })).toHaveAttribute("href", status.release_notes_url);
  await user.click(dialog.getByRole("button", { name: "Dismiss" }));
  expect(localStorage.getItem("apive.dismissedUpdateVersion")).toBe("0.6.1");
  expect(screen.queryByText("Update to 0.6.1")).not.toBeInTheDocument();
  queryClient.setQueryData(["update-status"], { ...status, latest_version: "0.6.2" });
  expect(await screen.findByRole("button", { name: "Update to 0.6.2" })).toBeInTheDocument();
});
