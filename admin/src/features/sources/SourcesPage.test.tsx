import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLocation } from "react-router-dom";
import { afterEach, expect, test, vi } from "vitest";
import { toast } from "sonner";
import { STANDALONE_TARGET, type WorkspaceTarget } from "@/api";
import { OSS_EDITION_ROUTE, errorResponse, type Route } from "@/test/fakeApi";
import { makeOverview, makeSourceHealth } from "@/test/evaluationFixtures";
import { renderRoutes } from "@/test/renderRoutes";
import { makeDevice, makeFailedItem, makeLocalAgentJob, makeLocalSyncStatus, makeScopeTransition, makeSource } from "@/test/sourceFixtures";
import { SourcesPage } from "./SourcesPage";

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const RETRY_DELAY_MS = 60 * 60_000;

function CurrentLocation() {
  const location = useLocation();
  return <output aria-label="Location">{`${location.pathname}${location.search}`}</output>;
}

function renderPage(
  sources = [makeSource(), makeSource({ id: "src-jira", type: "jira", name: "Payroll Jira", project_binding: null })],
  routes: Record<string, Route> = {},
  workspace?: WorkspaceTarget,
) {
  const api: Record<string, Route> = {
    "GET /api/v1/sources": () => ({ data: sources }),
    "GET /api/v1/projects": () => ({ data: [{ id: "p1", key: "PAY", name: "Payroll" }], can_manage: true }),
    "GET /api/v1/genes": () => [
      { name: "confluence", display_name: "Confluence" },
      { name: "jira", display_name: "Jira" },
    ],
    "GET /api/v1/source-list/preferences": () => ({ sort_mode: "name" }),
    "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus(),
    "GET /api/v1/local-agent/jobs/current": () => ({ data: [] }),
    [`GET ${workspace?.resourceBaseUrl ?? "/api/v1"}/agent-evaluations/online-overview`]: () => makeOverview({ sources: [] }),
    ...Object.fromEntries(sources.map(({ id }) => [
      `GET /api/v1/sources/${id}/memory-generation`, () => ({ source_id: id, enabled: true }),
    ])),
    "POST /api/v1/sources/src-wiki/sync": () => ({ status: "pending", run_id: "run-2" }),
    ...routes,
  };
  return renderRoutes([{ path: "/sources", element: <SourcesPage /> }, { path: "*", element: <CurrentLocation /> }], {
    path: "/sources",
    api,
    workspace,
  });
}

test("groups related sources without treating ungrouped ones as problems", async () => {
  renderPage();

  const table = await screen.findByRole("table", { name: "Sources" });
  expect(await within(table).findByText("Payroll wiki")).toBeInTheDocument();
  expect(within(table).getByText("Payroll")).toBeInTheDocument();
  expect(within(table).getByText("Other sources")).toBeInTheDocument();
  expect(within(table).getByText("Payroll Jira")).toBeInTheDocument();

  expect(screen.queryByRole("region", { name: "Needs you" })).not.toBeInTheDocument();
});

test("searching by project name keeps all its sources regardless of their names", async () => {
  renderPage([
    makeSource({ name: "Runbooks" }),
    makeSource({ id: "src-jira", name: "Tickets", type: "jira" }),
    makeSource({ id: "src-site", name: "Other docs", project_binding: null }),
  ], OSS_EDITION_ROUTE);
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.type(await screen.findByRole("searchbox", { name: "Search sources or projects" }), "Payroll");
  expect(within(table).getByText("Runbooks")).toBeInTheDocument();
  expect(within(table).getByText("Tickets")).toBeInTheDocument();
  expect(within(table).queryByText("Other docs")).not.toBeInTheDocument();
});

test("OSS keeps a first ungrouped source flat, ready to sync, with project management under Sources", async () => {
  renderPage([makeSource({ project_binding: null })], {
    ...OSS_EDITION_ROUTE,
    "GET /api/v1/projects": () => ({ data: [{ id: "shared", key: "SHARED", name: "Shared" }], can_manage: true }),
  });
  const table = await screen.findByRole("table", { name: "Sources" });
  expect(await within(table).findByRole("button", { name: "Sync now" })).toBeInTheDocument();
  expect(within(table).getAllByRole("row")).toHaveLength(2);
  expect(screen.getByRole("searchbox", { name: "Search sources" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Needs you" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Manage projects" })).toHaveAttribute("href", "/projects");
  await userEvent.click(within(table).getByText("Payroll wiki"));
  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  expect(within(drawer).queryByText("Project")).not.toBeInTheDocument();
});

test("a workspace of one leaves out who can use each source", async () => {
  renderPage([makeSource({ access_policy: "private" })]);

  const table = await screen.findByRole("table", { name: "Sources" });
  expect(within(table).queryByRole("columnheader", { name: "Access" })).not.toBeInTheDocument();
  expect(within(table).queryByText("Only me")).not.toBeInTheDocument();
  await userEvent.click(await within(table).findByText("Payroll wiki"));
  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  expect(within(drawer).queryByText("Access")).not.toBeInTheDocument();
});

test("a server with the Memory module counts each source's memories", async () => {
  renderPage([makeSource({ memory_count: 42 })]);

  const table = await screen.findByRole("table", { name: "Sources" });
  expect(await within(table).findByRole("columnheader", { name: "Memories" })).toBeInTheDocument();
});

test("an open-source server, which has no Memory module, counts no memories", async () => {
  renderPage([makeSource({ memory_count: 42 })], OSS_EDITION_ROUTE);

  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByText("Payroll wiki"));
  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  expect(within(table).queryByRole("columnheader", { name: "Memories" })).not.toBeInTheDocument();
  expect(within(drawer).getByText("Items synced")).toBeInTheDocument();
  expect(within(drawer).queryByText("Memories")).not.toBeInTheDocument();
  expect(screen.queryByText(/memor/i)).not.toBeInTheDocument();
});

test("an open-source server offers no pipeline checks and reads no evaluation health", async () => {
  const { calls } = renderPage([makeSource()], OSS_EDITION_ROUTE);

  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "More actions for Payroll wiki" }));
  expect(await screen.findByRole("menuitem", { name: "Delete source" })).toBeInTheDocument();
  expect(screen.queryByRole("menuitem", { name: "Pipeline checks" })).not.toBeInTheDocument();
  expect(calls.some((call) => call.url.includes("/agent-evaluations/"))).toBe(false);
});

test("a shared workspace shows who can use each source", async () => {
  renderPage([makeSource({ access_policy: "private" })], {}, { ...STANDALONE_TARGET, shared: true });

  const table = await screen.findByRole("table", { name: "Sources" });
  expect(within(table).getByRole("columnheader", { name: "Access" })).toBeInTheDocument();
  await userEvent.click(await within(table).findByText("Payroll wiki"));
  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  expect(within(drawer).getByText("Access")).toBeInTheDocument();
  expect(within(drawer).getByText("Only me")).toBeInTheDocument();
});

test("a synced source's drawer keeps its sync status, last sync and schedule", async () => {
  renderPage([makeSource()]);

  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByText("Payroll wiki"));
  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  expect(within(drawer).getByRole("heading", { name: "Sync" })).toBeInTheDocument();
  for (const text of ["Status", "Last sync", "Schedule"]) {
    expect(within(drawer).getByText(text)).toBeInTheDocument();
  }
});

test("Add source opens the type picker in the app", async () => {
  renderPage();
  await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(screen.getByRole("button", { name: "Add source" }));
  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent(/^\/sources\/new$/);
});

const REPO_OVER_LIMIT = makeSource({
  id: "src-repo",
  type: "github_repo",
  name: "Payroll repo",
  sync: {
    status: "failed",
    run_id: "run-9",
    started_at: "2026-09-29T10:58:00Z",
    finished_at: "2026-09-29T11:00:00Z",
    error_message: "GitHub Repository discovery matched 600 files, exceeding max_files=500",
    progress: null,
  },
});

test.each([
  ["Configure in the menu", undefined, "/sources/src-wiki/settings"],
  ["Configure", [makeSource({ connection_status: { state: "action_required", reason: "configuration" } })], "/sources/src-wiki/settings?step=connection"],
  ["Configure file scope", [REPO_OVER_LIMIT], "/sources/src-repo/settings?step=scope"],
])("%s opens the source's settings in the app", async (entry, sources, target) => {
  renderPage(sources);

  const table = await screen.findByRole("table", { name: "Sources" });
  if (entry === "Configure in the menu") {
    await userEvent.click(await within(table).findByRole("button", { name: "More actions for Payroll wiki" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: /^Configure$/ }));
  } else {
    await userEvent.click(within(await screen.findByRole("region", { name: "Needs you" })).getByRole("button", { name: entry }));
  }

  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent(target);
});

test("Sync now starts a sync for that source", async () => {
  const { calls } = renderPage([makeSource()]);
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "Sync now" }));

  await vi.waitFor(() => expect(calls.some((request) => request.method === "POST")).toBe(true));
  const syncCall = calls.find((request) => request.method === "POST")!;
  expect(new URL(syncCall.url).pathname).toBe("/api/v1/sources/src-wiki/sync");
  expect(await syncCall.clone().json()).toEqual({ dry_run: false, force_full_sync: false });
});

test.each(["row", "card", "drawer"])("Jira Sign in from the %s starts authentication without leaving V2", async (entry) => {
  const source = makeSource({
    id: "src-jira",
    type: "jira",
    name: "Payroll Jira",
    config: { base_url: "https://jira.example.invalid", auth_mode: "browser_cookie" },
    connection_status: { state: "action_required", reason: "authentication" },
  });
  const { calls, router } = renderPage([source], {
    "POST /api/v1/local-agent/jobs": () => ({ job_id: "laj-auth", status: "queued" }),
    "GET /api/cloud/local-agent/jobs/laj-auth": () => ({ job_id: "laj-auth", status: "succeeded", result: {} }),
  });
  const table = await screen.findByRole("table", { name: "Sources" });
  if (entry === "drawer") await userEvent.click(await within(table).findByText("Payroll Jira"));
  const surface = entry === "row" ? table : entry === "card"
    ? await screen.findByRole("region", { name: "Needs you" })
    : await screen.findByRole("dialog", { name: "Payroll Jira" });
  await userEvent.click(await within(surface).findByRole("button", { name: "Sign in" }));

  await vi.waitFor(() => expect(calls.some((request) => request.method === "POST")).toBe(true));
  const authCall = calls.find((request) => request.method === "POST")!;
  expect(new URL(authCall.url).pathname).toBe("/api/v1/local-agent/jobs");
  expect(await authCall.clone().json()).toMatchObject({
    source_id: "src-jira",
    source_type: "jira",
    device_id: "dev-1",
    operation: "credential_check",
    payload: {},
  });
  expect(router.state.location.pathname).toBe("/sources");
  await vi.waitFor(() => expect(toast.success).toHaveBeenCalledWith("Signed in to Payroll Jira"));
});

function expiredJira() {
  return makeSource({
    id: "src-jira", type: "jira", name: "Payroll Jira",
    config: { base_url: "https://jira.example.invalid", auth_mode: "browser_cookie" },
    connection_status: { state: "action_required", reason: "authentication" },
  });
}

test("waits for durable Jira authentication and refreshes readiness in the selected Cloud workspace", async () => {
  let complete!: (value: unknown) => void;
  let signedIn = false;
  const { calls } = renderPage([], {
    "GET /api/cloud/workspaces/team_alpha/v1/sources": () => ({ data: [signedIn
      ? { ...expiredJira(), connection_status: { state: "ready", reason: null } } : expiredJira()] }),
    "GET /api/cloud/workspaces/team_alpha/v1/projects": () => ({ data: [], can_manage: true }),
    "GET /api/cloud/workspaces/team_alpha/v1/genes": () => [{ name: "jira", display_name: "Jira" }],
    "GET /api/cloud/workspaces/team_alpha/v1/source-list/preferences": () => ({ sort_mode: "name" }),
    "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus(),
    "GET /api/cloud/workspaces/team_alpha/v1/local-agent/jobs/current": () => ({ data: [] }),
    "POST /api/cloud/workspaces/team_alpha/v1/local-agent/jobs": () => ({ job_id: "laj-auth", status: "queued" }),
    "GET /api/cloud/local-agent/jobs/laj-auth": () => new Promise((resolve) => { complete = resolve; }),
  }, {
    resourceBaseUrl: "/api/cloud/workspaces/team_alpha/v1",
    workspaceId: "team_alpha",
    shared: true,
  });
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "Sign in" }));
  expect(await within(table).findByRole("button", { name: "Waiting for sign-in…" })).toBeDisabled();
  expect(screen.getAllByRole("button", { name: "Waiting for sign-in…" }).every((button) => button.hasAttribute("disabled"))).toBe(true);
  expect(toast.success).not.toHaveBeenCalled();
  await vi.waitFor(() => expect(complete).toBeTypeOf("function"));
  signedIn = true;
  complete({ job_id: "laj-auth", status: "succeeded", result: {} });
  await vi.waitFor(() => expect(toast.success).toHaveBeenCalledWith("Signed in to Payroll Jira"));
  await within(table).findByRole("button", { name: "Sync now" });
  expect(calls.filter((request) => request.method === "POST")).toHaveLength(1);
});

test.each(["daemon", "job", "permission", "timeout"])("reports %s failure without claiming Jira sign-in succeeded", async (failure) => {
  const { calls } = renderPage([expiredJira()], {
    "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus(failure === "daemon" ? [] : [makeDevice()]),
    "POST /api/v1/local-agent/jobs": () => failure === "permission"
      ? errorResponse(403, "local_agent_job_forbidden") : { job_id: "laj-auth", status: "queued" },
    "GET /api/cloud/local-agent/jobs/laj-auth": () => {
      if (failure === "timeout") throw new DOMException("Timed out", "TimeoutError");
      return { job_id: "laj-auth", status: "failed", result: { error: "principal_changed" } };
    },
  });
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "Sign in" }));
  await vi.waitFor(() => expect(toast.error).toHaveBeenCalledWith("Jira sign-in failed", {
    description: failure === "daemon" ? "Open Configure for sign-in steps, or start local sync and try again."
      : failure === "timeout" ? "Still waiting for sign-in. Check the browser on your computer, then try again."
      : failure === "job" ? "Signed in with a different account. Use the account this source was set up with, then try again."
        : "You do not have permission to renew this connection. Ask a workspace admin for help.",
  }));
  expect(toast.success).not.toHaveBeenCalled();
  if (failure === "daemon") expect(calls.some((request) => request.method === "POST")).toBe(false);
  expect(within(table).getByRole("button", { name: "Sign in" })).toBeEnabled();
});

test("retrying a failed status request resumes the admitted sign-in job", async () => {
  let statusReads = 0;
  const { calls } = renderPage([expiredJira()], {
    "POST /api/v1/local-agent/jobs": () => ({ job_id: "laj-auth", status: "queued" }),
    "GET /api/cloud/local-agent/jobs/laj-auth": () => ++statusReads === 1
      ? errorResponse(503, "Service unavailable") : { job_id: "laj-auth", status: "succeeded", result: {} },
  });
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "Sign in" }));
  await vi.waitFor(() => expect(toast.error).toHaveBeenCalled());
  await userEvent.click(within(table).getByRole("button", { name: "Sign in" }));
  await vi.waitFor(() => expect(toast.success).toHaveBeenCalled());
  expect(calls.filter((request) => request.method === "POST")).toHaveLength(1);
  expect(statusReads).toBe(2);
});

function incompleteSource(index: number) {
  return makeSource({ id: `src-jira-${index}`, type: "jira", name: `Jira ${index}`, connection_status: { state: "action_required", reason: "configuration" } });
}

test("View all shows every source that needs the user when the cards cannot", async () => {
  const scrollIntoView = vi.fn();
  Element.prototype.scrollIntoView = scrollIntoView;
  renderPage([makeSource(), ...[1, 2, 3, 4].map(incompleteSource)]);

  const needsYou = await screen.findByRole("region", { name: "Needs you" });
  expect(within(needsYou).getAllByRole("button", { name: "Configure" })).toHaveLength(3);
  await userEvent.type(screen.getByRole("searchbox", { name: /^Search sources/ }), "Payroll");
  await userEvent.click(within(needsYou).getByRole("button", { name: "View all 4" }));

  const table = screen.getByRole("table", { name: "Sources" });
  expect(screen.getByRole("searchbox", { name: /^Search sources/ })).toHaveValue("");
  for (const index of [1, 2, 3, 4]) expect(within(table).getByText(`Jira ${index}`)).toBeInTheDocument();
  expect(within(table).queryByText("Payroll wiki")).not.toBeInTheDocument();
  expect(scrollIntoView).toHaveBeenCalled();
});

test("does not offer View all when every source that needs the user has a card", async () => {
  renderPage([makeSource(), ...[1, 2, 3].map(incompleteSource)]);
  const needsYou = await screen.findByRole("region", { name: "Needs you" });
  expect(within(needsYou).queryByRole("button", { name: /View all/ })).not.toBeInTheDocument();
});

test("Retry now starts the waiting server run instead of a new sync", async () => {
  const waiting = makeSource({
    sync: {
      status: "pending",
      run_id: "ssr-waiting",
      started_at: null,
      finished_at: null,
      error_message: "Rate limit exceeded",
      progress: null,
      next_attempt_at: new Date(Date.now() + RETRY_DELAY_MS).toISOString(),
    },
  });
  const { calls } = renderPage([waiting]);
  const table = await screen.findByRole("table", { name: "Sources" });
  expect(await within(table).findByText("Waiting to retry")).toBeInTheDocument();
  await userEvent.click(within(table).getByRole("button", { name: "Retry now" }));

  await vi.waitFor(() => expect(calls.some((request) => request.method === "POST")).toBe(true));
  const retryCall = calls.find((request) => request.method === "POST")!;
  expect(new URL(retryCall.url).pathname).toBe("/api/v1/sources/src-wiki/sync");
  expect(await retryCall.clone().json()).toEqual({
    dry_run: false,
    force_full_sync: false,
    retry_target: { execution_kind: "source_sync_run", execution_id: "ssr-waiting" },
  });
});

test("Retry now starts the waiting local sync job on the user's device", async () => {
  const teams = makeSource({
    id: "src-teams",
    type: "teams",
    name: "Team chats",
    sync: null,
    execution: { kind: "local_agent", operation: "teams_sync", credential_site: null },
  });
  const job = makeLocalAgentJob({
    job_id: "laj-waiting",
    status: "queued",
    next_attempt_at: new Date(Date.now() + RETRY_DELAY_MS).toISOString(),
  });
  const { calls } = renderPage([teams], {
    "GET /api/v1/local-agent/jobs/current": () => ({ data: [job] }),
    "POST /api/v1/local-agent/jobs": () => ({ job_id: "laj-waiting", status: "queued", coalesced: true }),
  });
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "Retry now" }));

  await vi.waitFor(() => expect(calls.some((request) => request.method === "POST")).toBe(true));
  const retryCall = calls.find((request) => request.method === "POST")!;
  expect(new URL(retryCall.url).pathname).toBe("/api/v1/local-agent/jobs");
  expect(await retryCall.clone().json()).toMatchObject({ source_id: "src-teams", retry_job_id: "laj-waiting" });
});

test("a failed or retrying local sync says why in the list, with the error on hover", async () => {
  const local = { kind: "local_agent", operation: "document_acquisition", credential_site: null } as const;
  const jira = makeSource({ id: "src-jira", type: "jira", name: "Payroll Jira", sync: null, execution: local });
  const repo = makeSource({ id: "src-repo", type: "github_repo", name: "Runbooks", sync: null, execution: local });
  const forbidden = "Client error '403 Forbidden' for url 'https://jira.example.com/rest/api/2/myself'\n"
    + "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/403";
  const unreachable = "GitHub request failed to reach https://github.example.com/api/v3/repos/acme/runbooks/commits/main "
    + "after 4 attempts (ConnectError)";
  renderPage([jira, repo], {
    "GET /api/v1/local-agent/jobs/current": () => ({
      data: [
        makeLocalAgentJob({ job_id: "laj-jira", source_id: "src-jira", status: "failed", last_error: forbidden }),
        makeLocalAgentJob({
          job_id: "laj-repo",
          source_id: "src-repo",
          status: "queued",
          last_error: unreachable,
          next_attempt_at: new Date(Date.now() + RETRY_DELAY_MS).toISOString(),
        }),
      ],
    }),
  });
  const table = await screen.findByRole("table", { name: "Sources" });

  const refused = await within(table).findByText(/The source denied access/);
  expect(refused).toHaveAttribute(
    "title",
    "The source denied access (403 Forbidden). Check that the account or token used for it can read what this source syncs, then retry."
      + "\n\nError: Client error '403 Forbidden' for url 'https://jira.example.com/rest/api/2/myself'",
  );
  const waiting = within(table).getByText(/could not be reached from this device/);
  expect(waiting.textContent).toMatch(/^Next retry .*Check your network or VPN, then retry\.$/);
  expect(waiting.getAttribute("title")).toContain(`Error: ${unreachable}`);
});

test("a queued sync shows as queued, not as syncing", async () => {
  const queued = makeSource({
    sync: { status: "pending", run_id: "ssr-queued", started_at: null, finished_at: null, error_message: null, progress: null },
  });
  renderPage([queued]);
  const table = await screen.findByRole("table", { name: "Sources" });
  expect(await within(table).findByRole("button", { name: "Sync queued" })).toBeDisabled();
});

test("Pipeline checks opens the source on the Evaluation page", async () => {
  const { router } = renderPage([makeSource()]);
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "More actions for Payroll wiki" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: /Pipeline checks/ }));

  expect(router.state.location.pathname).toBe("/evaluation");
  expect(router.state.location.search).toBe("?source_id=src-wiki");
});

test("the drawer lists each failed item with its step and reason, and Sync is its retry", async () => {
  const source = makeSource({
    sync: {
      status: "partial", run_id: "run-1", started_at: null, finished_at: "2026-09-29T11:00:00Z", error_message: null, progress: null,
    },
    failed_items: {
      count: 2,
      retrying_after_upgrade: 0,
      items: [
        makeFailedItem(),
        makeFailedItem({ document_id: "doc-2", title: "Leave policy", stage: "derivation", message: "Model output was invalid" }),
      ],
    },
  });
  renderPage([source]);

  const needsYou = await screen.findByRole("region", { name: "Needs you" });
  expect(within(needsYou).getByText("Some items failed (2)")).toBeInTheDocument();
  await userEvent.click(within(needsYou).getByRole("button", { name: "View details" }));

  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  await userEvent.click(within(drawer).getByRole("button", { name: "View details" }));
  expect(within(drawer).getByRole("region", { name: "Sync details" })).toHaveFocus();
  const section = within(drawer).getByRole("heading", { name: "Some items failed (2)" }).closest("section")!;
  expect(within(section).getByText("Payroll FAQ")).toBeInTheDocument();
  expect(within(section).getByText("Reading:")).toBeInTheDocument();
  expect(within(section).getByText("403 Forbidden")).toBeInTheDocument();
  expect(within(section).getByText("Creating memories:")).toBeInTheDocument();
  expect(within(section).getByText(/Syncing this source retries every failed item/)).toBeInTheDocument();
  expect(within(drawer).queryByRole("button", { name: /^Retry/ })).not.toBeInTheDocument();
  expect(within(drawer).getByRole("button", { name: "Sync now" })).toBeEnabled();
});

test("View details focuses the synced page and names the missing attachment", async () => {
  renderPage([makeSource({
    attachment_warnings: {
      count: 1, retrying_after_upgrade: 0,
      items: [makeFailedItem({ stage: "attachment", message: "The page synced, but Apive could not find “chart.png”." })],
    },
  })]);
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "View details" }));
  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  expect(within(drawer).queryByText(/Some items failed/)).toBeNull();
  await userEvent.click(within(drawer).getByRole("button", { name: "View details" }));
  const details = within(drawer).getByRole("region", { name: "Sync details" });
  expect(details).toHaveFocus();
  expect(details).toHaveTextContent("Payroll FAQ");
  expect(details).toHaveTextContent("chart.png");
});

test("a failed run has only one retry in the drawer", async () => {
  renderPage([makeSource({
    sync: { status: "failed", run_id: "run-1", started_at: null, finished_at: "2026-09-29T11:00:00Z", error_message: "Server unavailable", progress: null },
  })]);
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByText("Payroll wiki"));
  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  expect(within(drawer).getByRole("button", { name: "Retry" })).toBeEnabled();
  expect(within(drawer).queryByRole("button", { name: "Sync now" })).toBeNull();
});

test("a sync after an upgrade shows that it retries the items an earlier version failed", async () => {
  const source = makeSource({
    sync: { status: "running", run_id: "ssr-release", started_at: "2026-09-29T11:05:00Z", finished_at: null, error_message: null, progress: null },
    failed_items: {
      count: 3,
      retrying_after_upgrade: 2,
      items: [
        makeFailedItem({ retrying_after_upgrade: true }),
        makeFailedItem({ document_id: "doc-2", title: "Leave policy", retrying_after_upgrade: true }),
        makeFailedItem({ document_id: "doc-3", title: "Holiday calendar", release: "1.5.0" }),
      ],
    },
  });
  renderPage([source]);

  const table = await screen.findByRole("table", { name: "Sources" });
  expect(await within(table).findByText("Retrying 2 items after upgrade")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Needs you" })).not.toBeInTheDocument();

  await userEvent.click(within(table).getByText("Payroll wiki"));
  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  const notice = within(drawer).getByText("Retrying 2 items after upgrade").closest("[role=status]");
  expect(notice).toHaveTextContent("Apive was upgraded");
  expect(within(drawer).getAllByText("Retrying")).toHaveLength(2);
});

function reprocessPosts(calls: Request[]) {
  return Promise.all(
    calls
      .filter((request) => request.method === "POST" && new URL(request.url).pathname.endsWith("/reprocess"))
      .map((request) => request.clone().json()),
  );
}

async function openReRead() {
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "More actions for Payroll wiki" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Process again…" }));
}

const QUEUED = {
  ok: true,
  message: "Reprocess enqueued",
  source_id: "src-wiki",
  run_id: "ssr-1",
  status: "pending",
  created_at: "2026-10-20T09:00:00Z",
  document_ids: [],
};

test("Process again says how many documents and model calls it takes, then processes the ones it can", async () => {
  const { calls } = renderPage([makeSource()], {
    "POST /api/v1/sources/src-wiki/reprocess": async (request: Request) =>
      (await request.clone().json()).dry_run
        ? {
            source_id: "src-wiki",
            units: [
              { document_id: "doc-1", available: true },
              { document_id: "doc-2", available: true },
              { document_id: "doc-3", available: false, reason: "stored_content_empty" },
            ],
            available_unit_count: 2,
            unavailable_unit_count: 1,
            estimated_model_calls: 940,
          }
        : QUEUED,
  });
  await openReRead();

  const dialog = await screen.findByRole("dialog", { name: "Process Payroll wiki again" });
  expect(within(dialog).getByRole("radio", { name: /Process the documents again/ })).toBeChecked();
  expect(await within(dialog).findByText(/2 documents, about 940 model calls/)).toBeInTheDocument();
  expect(dialog).toHaveTextContent("1 document can't be processed again and stay as they are.");
  await userEvent.click(within(dialog).getByRole("button", { name: "Process documents" }));

  await vi.waitFor(() => expect(toast.success).toHaveBeenCalledWith("Processing 2 documents of Payroll wiki again"));
  expect(await reprocessPosts(calls)).toEqual([
    { all_documents: true, dry_run: true },
    { document_ids: ["doc-1", "doc-2"], all_documents: false, dry_run: false },
  ]);
});

test("Process again still processes every document when the documents cannot be counted", async () => {
  const { calls } = renderPage([makeSource()], {
    "POST /api/v1/sources/src-wiki/reprocess": async (request: Request) =>
      (await request.clone().json()).dry_run ? errorResponse(504, "Gateway timeout") : QUEUED,
  });
  await openReRead();

  const dialog = await screen.findByRole("dialog", { name: "Process Payroll wiki again" });
  expect(await within(dialog).findByText(/^Couldn't count the documents and model calls/)).toBeInTheDocument();
  expect(dialog).toHaveTextContent("any that can't be processed show as failed items.");
  await userEvent.click(within(dialog).getByRole("button", { name: "Process documents" }));

  await vi.waitFor(() => expect(toast.success).toHaveBeenCalledWith("Processing Payroll wiki again"));
  expect((await reprocessPosts(calls)).at(-1)).toEqual({ all_documents: true, dry_run: false });
});

test.each([
  ["source_has_no_documents", "This source has no documents yet. Sync it first."],
  ["source_sync_not_supported", "source_sync_not_supported"],
])("Process again shows the refusal %s, offers no processing of the documents and starts on the whole source", async (code, shown) => {
  renderPage([makeSource()], {
    "POST /api/v1/sources/src-wiki/reprocess": () => errorResponse(409, code),
  });
  await openReRead();

  const dialog = await screen.findByRole("dialog", { name: "Process Payroll wiki again" });
  expect(await within(dialog).findByText(shown)).toBeInTheDocument();
  expect(within(dialog).getByRole("radio", { name: /Read the whole source again/ })).toBeChecked();
  await userEvent.click(within(dialog).getByRole("radio", { name: /Process the documents again/ }));
  expect(within(dialog).getByRole("button", { name: "Process documents" })).toBeDisabled();
});

test("Stop sync stops the running sync of a source, from its row and from its drawer", async () => {
  const running = makeSource({
    sync: { status: "running", run_id: "ssr-run", started_at: "2026-10-23T08:00:00Z", finished_at: null, error_message: null, progress: null },
  });
  const { calls } = renderPage([running], {
    "POST /api/v1/sources/src-wiki/sync/stop": () => ({
      source_id: "src-wiki", outcome: "stopping", run_id: "ssr-run", local_agent_job_ids: [],
    }),
  });
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "Stop sync" }));

  await vi.waitFor(() => expect(toast.success).toHaveBeenCalledWith("Stopping the sync of Payroll wiki"));
  const stopCall = calls.find((request) => request.method === "POST")!;
  expect(new URL(stopCall.url).pathname).toBe("/api/v1/sources/src-wiki/sync/stop");

  await userEvent.click(within(table).getByText("Payroll wiki"));
  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  expect(within(drawer).getByRole("button", { name: "Stop sync" })).toBeEnabled();
  expect(within(drawer).getByRole("button", { name: "Syncing" })).toBeDisabled();
});

test("Configure stays available during a sync, beside Pause, for someone who can configure the source", async () => {
  const running = makeSource({
    sync: { status: "running", run_id: "ssr-run", started_at: "2026-10-23T08:00:00Z", finished_at: null, error_message: null, progress: null },
  });
  renderPage([running]);
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "More actions for Payroll wiki" }));

  for (const name of [/^Configure$/, /Pause syncing/]) {
    const item = await screen.findByRole("menuitem", { name });
    expect(item).not.toHaveAttribute("aria-disabled", "true");
    expect(item).not.toHaveAttribute("data-disabled");
  }
});

test("someone who can pause a source but not sync it can still stop its sync", async () => {
  const base = makeSource();
  const running = makeSource({
    capabilities: { ...base.capabilities!, can_sync: false, can_configure: true },
    sync: { status: "running", run_id: "ssr-run", started_at: "2026-10-23T08:00:00Z", finished_at: null, error_message: null, progress: null },
  });
  renderPage([running], {});
  const table = await screen.findByRole("table", { name: "Sources" });

  expect(await within(table).findByRole("button", { name: "Stop sync" })).toBeEnabled();
});

test("a sync being stopped reads Stopping and a stopped one reads Stopped, not failed", async () => {
  const stopping = makeSource({
    sync: {
      status: "running", run_id: "ssr-run", started_at: "2026-10-23T08:00:00Z", finished_at: null, error_message: null,
      progress: null, stop_requested_at: "2026-10-23T08:01:00Z",
    },
  });
  const stopped = makeSource({
    id: "src-stopped",
    name: "Stopped wiki",
    sync: {
      status: "failed", run_id: "ssr-old", started_at: "2026-10-23T07:00:00Z", finished_at: "2026-10-23T07:01:00Z",
      error_message: "cancelled_by_user", progress: null,
    },
  });
  renderPage([stopping, stopped]);

  const table = await screen.findByRole("table", { name: "Sources" });
  expect(await within(table).findByRole("button", { name: "Stopping" })).toBeDisabled();
  expect(within(table).queryByRole("button", { name: "Stop sync" })).not.toBeInTheDocument();
  expect(within(table).getByText("Stopped")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Needs you" })).not.toBeInTheDocument();
});

const CONFLUENCE_SCHEMA = {
  fields: [{ key: "spaces", label: "Spaces", field_type: "text", choices: [], default: "", help_text: "", group: "content", order: 1, advanced: false }],
  groups: [],
};

async function openScopeChange(source = makeSource({ scope_transition: makeScopeTransition() }), routes: Record<string, Route> = {}) {
  const page = renderPage([source], {
    "GET /api/v1/genes/confluence/config-schema": () => CONFLUENCE_SCHEMA,
    "POST /api/v1/sources/src-wiki/scope-change-preview": () => ({
      outcome: "returns_to_previous_scope",
      open_transition: true,
      removes: source.scope_transition?.removes ?? "at_completion",
      refusal: null,
    }),
    ...routes,
  });
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByText("Payroll wiki"));
  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  const section = within(drawer).getByRole("heading", { name: "Scope change in progress" }).closest("section")!;
  return { ...page, drawer, section };
}

test("the drawer shows the scope change in progress: what it changes, how far it is, and what keeps it open", async () => {
  const { section } = await openScopeChange(
    makeSource({
      scope_transition: makeScopeTransition({
        failing_items: { count: 1, retrying_after_upgrade: 0, items: [makeFailedItem({ document_id: "page-3", title: "OPS runbook" })] },
      }),
    }),
  );

  expect(within(section).getByText("The last sync left it open")).toBeInTheDocument();
  expect(await within(section).findByText("Spaces")).toBeInTheDocument();
  expect(within(section).getByText("ENG")).toBeInTheDocument();
  expect(within(section).getByText("ENG, OPS")).toBeInTheDocument();
  expect(within(section).getByText("117 of 120 listed items synced under the new scope")).toBeInTheDocument();
  expect(within(section).getByText("1 failed item not yet synced under the change")).toBeInTheDocument();
  expect(within(section).getByText("OPS runbook")).toBeInTheDocument();
  expect(within(section).getByText("403 Forbidden")).toBeInTheDocument();
});

test("Restore the previous scope confirms, then saves the previous scope through the update route", async () => {
  const transition = makeScopeTransition();
  const { section, calls } = await openScopeChange(makeSource({ scope_transition: transition }), {
    "PUT /api/v1/sources/src-wiki": () => ({ ok: true, id: "src-wiki" }),
  });

  await userEvent.click(within(section).getByRole("button", { name: "Restore the previous scope" }));
  const confirm = await screen.findByRole("dialog", { name: "Restore the previous scope?" });
  expect(await within(confirm).findByText(/replaces the scope change in progress with a change back/)).toBeInTheDocument();
  expect(within(confirm).getByText(/Nothing the previous scope synced is removed/)).toBeInTheDocument();
  const preview = calls.find((request) => new URL(request.url).pathname.endsWith("/scope-change-preview"))!;
  expect(await preview.clone().json()).toEqual({ config: transition.restore_config });
  await userEvent.click(within(confirm).getByRole("button", { name: "Restore" }));

  await vi.waitFor(() => expect(calls.some((request) => request.method === "PUT")).toBe(true));
  const save = calls.find((request) => request.method === "PUT")!;
  expect(new URL(save.url).pathname).toBe("/api/v1/sources/src-wiki");
  expect(await save.clone().json()).toEqual({
    config: transition.restore_config,
    expected_scope_transition_id: transition.id,
  });
  await vi.waitFor(() => expect(toast.success).toHaveBeenCalledWith("Payroll wiki returns to its previous scope"));
});

test.each([
  [{ code: "source_sync_running", run_id: "run-9", message: "A sync of this Source is running." }, "A sync of this source is running. Stop the sync, then try again."],
  ["projection_scope_transition_stale", "The scope change in progress changed while you were looking at it. Reload the source, then try again."],
])("a refused restore explains the refusal and keeps the dialog open (%o)", async (detail, message) => {
  const { section } = await openScopeChange(undefined, {
    "PUT /api/v1/sources/src-wiki": () => errorResponse(409, detail),
  });

  await userEvent.click(within(section).getByRole("button", { name: "Restore the previous scope" }));
  const confirm = await screen.findByRole("dialog", { name: "Restore the previous scope?" });
  const restore = within(confirm).getByRole("button", { name: "Restore" });
  await vi.waitFor(() => expect(restore).toBeEnabled());
  await userEvent.click(restore);

  expect(await within(confirm).findByText(message)).toBeInTheDocument();
  expect(toast.success).not.toHaveBeenCalled();
});

test("a change back to the previous scope reads as returning there, with no restore of its own", async () => {
  const { section } = await openScopeChange(
    makeSource({
      scope_transition: makeScopeTransition({
        target_scope: { sync_mode: "spaces", spaces: ["ENG"] },
        restore_config: null,
        listed_count: null,
      }),
    }),
  );

  expect(within(section).getByText("Returning to the previous scope")).toBeInTheDocument();
  expect(within(section).getByText("The next sync lists what the previous scope holds.")).toBeInTheDocument();
  expect(within(section).queryByRole("button", { name: "Restore the previous scope" })).not.toBeInTheDocument();
});

test("a conversation source's change says its next sync removes the deselected conversations, and so does its restore", async () => {
  const { section } = await openScopeChange(
    makeSource({
      scope_transition: makeScopeTransition({
        status: "pending",
        previous_scope: { conversation_ids: ["19:a@thread.v2"] },
        target_scope: { conversation_ids: ["19:a@thread.v2", "19:c@thread.v2"] },
        members_committed: 0,
        listed_count: null,
        error: null,
        restore_config: { conversation_ids: ["19:a@thread.v2"], initial_history_days: 30 },
        removes: "next_sync",
      }),
    }),
  );

  expect(within(section).getByText("The next sync removes the conversations the new selection leaves out.")).toBeInTheDocument();
  expect(within(section).getByText("The change completes once every selected conversation is synced.")).toBeInTheDocument();
  expect(within(section).queryByText(/Nothing is removed/)).not.toBeInTheDocument();
  await userEvent.click(within(section).getByRole("button", { name: "Restore the previous scope" }));
  const confirm = await screen.findByRole("dialog", { name: "Restore the previous scope?" });
  expect(
    await within(confirm).findByText(/The next sync removes the conversations the new selection leaves out\. The change completes/),
  ).toBeInTheDocument();
  expect(within(confirm).queryByText(/Nothing the previous scope synced is removed/)).not.toBeInTheDocument();
});

test("a viewer who cannot read the configuration sees the progress, but neither scope nor a way back", async () => {
  const { section } = await openScopeChange(
    makeSource({
      scope_transition: makeScopeTransition({ previous_scope: null, target_scope: null, restore_config: null }),
    }),
  );

  expect(within(section).getByText("The last sync left it open")).toBeInTheDocument();
  expect(within(section).getByText("117 of 120 listed items synced under the new scope")).toBeInTheDocument();
  expect(within(section).queryByText("ENG")).not.toBeInTheDocument();
  expect(within(section).queryByText("ENG, OPS")).not.toBeInTheDocument();
  expect(within(section).queryByRole("button", { name: "Restore the previous scope" })).not.toBeInTheDocument();
});

test("a source with issues links to its evaluation", async () => {
  const { calls, router } = renderPage(undefined, {
    "GET /api/v1/agent-evaluations/online-overview": () =>
      makeOverview({
        sources: [
          makeSourceHealth({ source_id: "src-wiki", name: "Payroll wiki", evaluation_status: "attention", action_issue_group_count: 2 }),
          makeSourceHealth({ source_id: "src-jira", name: "Payroll Jira", evaluation_status: "healthy", action_issue_group_count: 0 }),
        ],
      }),
  });

  const table = await screen.findByRole("table", { name: "Sources" });
  const chip = await within(table).findByRole("link", { name: "Open the pipeline checks of Payroll wiki: 2 issues" });
  expect(within(table).queryByRole("link", { name: /pipeline checks of Payroll Jira/ })).not.toBeInTheDocument();
  const overview = new URL(calls.find((request) => request.url.includes("/online-overview"))!.url);
  expect(overview.searchParams.get("days")).toBe("1");

  await userEvent.click(chip);

  expect(router.state.location.pathname + router.state.location.search).toBe("/evaluation?source_id=src-wiki");
});

test("the drawer shows the evaluation chip and offers Process again", async () => {
  renderPage([makeSource()], {
    "POST /api/v1/sources/src-wiki/reprocess": () => ({
      source_id: "src-wiki", units: [], available_unit_count: 0, unavailable_unit_count: 0, estimated_model_calls: 0,
    }),
    "GET /api/v1/agent-evaluations/online-overview": () =>
      makeOverview({
        sources: [makeSourceHealth({ source_id: "src-wiki", evaluation_status: "review", action_issue_group_count: 0, review_issue_group_count: 1 })],
      }),
  });

  await userEvent.click(await within(await screen.findByRole("table", { name: "Sources" })).findByText("Payroll wiki"));
  const drawer = await screen.findByRole("dialog", { name: "Payroll wiki" });
  expect(await within(drawer).findByRole("link", { name: "Open the pipeline checks of Payroll wiki: 1 review pattern" })).toHaveAttribute(
    "href",
    "/evaluation?source_id=src-wiki",
  );

  await userEvent.click(within(drawer).getByRole("button", { name: "More actions for Payroll wiki" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Process again…" }));

  expect(await screen.findByRole("dialog", { name: "Process Payroll wiki again" })).toBeInTheDocument();
});

test("deleting a source asks for one confirmation that names what it removes, with nothing to type", async () => {
  const { calls } = renderPage([makeSource({ doc_count: 412, memory_count: 96 })], {
    "DELETE /api/v1/sources/src-wiki": () => ({ status: "deleted" }),
  });

  const table = await screen.findByRole("table", { name: "Sources" });
  await within(table).findByText("Payroll wiki");
  await userEvent.click(within(table).getByRole("button", { name: "More actions for Payroll wiki" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Delete source" }));

  const dialog = await screen.findByRole("dialog", { name: "Delete Payroll wiki?" });
  expect(dialog).toHaveTextContent("412 items it synced");
  expect(dialog).toHaveTextContent("96 memories");
  expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
  await userEvent.click(within(dialog).getByRole("button", { name: "Delete source" }));

  await vi.waitFor(() =>
    expect(calls.some((request) => request.method === "DELETE" && new URL(request.url).pathname === "/api/v1/sources/src-wiki")).toBe(true),
  );
});

type DeviceState = "online" | "offline" | "update_required";

/** A Source that runs on its execution owner's device, as the source API lists it to the viewer. */
function onDevice(
  id: string,
  name: string,
  state: DeviceState,
  { device = "Alex's MacBook", owner = "local", viewerOwns = true, credential = "secret" as "secret" | "browser_session" } = {},
) {
  return makeSource({
    id,
    name,
    ownership: { ...makeSource().ownership, execution_owner_user_id: owner, viewer_is_execution_owner: viewerOwns },
    execution: {
      kind: "local_agent",
      operation: "document_acquisition",
      credential_site: null,
      device: {
        id: `dev-${device}`,
        name: viewerOwns ? device : null,
        state,
        not_ready: [],
        installed_version: state === "update_required" ? "0.2.0b8" : "0.2.0b7",
        required_version: "0.2.0b7",
        credential,
        token: null,
      },
    },
  });
}

test("one banner per device that needs an update, shown only to the execution owner", async () => {
  renderPage([
    onDevice("src-a", "Release wiki", "update_required"),
    onDevice("src-b", "Build notes", "update_required"),
    onDevice("src-c", "Build docs", "update_required", { device: "Build box" }),
    onDevice("src-d", "Team wiki", "update_required", { owner: "user-2", viewerOwns: false }),
  ]);

  const table = await screen.findByRole("table", { name: "Sources" });
  await within(table).findByText("Team wiki");
  const banners = screen.getAllByText(/needs an update to sync/).map((banner) => banner.textContent);
  expect(banners).toEqual([
    "Apive on Alex's MacBook needs an update to sync 2 sources.",
    "Apive on Build box needs an update to sync 1 source.",
  ]);

  const memberRow = within(table).getByText("Team wiki").closest("tr")!;
  expect(within(memberRow).getByText("Waiting for user-2 to update local sync")).toBeInTheDocument();
  expect(within(memberRow).queryByRole("button", { name: "Update" })).not.toBeInTheDocument();
  expect(within(memberRow).queryByText("Alex's MacBook")).not.toBeInTheDocument();
  const ownerRow = within(table).getByText("Release wiki").closest("tr")!;
  expect(within(ownerRow).getByText("Update local sync")).toBeInTheDocument();
  expect(within(ownerRow).getByRole("button", { name: "Update" })).toBeInTheDocument();
});

test("another member's waiting source shows no banner and cannot queue a sync", async () => {
  renderPage([onDevice("src-d", "Team wiki", "update_required", { owner: "user-2", viewerOwns: false })]);

  const table = await screen.findByRole("table", { name: "Sources" });
  await within(table).findByText("Team wiki");
  expect(screen.queryByText(/needs an update to sync/)).not.toBeInTheDocument();
  await userEvent.click(within(table).getByRole("button", { name: "More actions for Team wiki" }));
  expect(await screen.findByRole("menuitem", { name: "Sync now" })).toHaveAttribute("aria-disabled", "true");
});

test("Sync now on a waiting source opens the update dialog instead of queuing a sync", async () => {
  const { calls } = renderPage([onDevice("src-wiki", "Release wiki", "update_required"), onDevice("src-b", "Build notes", "update_required")]);

  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "More actions for Release wiki" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Sync now" }));

  const dialog = await screen.findByRole("dialog", { name: "Update Apive on Alex's MacBook" });
  expect(within(dialog).getByText(/This computer runs Apive 0.2.0b8. The server runs 0.2.0b7/)).toBeInTheDocument();
  const waiting = within(dialog).getByRole("list", { name: "Sources waiting for the update" });
  expect(within(waiting).getAllByRole("listitem").map((item) => item.textContent)).toEqual(["Release wiki", "Build notes"]);
  expect(within(dialog).getByText("apive upgrade")).toBeInTheDocument();
  expect(within(dialog).getByRole("button", { name: "Copy apive upgrade" })).toBeInTheDocument();
  expect(within(dialog).getByText("Syncs wait until the update. Nothing is removed, and they start on their own after it.")).toBeInTheDocument();
  expect(calls.some((request) => request.method === "POST")).toBe(false);
});

test("the update dialog closes itself once the device reports a matching contract", async () => {
  let state: DeviceState = "update_required";
  renderPage([], { "GET /api/v1/sources": () => ({ data: [onDevice("src-wiki", "Release wiki", state)] }) });

  const banner = (await screen.findByText(/needs an update to sync/)).closest("[role=status]") as HTMLElement;
  await userEvent.click(within(banner).getByRole("button", { name: "Update" }));
  const dialog = await screen.findByRole("dialog", { name: "Update Apive on Alex's MacBook" });
  await userEvent.click(within(dialog).getByRole("button", { name: "Check again" }));
  expect(screen.getByRole("dialog", { name: "Update Apive on Alex's MacBook" })).toBeInTheDocument();

  state = "online";
  await userEvent.click(within(dialog).getByRole("button", { name: "Check again" }));
  await vi.waitFor(() => expect(toast.success).toHaveBeenCalledWith("Updated. Syncing again."));
  await vi.waitFor(() => expect(screen.queryByRole("dialog", { name: "Update Apive on Alex's MacBook" })).not.toBeInTheDocument());
});

test("an offline device is started before it is updated", async () => {
  let state: DeviceState = "update_required";
  renderPage([], { "GET /api/v1/sources": () => ({ data: [onDevice("src-wiki", "Release wiki", state)] }) });

  const banner = (await screen.findByText(/needs an update to sync/)).closest("[role=status]") as HTMLElement;
  await userEvent.click(within(banner).getByRole("button", { name: "Update" }));
  const dialog = await screen.findByRole("dialog", { name: "Update Apive on Alex's MacBook" });
  state = "offline";
  await userEvent.click(within(dialog).getByRole("button", { name: "Check again" }));

  expect(await within(dialog).findByText("apive daemon start")).toBeInTheDocument();
  expect(within(dialog).queryByText("apive upgrade")).not.toBeInTheDocument();
});

test("Runs on names the execution device, and the row shows what it still lacks", async () => {
  const noDevice = onDevice("src-c", "Team notes", "online");
  renderPage([
    onDevice("src-wiki", "Release wiki", "online"),
    { ...onDevice("src-b", "Build notes", "online"), connection_status: { state: "action_required", reason: "authentication" } },
    {
      ...noDevice,
      connection_status: { state: "action_required", reason: "configuration" },
      execution: { ...noDevice.execution!, device: null },
    },
  ]);

  const table = await screen.findByRole("table", { name: "Sources" });
  const ready = (await within(table).findByText("Release wiki")).closest("tr")!;
  expect(within(ready).getByText("Alex's MacBook")).toBeInTheDocument();
  const signIn = within(table).getByText("Build notes").closest("tr")!;
  expect(within(signIn).getByText("Alex's MacBook")).toBeInTheDocument();
  expect(within(signIn).getByText("Token required")).toBeInTheDocument();
  const unchosen = within(table).getByText("Team notes").closest("tr")!;
  expect(within(unchosen).getByText("Local sync")).toBeInTheDocument();
  expect(within(unchosen).getByText("Finish setup")).toBeInTheDocument();
});

test("a missing folder on the execution device shows Finish setup with the path to its owner", async () => {
  const notes = onDevice("src-notes", "Team notes", "online");
  renderPage([
    {
      ...notes,
      connection_status: { state: "action_required", reason: "configuration" },
      execution: {
        ...notes.execution!,
        device: { ...notes.execution!.device!, not_ready: [{ kind: "location", field: "root", path: "/Users/alex/notes" }] },
      },
    },
  ]);

  const table = await screen.findByRole("table", { name: "Sources" });
  const row = (await within(table).findByText("Team notes")).closest("tr")!;
  expect(within(row).getByText("Finish setup")).toBeInTheDocument();
  await userEvent.click(within(row).getByText("Team notes"));
  const drawer = await screen.findByRole("dialog", { name: "Team notes" });
  expect(within(drawer).getByText("The folder /Users/alex/notes is missing on Alex's MacBook.")).toBeInTheDocument();
});

/** A device Jira Source that needs sign-in, signing in with a browser session on Alex's MacBook. */
function deviceJiraNeedingSignIn({ viewerOwns = true } = {}) {
  return {
    ...onDevice("src-jira", "Payroll Jira", "online", { credential: "browser_session", owner: viewerOwns ? "local" : "user-2", viewerOwns }),
    type: "jira",
    config: { base_url: "https://jira.example.com", auth_mode: "browser_cookie" },
    connection_status: { state: "action_required" as const, reason: "authentication" as const },
  };
}

const ONLINE_ON_MACBOOK = { "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([makeDevice({ device_id: "dev-Alex's MacBook" })]) };

test("a device Source's Sign in checks the browser session on its execution device, in place", async () => {
  let complete!: (value: unknown) => void;
  const { calls, router } = renderPage([deviceJiraNeedingSignIn()], {
    ...ONLINE_ON_MACBOOK,
    "POST /api/v1/local-agent/jobs": () => ({ job_id: "laj-check", status: "queued" }),
    "GET /api/cloud/local-agent/jobs/laj-check": () => new Promise((resolve) => { complete = resolve; }),
  });
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "Sign in" }));

  expect(await within(table).findByRole("button", { name: "Waiting for sign-in…" })).toBeDisabled();
  const check = calls.find((request) => request.method === "POST")!;
  expect(await check.clone().json()).toMatchObject({
    source_id: "src-jira",
    source_type: "jira",
    operation: "credential_check",
    device_id: "dev-Alex's MacBook",
  });
  await vi.waitFor(() => expect(complete).toBeTypeOf("function"));
  complete({ job_id: "laj-check", status: "succeeded", result: {} });
  await vi.waitFor(() => expect(toast.success).toHaveBeenCalledWith("Signed in to Payroll Jira"));
  expect(router.state.location.pathname).toBe("/sources");
});

test("a device Source's failed sign-in opens the connection step, where the owner sees what the device needs", async () => {
  renderPage([deviceJiraNeedingSignIn()], {
    ...ONLINE_ON_MACBOOK,
    "POST /api/v1/local-agent/jobs": () => ({ job_id: "laj-check", status: "queued" }),
    "GET /api/cloud/local-agent/jobs/laj-check": () => ({ job_id: "laj-check", status: "failed", result: { error: "principal_changed" } }),
  });
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "Sign in" }));

  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent("/sources/src-jira/settings?step=connection");
  expect(toast.error).toHaveBeenCalledWith("Could not sign in to Payroll Jira", {
    description: "Signed in with a different account. Use the account this source was set up with, then try again.",
  });
  expect(toast.success).not.toHaveBeenCalled();
});

test("a device Source that signs in with a token offers Enter token, which opens the connection step", async () => {
  const { calls } = renderPage([{ ...onDevice("src-wiki", "Release wiki", "online"), connection_status: { state: "action_required", reason: "authentication" } }]);
  const table = await screen.findByRole("table", { name: "Sources" });
  const row = (await within(table).findByText("Release wiki")).closest("tr")!;
  expect(within(row).queryByRole("button", { name: "Sign in" })).not.toBeInTheDocument();
  await userEvent.click(within(row).getByRole("button", { name: "Enter token" }));

  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent("/sources/src-wiki/settings?step=connection");
  expect(calls.some((request) => request.method === "POST")).toBe(false);
});

test("another member's device Source opens the connection step, since only the execution owner stores its credential", async () => {
  const { calls } = renderPage([deviceJiraNeedingSignIn({ viewerOwns: false })], ONLINE_ON_MACBOOK);
  const table = await screen.findByRole("table", { name: "Sources" });
  await userEvent.click(await within(table).findByRole("button", { name: "Sign in" }));

  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent("/sources/src-jira/settings?step=connection");
  expect(calls.some((request) => request.method === "POST")).toBe(false);
});

test("a sleeping computer stays quiet between syncs while a blocked sync offers recovery through filtered views", async () => {
  const waiting = onDevice("src-runbooks", "Runbooks", "offline", { device: "Studio Mac" });
  renderPage([
    onDevice("src-notes", "Notes", "offline"),
    { ...waiting, sync_schedule: { enabled: true, interval_minutes: 60, next_run_at: "2020-01-01T00:00:00Z", updated_at: null } },
    makeSource({ id: "src-site", name: "Public site" }),
  ], { "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([makeDevice()]) });

  const table = await screen.findByRole("table", { name: "Sources" });
  const notes = await within(table).findByRole("row", { name: /Notes/ });
  expect(within(notes).getByText("Computer offline")).toBeInTheDocument();
  expect(within(notes).getByRole("button", { name: "Sync now" })).toBeEnabled();
  expect(within(table).getByText("Waiting for Studio Mac")).toBeInTheDocument();
  const query = screen.getByRole("searchbox", { name: /^Search sources/ });
  await userEvent.type(query, "Public site");
  expect(within(table).queryByText("Runbooks")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Check connection" }));
  const drawer = await screen.findByRole("dialog", { name: /Runbooks/ });
  expect(within(drawer).getByText("apive daemon status")).toBeInTheDocument();
  expect(within(drawer).getByText("apive daemon start")).toBeInTheDocument();
});

test("a non-owner sees no instructions to start another computer", async () => {
  const source = onDevice("src-remote", "Remote notes", "offline", { viewerOwns: false, owner: "user-2" });
  renderPage([{ ...source, sync_schedule: { enabled: true, interval_minutes: 60, next_run_at: "2020-01-01T00:00:00Z", updated_at: null } }]);
  const table = await screen.findByRole("table", { name: "Sources" });
  expect(await within(table).findByText("Waiting for the source owner’s computer")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Check connection" })).not.toBeInTheDocument();
});

test("a sleeping device reconnects without reloading the list or starting a sync", async () => {
  let state: DeviceState = "offline";
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  try {
    renderPage([], {
      "GET /api/v1/sources": () => ({ data: [onDevice("src-sleep", "Notes", state)] }),
    });
    expect(await screen.findByText("Computer offline")).toBeInTheDocument();
    state = "online";
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    await vi.waitFor(() => expect(screen.queryByText("Computer offline")).not.toBeInTheDocument());
    expect(screen.getByText("Notes")).toBeInTheDocument();
  } finally {
    vi.useRealTimers();
  }
});

test("the Teams owner's browser warning points to Configure while another member's daemon stays private", async () => {
  const source = makeSource({
    type: "teams", name: "Team chats", connection_status: null,
    ownership: { ...makeSource().ownership, execution_owner_user_id: "local", viewer_is_execution_owner: true },
    execution: {
      kind: "local_agent", operation: "teams_sync", credential_site: null,
      browser: { online: 1, capable: 0, missing_playwright: 1, missing_chrome: 0, unknown: 0 },
    },
  });
  const other = {
    ...source, id: "src-other", name: "Shared chats",
    ownership: { ...source.ownership, execution_owner_user_id: "other", viewer_is_execution_owner: false },
  };
  const { router } = renderPage([source, other]);
  const table = within(await screen.findByRole("table", { name: "Sources" }));
  await table.findByText("Browser support required for renewal");
  const member = within(table.getByText("Shared chats").closest("tr")!);
  expect(member.queryByText(/Browser support/)).toBeNull();
  await userEvent.click(table.getByRole("button", { name: "Configure" }));
  expect(router.state.location.search).toBe("?step=connection");
});

test("Teams recovery progresses Configure -> Sign in -> Retry -> healthy sync", async () => {
  const owner = { ...makeSource().ownership, execution_owner_user_id: "local", viewer_is_execution_owner: true };
  let browserSummary = { online: 1, capable: 0, missing_playwright: 1, missing_chrome: 0, unknown: 0 };
  let deviceBrowser = { playwright: false, cookie_reader: false, chrome: "available" as const };
  let syncJob = makeLocalAgentJob({
    job_id: "job-failed-1",
    source_id: "src-teams-rec",
    source_type: "teams",
    operation: "teams_sync",
    status: "failed",
    attempt_count: 3,
    finished_at: "2026-12-27T16:00:00Z",
    result: { error_type: "browser_extra_missing", error: "Run apive browser enable." },
  });
  let syncTriggered = false;
  const currentSource = () => makeSource({
    id: "src-teams-rec",
    type: "teams",
    name: "Team recovery",
    connection_status: null,
    ownership: owner,
    execution: { kind: "local_agent", operation: "teams_sync", credential_site: null, browser: browserSummary },
  });

  const { queryClient } = renderPage([], {
    "GET /api/v1/sources": () => ({ data: [currentSource()] }),
    "GET /api/v1/local-agent/jobs/current": () => ({ data: [syncJob] }),
    "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([
      makeDevice({ device_id: "dev-1", name: "Studio Mac", browser: deviceBrowser }),
    ]),
    "POST /api/v1/local-agent/jobs": async (request) => {
      const payload = (await request.clone().json()) as { operation?: string };
      if (payload.operation === "teams_sync") {
        syncTriggered = true;
        syncJob = makeLocalAgentJob({
          job_id: "job-ok-2",
          source_id: "src-teams-rec",
          source_type: "teams",
          operation: "teams_sync",
          status: "succeeded",
          attempt_count: 1,
          finished_at: "2026-12-27T16:05:00Z",
          result: { synced: true },
        });
        return { job_id: "job-ok-2", status: "queued" };
      }
      return { job_id: "job-teams-auth-1", status: "queued" };
    },
    "GET /api/cloud/local-agent/jobs/job-teams-auth-1": () => ({
      job_id: "job-teams-auth-1",
      status: "succeeded",
      result: { operation: "teams_auth", authenticated: true },
    }),
  });

  const table = within(await screen.findByRole("table", { name: "Sources" }));
  // 1. Missing browser support -> Configure
  await table.findByRole("button", { name: "Configure" });

  // 2. Fresh heartbeat after `apive browser enable` -> Sign in
  browserSummary = { online: 1, capable: 1, missing_playwright: 0, missing_chrome: 0, unknown: 0 };
  deviceBrowser = { playwright: true, cookie_reader: true, chrome: "available" };
  await act(async () => { await queryClient.invalidateQueries(); });
  const signInButton = await table.findByRole("button", { name: "Sign in" });

  // 3. Click Sign in -> successful teams_auth -> Retry (NOT stuck on Sign in)
  await userEvent.click(signInButton);
  await table.findByRole("button", { name: "Retry" });
  expect(table.queryByRole("button", { name: "Sign in" })).toBeNull();

  // 3b. A subsequent negative Teams session check on that device revokes confirmation and restores Sign in.
  const { revokeConfirmedTeamsAuth } = await import("./useTeamsSignIn");
  await act(async () => {
    revokeConfirmedTeamsAuth(queryClient, "emea", "dev-1");
  });
  const signInAgain = await table.findByRole("button", { name: "Sign in" });
  await userEvent.click(signInAgain);
  const retryAfterReauth = await table.findByRole("button", { name: "Retry" });

  // 4. Click Retry -> successful sync -> healthy (no Configure / Sign in / Retry)
  await userEvent.click(retryAfterReauth);
  await vi.waitFor(() => {
    expect(syncTriggered).toBe(true);
    expect(table.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(table.queryByRole("button", { name: "Sign in" })).toBeNull();
    expect(table.queryByRole("button", { name: "Configure" })).toBeNull();
  });
});
