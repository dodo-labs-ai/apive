import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, expect, test, vi } from "vitest";
import { STANDALONE_TARGET, type Source } from "@/api";
import { OSS_EDITION_ROUTE, type Route } from "@/test/fakeApi";
import { makeOverview } from "@/test/evaluationFixtures";
import { renderRoutes } from "@/test/renderRoutes";
import { makeSource } from "@/test/sourceFixtures";
import { SourcesPage } from "./SourcesPage";

vi.mock("sonner", () => ({ toast: { success: vi.fn(), warning: vi.fn(), error: vi.fn() } }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const GENERATION = "/api/v1/sources/src-wiki/memory-generation";

function renderPage(source: Source, routes: Record<string, Route> = {}) {
  return renderRoutes([{ path: "/sources", element: <SourcesPage /> }], {
    path: "/sources",
    workspace: STANDALONE_TARGET,
    api: {
      "GET /api/v1/sources": () => ({ data: [source] }),
      "GET /api/v1/projects": () => ({ data: [{ id: "p1", key: "PAY", name: "Payroll" }], can_manage: true }),
      "GET /api/v1/genes": () => [{ name: "confluence", display_name: "Confluence" }],
      "GET /api/v1/source-list/preferences": () => ({ sort_mode: "name" }),
      "GET /api/cloud/local-agent/status": () => ({ status: "online", last_seen_at: null, checked_at: "", stale_after_seconds: 60 }),
      "GET /api/v1/local-agent/jobs/current": () => ({ data: [] }),
      "GET /api/v1/agent-evaluations/online-overview": () => makeOverview({ sources: [] }),
      [`GET ${GENERATION}`]: () => ({ source_id: "src-wiki", enabled: true }),
      ...routes,
    },
  });
}

function withRole(role: "owner" | "workspace_admin" | "member" | "viewer"): Source {
  const source = makeSource();
  return makeSource({ ownership: { ...source.ownership!, viewer_role: role } });
}

async function openDrawer() {
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByText("Payroll wiki"));
  return screen.findByRole("dialog", { name: "Payroll wiki" });
}

test("a workspace admin turns memory creation off for one source", async () => {
  const { calls } = renderPage(withRole("workspace_admin"), {
    [`PUT ${GENERATION}`]: () => ({ source_id: "src-wiki", enabled: false, changed: true, backfill: null }),
  });

  const drawer = await openDrawer();
  const toggle = await within(drawer).findByRole("switch", { name: "Create memories from Payroll wiki" });
  expect(toggle).toBeChecked();
  await userEvent.click(toggle);

  await waitFor(() => expect(toast.success).toHaveBeenCalledWith("Memory creation turned off", expect.anything()));
  const put = calls.find((call) => call.method === "PUT" && new URL(call.url).pathname === GENERATION);
  expect(await put?.json()).toEqual({ enabled: false });
});

test("a member sees the setting without a switch", async () => {
  renderPage(withRole("member"), { [`GET ${GENERATION}`]: () => ({ source_id: "src-wiki", enabled: false }) });

  const drawer = await openDrawer();
  expect(await within(drawer).findByText("Off")).toBeInTheDocument();
  expect(within(drawer).queryByRole("switch")).not.toBeInTheDocument();
});

test("hidden on a server without Memory", async () => {
  const { calls } = renderPage(withRole("owner"), OSS_EDITION_ROUTE);

  const drawer = await openDrawer();
  expect(within(drawer).getByText("Items synced")).toBeInTheDocument();
  expect(within(drawer).queryByText("Create memories")).not.toBeInTheDocument();
  expect(calls.some((call) => new URL(call.url).pathname === GENERATION)).toBe(false);
});
