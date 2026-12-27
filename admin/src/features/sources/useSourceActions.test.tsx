import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { useLocation } from "react-router-dom";
import { toast } from "sonner";
import { afterEach, expect, onTestFinished, test, vi } from "vitest";
import type { Source } from "@/api";
import { renderRoutes } from "@/test/renderRoutes";
import { setupJobRoutes } from "@/test/setupJobs";
import { makeDevice, makeLocalSyncStatus, makeSource } from "@/test/sourceFixtures";
import type { SourceAttentionAction } from "./model/sourceAttention";
import type { SourceRow } from "./model/sourceRows";
import type { ProcessAgainWay } from "./model/types";
import { ProcessAgainDialog } from "./ProcessAgainDialog";
import { SourceRowActions } from "./SourceRowActions";
import { useSourceActions } from "./useSourceActions";

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const ACTIONS: SourceAttentionAction[] = [
  "update_device",
  "sign_in",
  "configure",
  "configure_scope",
  "use_repository",
  "retry",
  "view_details",
  "sync_now",
];

const onUpdateDevice = vi.fn();
const onViewDetails = vi.fn();

function Harness({ source, action, repoUrl }: { source: Source; action: SourceAttentionAction; repoUrl?: string }) {
  const actions = useSourceActions({ onViewDetails, onUpdateDevice });
  const location = useLocation();
  const control = actions.attentionControl(action, source, "Act");
  return (
    <>
      <button type="button" disabled={!control.enabled} onClick={() => actions.runAttention({ action, actionLabel: "Act", repoUrl }, source)}>
        {control.label}
      </button>
      <output aria-label="Location">{`${location.pathname}${location.search}`}</output>
    </>
  );
}

function renderAction(
  source: Source,
  action: SourceAttentionAction,
  routes: Parameters<typeof renderRoutes>[1]["api"] = {},
  repoUrl?: string,
) {
  return renderRoutes([{ path: "*", element: <Harness source={source} action={action} repoUrl={repoUrl} /> }], {
    path: "/sources",
    api: {
      "POST /api/v1/sources/src-wiki/sync": () => ({ status: "queued" }),
      ...routes,
    },
  });
}

const TEAMS = makeSource({
  id: "src-teams",
  type: "teams",
  name: "Team chats",
  ownership: { ...makeSource().ownership, viewer_is_execution_owner: true, execution_owner_user_id: "local" },
  execution: { kind: "local_agent", operation: "teams_sync", credential_site: null },
  config: { region: "amer", conversation_ids: ["19:a@thread.v2"] },
  connection_status: { state: "action_required", reason: "authentication" },
});

test("Teams sign-in renews in place", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const { router } = renderAction(
    TEAMS,
    "sign_in",
    setupJobRoutes({ teams_auth: { status: "succeeded", result: { operation: "teams_auth", region: "amer", authenticated: true } } }, created),
  );

  await userEvent.click(screen.getByRole("button", { name: "Act" }));

  await waitFor(() => expect(toast.success).toHaveBeenCalledWith("Signed in to Teams for Team chats"));
  expect(created).toEqual([{ device_id: "dev-1", source_id: "src-teams", source_type: "teams", operation: "teams_auth", payload: { region: "amer" } }]);
  expect(router.state.location.pathname).toBe("/sources");
});

test("a Jira token sign-in opens the connection step, where a token is entered", async () => {
  const jira = makeSource({ id: "src-jira", type: "jira", config: { base_url: "https://jira.example.com", auth_mode: "pat", pat_configured: true } });
  const { calls } = renderAction(jira, "sign_in");

  await userEvent.click(screen.getByRole("button", { name: "Act" }));

  expect(screen.getByRole("status", { name: "Location" })).toHaveTextContent("/sources/src-jira/settings?step=connection");
  expect(calls.some((request) => request.method === "POST")).toBe(false);
});

test("a Confluence sign-in opens the connection step, where a token is entered", async () => {
  renderAction(makeSource({ connection_status: { state: "action_required", reason: "authentication" } }), "sign_in");

  await userEvent.click(screen.getByRole("button", { name: "Act" }));

  expect(screen.getByRole("status", { name: "Location" })).toHaveTextContent("/sources/src-wiki/settings?step=connection");
});

test("Use the repository opens a new GitHub repository source for the site, where the site's source runs", async () => {
  const site = makeSource({
    id: "src-docs",
    type: "documentation_website",
    config: { base_url: "https://pages.github.example.test/acme/handbook/" },
    execution: {
      kind: "local_agent",
      operation: "document_acquisition",
      credential_site: null,
      device: { id: "dev-1", name: "Laptop", state: "online", not_ready: [], installed_version: "0.2.0", required_version: "0.2.0", credential: "secret", token: null },
    },
  });
  renderAction(site, "use_repository", {}, "https://github.example.test/acme/handbook");

  await userEvent.click(screen.getByRole("button", { name: "Act" }));

  const location = new URL(screen.getByRole("status", { name: "Location" }).textContent ?? "", "https://admin.example.test");
  expect(location.pathname).toBe("/sources/new/github_repo");
  expect(Object.fromEntries(location.searchParams)).toEqual({
    repo_url: "https://github.example.test/acme/handbook",
    page_url: "https://pages.github.example.test/acme/handbook/",
    executor: "device",
    device: "dev-1",
  });
});

/** jsdom reports attempts to leave the app without changing its address. */
function watchPageNavigation() {
  const console = (globalThis as unknown as { jsdom: { virtualConsole: {
    on(event: string, listener: (error: Error) => void): void;
    off(event: string, listener: (error: Error) => void): void;
  } } }).jsdom.virtualConsole;
  const attempts: string[] = [];
  const record = (error: Error) => {
    if (error.message.includes("navigation")) attempts.push(error.message);
  };
  console.on("jsdomError", record);
  onTestFinished(() => console.off("jsdomError", record));
  return attempts;
}

test.each(ACTIONS)("performs %s without leaving the app", async (action) => {
  const attempts = watchPageNavigation();
  const source = makeSource();
  const { router, calls } = renderAction(source, action);

  await userEvent.click(screen.getByRole("button", { name: "Act" }));

  switch (action) {
    case "retry":
    case "sync_now":
      await waitFor(() => expect(calls.filter((r) => r.method === "POST").map((r) => new URL(r.url).pathname))
        .toEqual(["/api/v1/sources/src-wiki/sync"]));
      break;
    case "view_details":
      expect(onViewDetails).toHaveBeenCalledExactlyOnceWith(source);
      break;
    case "update_device":
      expect(onUpdateDevice).toHaveBeenCalledExactlyOnceWith(source);
      break;
    case "use_repository":
      expect(router.state.location.pathname).toBe("/sources/new/github_repo");
      break;
    default: {
      const step = { sign_in: "connection", configure: "connection", configure_scope: "scope" }[action];
      expect(router.state.location.pathname).toBe("/sources/src-wiki/settings");
      expect(router.state.location.search).toBe(`?step=${step}`);
    }
  }
  expect(attempts).toEqual([]);
});

/** A source's row menu wired to the Process again dialog, as the Sources page wires them. */
function ProcessAgainHarness({ source, row: overrides }: { source: Source; row?: Partial<SourceRow> }) {
  const actions = useSourceActions({ onViewDetails: () => undefined, onUpdateDevice: () => undefined });
  const [pending, setPending] = useState<{ source: Source; ways: readonly ProcessAgainWay[] } | null>(null);
  const row: SourceRow = {
    key: source.id,
    source,
    memoryCount: 0,
    activity: undefined,
    readiness: null,
    attention: null,
    failedItems: null,
    ...overrides,
  };
  const ignore = () => undefined;
  return (
    <>
      <SourceRowActions
        row={row}
        actions={actions}
        onViewDetails={ignore}
        onDelete={ignore}
        onProcessAgain={(pendingSource, ways) => setPending({ source: pendingSource, ways })}
        onChangeAccess={ignore}
      />
      <ProcessAgainDialog source={pending?.source ?? null} ways={pending?.ways ?? []} onOpenChange={(open) => !open && setPending(null)} />
    </>
  );
}

function renderProcessAgain(source: Source, row?: Partial<SourceRow>) {
  return renderRoutes([{ path: "*", element: <ProcessAgainHarness source={source} row={row} /> }], {
    path: "/sources",
    api: {
      "POST /api/v1/sources/src-wiki/reprocess": () => ({
        source_id: "src-wiki",
        units: [{ document_id: "doc-1", available: true }],
        available_unit_count: 1,
        unavailable_unit_count: 0,
        estimated_model_calls: 12,
      }),
      "POST /api/v1/sources/src-wiki/force-resync": () => ({
        ok: true,
        message: "Sync enqueued",
        source_id: "src-wiki",
        run_id: "run-9",
        status: "pending",
        created_at: "2026-10-24T00:00:00Z",
        coalesced: false,
      }),
    },
  });
}

test("Reading the whole source again is a choice in Process again that names its model cost", async () => {
  const { calls } = renderProcessAgain(makeSource());

  await userEvent.click(screen.getByRole("button", { name: "More actions for Payroll wiki" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Process again…" }));

  const dialog = await screen.findByRole("dialog", { name: "Process Payroll wiki again" });
  expect(within(dialog).getByRole("radio", { name: /Process the documents again/ })).toBeChecked();
  const full = within(dialog).getByRole("radio", { name: /Read the whole source again/ });
  expect(dialog).toHaveTextContent("unchanged ones included");
  expect(dialog).toHaveTextContent("as many model calls as the first sync");
  await userEvent.click(full);
  expect(calls.some((request) => new URL(request.url).pathname.endsWith("/force-resync"))).toBe(false);

  await userEvent.click(within(dialog).getByRole("button", { name: "Read source again" }));

  await waitFor(() => expect(toast.success).toHaveBeenCalledWith("Reading all of Payroll wiki again"));
  expect(
    calls.filter((request) => new URL(request.url).pathname.endsWith("/force-resync")).map((request) => request.method),
  ).toEqual(["POST"]);
});

test("Process again offers only stored documents without can_force_resync", async () => {
  renderProcessAgain(makeSource({ capabilities: { ...makeSource().capabilities!, can_force_resync: false } }));

  await userEvent.click(screen.getByRole("button", { name: "More actions for Payroll wiki" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Process again…" }));

  const dialog = await screen.findByRole("dialog", { name: "Process Payroll wiki again" });
  expect(within(dialog).getByRole("radio", { name: /Process the documents again/ })).toBeChecked();
  expect(within(dialog).queryByRole("radio", { name: /Read the whole source again/ })).not.toBeInTheDocument();
});

test("Process again waits while the source is paused", async () => {
  renderProcessAgain(makeSource({ status: "paused" }));

  await userEvent.click(screen.getByRole("button", { name: "More actions for Payroll wiki" }));

  expect(await screen.findByRole("menuitem", { name: "Process again…" })).toHaveAttribute("aria-disabled", "true");
});

test("Process again offers only the whole source to a viewer who cannot configure it, with no document count", async () => {
  const { calls } = renderProcessAgain(makeSource({ capabilities: { ...makeSource().capabilities!, can_configure: false } }));

  await userEvent.click(screen.getByRole("button", { name: "More actions for Payroll wiki" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Process again…" }));

  const dialog = await screen.findByRole("dialog", { name: "Process Payroll wiki again" });
  expect(within(dialog).getByRole("radio", { name: /Read the whole source again/ })).toBeChecked();
  expect(within(dialog).queryByRole("radio", { name: /Process the documents again/ })).not.toBeInTheDocument();
  await userEvent.click(within(dialog).getByRole("button", { name: "Read source again" }));

  await waitFor(() => expect(toast.success).toHaveBeenCalledWith("Reading all of Payroll wiki again"));
  expect(calls.map((request) => new URL(request.url).pathname)).not.toContain("/api/v1/sources/src-wiki/reprocess");
});

test("Process again starts from the default choice each time it opens", async () => {
  renderProcessAgain(makeSource());

  await userEvent.click(screen.getByRole("button", { name: "More actions for Payroll wiki" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Process again…" }));
  let dialog = await screen.findByRole("dialog", { name: "Process Payroll wiki again" });
  await userEvent.click(within(dialog).getByRole("radio", { name: /Read the whole source again/ }));
  await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());

  await userEvent.click(screen.getByRole("button", { name: "More actions for Payroll wiki" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Process again…" }));
  dialog = await screen.findByRole("dialog", { name: "Process Payroll wiki again" });
  expect(within(dialog).getByRole("radio", { name: /Process the documents again/ })).toBeChecked();
});

test("the menu leaves out Sync now while the row's button syncs", async () => {
  renderProcessAgain(makeSource());

  expect(screen.getByRole("button", { name: "Sync now" })).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "More actions for Payroll wiki" }));

  expect(await screen.findByRole("menuitem", { name: "Process again…" })).toBeInTheDocument();
  expect(screen.queryByRole("menuitem", { name: "Sync now" })).not.toBeInTheDocument();
});

test("the menu keeps Sync now when the row's button runs another fix", async () => {
  renderProcessAgain(makeSource(), {
    attention: { reason: "configuration_required", title: "Finish setup", detail: "", action: "configure", actionLabel: "Configure" },
  });

  await userEvent.click(screen.getByRole("button", { name: "More actions for Payroll wiki" }));

  expect(await screen.findByRole("menuitem", { name: "Sync now" })).toBeInTheDocument();
});

test("the menu offers Stop sync for a running sync when the row's button runs the source's fix", async () => {
  renderProcessAgain(makeSource(), {
    activity: { state: "active" },
    attention: { reason: "configuration_required", title: "Finish setup", detail: "", action: "configure", actionLabel: "Configure" },
  });

  expect(screen.getByRole("button", { name: "Configure" })).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "More actions for Payroll wiki" }));

  expect(await screen.findByRole("menuitem", { name: "Stop sync" })).toBeInTheDocument();
});

test.each(["teams", "jira"])("a direct %s sign-in cannot bypass a browser prerequisite", async (type) => {
  const source = makeSource({
    ...TEAMS, type,
    execution: {
      kind: "local_agent",
      operation: type === "teams" ? "teams_sync" : "document_acquisition",
      credential_site: null,
      browser: type === "teams" ? { online: 1, capable: 0, unknown: 0, missing_chrome: 1, missing_playwright: 0 } : null,
      device: type === "jira" ? {
        id: "dev-1", state: "online", name: "Desktop", credential: "browser_session", not_ready: [], token: null,
        installed_version: "0.8.0", required_version: "0.8.0", browser: { playwright: false, cookie_reader: false, chrome: "available" },
      } : null,
    },
  });
  const { calls, router } = renderAction(source, "sign_in", setupJobRoutes({}));
  await userEvent.click(screen.getByRole("button", { name: "Act" }));
  expect(router.state.location.search).toBe("?step=connection");
  expect(calls.some((request) => request.method === "POST")).toBe(false);
});

test("direct Teams sign-in checks live reports even when the source has no summary", async () => {
  const { calls, router } = renderAction(TEAMS, "sign_in", {
    "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([makeDevice({
      browser: { playwright: false, cookie_reader: true, chrome: "available" },
    })]),
  });
  await userEvent.click(screen.getByRole("button", { name: "Act" }));
  await waitFor(() => expect(router.state.location.search).toBe("?step=connection"));
  expect(calls.some((request) => request.method === "POST")).toBe(false);
});
