import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLocation } from "react-router-dom";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { STANDALONE_TARGET, type Source, type WorkspaceTarget } from "@/api";
import { localSyncKeys } from "@/features/local-sync";
import type { SourceExecutionDevice } from "../model/types";
import { OSS_CAPABILITY, OSS_EDITION_ROUTE, errorResponse, type Route } from "@/test/fakeApi";
import { renderRoutes } from "@/test/renderRoutes";
import { setupJobRoutes, type FakeSetupJob } from "@/test/setupJobs";
import { makeDevice, makeLocalSyncStatus, makeScopeTransition, makeSource } from "@/test/sourceFixtures";
import { SOURCE_TYPE_FORMS, sourceTypeSchema } from "@/test/sourceTypeForms";
import { NewSourcePage, SourceSettingsPage } from "./SourceSetupPage";

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

// The New project dialog loads with the Projects feature when it opens; loading it first keeps that out of each test's wait.
beforeAll(async () => {
  await import("@/features/projects");
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const PAYROLL = { id: "p-pay", key: "PAY", name: "Payroll", memory_count: 4, created_at: null };
const SHARED = { id: "p-shared", key: "SHARED", name: "Shared", memory_count: 1, created_at: null };
const NO_ISSUES = { derived: {}, facts: [], issues: [], credential_site: null };
const CREATED = { id: "src-new", name: "Payroll wiki", type: "confluence", access_policy: "private" };
const SHARED_WORKSPACE: WorkspaceTarget = { ...STANDALONE_TARGET, shared: true };
const CONFLUENCE_CONFIG = { base_url: "https://wiki.example.com", sync_mode: "space", spaces: ["PAY"], pat_configured: true };

/** The origin of a URL, as the server names a site; null for a value that is not one. */
function originOf(value: unknown): string | null {
  try {
    return new URL(String(value)).origin;
  } catch {
    return null;
  }
}

/** Config-check as the server answers a configuration of a type whose URL names its site, without issues. */
async function siteCheck(request: Request) {
  const { config } = (await request.clone().json()) as { config: Record<string, unknown> };
  return { ...NO_ISSUES, credential_site: originOf(config.base_url) };
}

function CurrentLocation() {
  const location = useLocation();
  return <output aria-label="Location">{`${location.pathname}${location.search}`}</output>;
}

function renderSetup(
  path: string,
  { sources = [], routes = {}, workspace }: { sources?: Source[]; routes?: Record<string, Route>; workspace?: WorkspaceTarget } = {},
) {
  const schemas = Object.fromEntries(
    Object.keys(SOURCE_TYPE_FORMS.schemas).map((type) => [`GET /api/v1/genes/${type}/config-schema`, () => sourceTypeSchema(type)]),
  );
  return renderRoutes(
    [
      { path: "/sources/new/:type", element: <NewSourcePage /> },
      { path: "/sources/:sourceId/settings", element: <SourceSettingsPage /> },
      { path: "*", element: <CurrentLocation /> },
    ],
    {
      path,
      workspace,
      api: {
        "GET /api/v1/genes": () => SOURCE_TYPE_FORMS.genes,
        ...schemas,
        "GET /api/v1/projects": () => ({ data: [SHARED, PAYROLL], can_manage: true }),
        "GET /api/v1/sources": () => ({ data: sources }),
        "POST /api/v1/genes/confluence/config-check": siteCheck,
        "POST /api/v1/genes/jira/config-check": siteCheck,
        "POST /api/v1/sources/src-new/sync": () => ({ ok: true, source_id: "src-new", run_id: "ssr-1", status: "pending" }),
        ...routes,
      },
    },
  );
}

function requestsTo(calls: Request[], method: string, path: string): Request[] {
  return calls.filter((request) => request.method === method && new URL(request.url).pathname === path);
}

async function bodyOf(calls: Request[], method: string, path: string): Promise<unknown> {
  await waitFor(() => expect(requestsTo(calls, method, path)).not.toHaveLength(0));
  return requestsTo(calls, method, path).at(-1)!.clone().json();
}

/**
 * Presses Next. Next opens the following step only once its check answers, so a caller waits for that step to show
 * before pressing Next again: a second press can otherwise land on the step being left.
 */
async function next() {
  await userEvent.click(screen.getByRole("button", { name: "Next" }));
}

async function choose(trigger: HTMLElement, option: string) {
  await userEvent.click(trigger);
  await userEvent.click(await screen.findByRole("option", { name: option }));
}

/** Fills a new Confluence source's first step, its site and token, and moves on to the pages to sync. */
async function fillConfluenceSite() {
  await userEvent.type(await screen.findByLabelText("Wiki URL"), "https://wiki.example.com");
  await userEvent.type(screen.getByLabelText("Personal Access Token"), "token-1");
  await next();
  await screen.findByLabelText("Spaces to Sync");
}

/** Fills a new Confluence source up to its Details: site, token and one space. */
async function fillConfluence() {
  await fillConfluenceSite();
  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "PAY{Enter}");
  await next();
  await screen.findByLabelText("Source name");
}

function running(source: Source): Source {
  return {
    ...source,
    sync: { status: "running", run_id: "ssr-1", started_at: "2026-10-24T08:00:00Z", finished_at: null, error_message: null, progress: null },
  };
}

test("creates a Confluence source in three steps: its site, its pages, then its details", async () => {
  const { calls } = renderSetup("/sources/new/confluence", { routes: { "POST /api/v1/sources": () => CREATED } });

  expect(await screen.findByRole("heading", { name: "Add Confluence" })).toBeInTheDocument();
  const rail = await screen.findByRole("navigation", { name: "Setup steps" });
  expect(within(rail).getAllByRole("button").map((step) => step.textContent)).toEqual(["1Confluence site", "2Pages to sync", "3Details"]);
  expect(within(rail).getByRole("button", { name: "Details" })).toBeDisabled();
  expect(screen.getByRole("heading", { name: "Confluence site" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Create source" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Back" })).not.toBeInTheDocument();
  await fillConfluence();
  expect(screen.getByRole("heading", { name: "Details" })).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Source name"), "Payroll wiki");
  await choose(await screen.findByRole("combobox", { name: "Project" }), "Payroll");
  await userEvent.click(await screen.findByRole("switch", { name: "Sync automatically" }));
  await choose(screen.getByRole("combobox", { name: "Frequency" }), "Hourly");
  expect(screen.queryByRole("button", { name: "Next" })).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));

  expect(await bodyOf(calls, "POST", "/api/v1/sources")).toEqual({
    name: "Payroll wiki",
    type: "confluence",
    access_policy: "private",
    config: { base_url: "https://wiki.example.com", pat: "token-1", spaces: ["PAY"] },
    project_binding: { mode: "fixed", project_key: "PAY" },
    sync_schedule: { enabled: true, interval_minutes: 60 },
    executor: "server",
  });
  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent(/^\/sources$/);
});

test.each([
  [false, "Team wiki created. Its first sync started."],
  [true, "Team wiki created. A sync is already in progress."],
] as const)("a server source receives its first sync receipt (coalesced %s)", async (coalesced, message) => {
  const { toast } = await import("sonner");
  const { calls } = renderSetup("/sources/new/confluence", {
    routes: {
      "POST /api/v1/sources": () => CREATED,
      "POST /api/v1/sources/src-new/sync": () => ({ ok: true, source_id: "src-new", run_id: "ssr-1", status: "pending", coalesced }),
    },
  });

  await fillConfluence();
  await userEvent.type(screen.getByLabelText("Source name"), "Team wiki");
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));

  expect(await bodyOf(calls, "POST", "/api/v1/sources/src-new/sync")).toEqual({ dry_run: false, force_full_sync: false });
  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent(/^\/sources$/);
  expect(toast.success).toHaveBeenCalledWith(message);
});

test.each([
  [409, "running", "success", "Team wiki created. A sync is already in progress."],
  [409, null, "error", "Team wiki created. The first sync was refused. Check the source and choose Sync now."],
  [503, "malformed", "error", "Team wiki created. Could not confirm the first sync. Check Last sync before choosing Sync now."],
  [503, null, "error", "Team wiki created. Could not confirm the first sync. Check Last sync before choosing Sync now."],
  [0, "pending", "success", "Team wiki created. A sync is already in progress."],
  [0, "success", "success", "Team wiki created. Its first sync completed."],
  [0, "partial", "error", "Team wiki created. The first sync finished with issues. Check Last sync for details."],
  [0, "stopped", "error", "Team wiki created. The first sync stopped. Choose Sync now to start again."],
  [0, "failed", "error", "Team wiki created. The first sync failed. Check Last sync for details."],
  [0, null, "error", "Team wiki created. Could not confirm the first sync. Check Last sync before choosing Sync now."],
] as const)("first sync response %s and reported state %s never repeat creation or sync", async (status, reported, tone, message) => {
  const { toast } = await import("sonner");
  let attempted = false;
  const { calls } = renderSetup("/sources/new/confluence", {
    routes: {
      "POST /api/v1/sources": () => CREATED,
      "POST /api/v1/sources/src-new/sync": () => {
        attempted = true;
        if (!status) throw new TypeError("Network error");
        return errorResponse(status, "Request failed");
      },
      "GET /api/v1/sources": () => {
        if (!attempted) return { data: [] };
        if (!status && !reported) throw new TypeError("Offline");
        if (reported === "malformed") return {};
        const sync = reported === "stopped"
          ? { status: "failed", error_message: "cancelled_by_user" }
          : reported && { status: reported, run_id: "ssr-new" };
        return { data: [makeSource(), { ...CREATED, sync }] };
      },
    },
  });

  await fillConfluence();
  await userEvent.type(screen.getByLabelText("Source name"), "Team wiki");
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));

  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent(/^\/sources$/);
  expect(toast[tone]).toHaveBeenCalledWith(message);
  expect(toast[tone === "success" ? "error" : "success"]).not.toHaveBeenCalled();
  expect(requestsTo(calls, "POST", "/api/v1/sources")).toHaveLength(1);
  expect(requestsTo(calls, "POST", "/api/v1/sources/src-new/sync")).toHaveLength(1);
});

test("Next is the primary button until Details, Back is an outline button, and Cancel a ghost one", async () => {
  renderSetup("/sources/new/confluence");

  await fillConfluenceSite();

  expect(screen.getByRole("button", { name: "Next" })).toHaveClass("bg-primary");
  expect(screen.getByRole("button", { name: "Back" })).toHaveClass("border-border");
  expect(screen.getByRole("button", { name: "Back" })).not.toHaveClass("bg-primary");
  const cancel = screen.getByText("Cancel", { selector: "a" });
  expect(cancel).not.toHaveClass("bg-primary");
  expect(cancel).not.toHaveClass("border-border");
  await userEvent.click(screen.getByRole("button", { name: "Back" }));
  expect(await screen.findByLabelText("Wiki URL")).toHaveValue("https://wiki.example.com");
  expect(screen.getByRole("navigation", { name: "Setup steps" })).toBeInTheDocument();
  expect(within(screen.getByRole("navigation", { name: "Setup steps" })).getByRole("button", { name: /Pages to sync/ })).toBeEnabled();
});

test("the namespace field comes first and says it cannot be changed after creation", async () => {
  renderSetup("/sources/new/jira", {
    routes: { "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus() },
  });

  const url = await screen.findByLabelText("Jira Base URL");
  expect(url).toHaveAccessibleDescription(expect.stringContaining("Cannot be changed after creation."));
  expect(screen.getByLabelText("Personal Access Token")).not.toHaveAccessibleDescription(expect.stringContaining("Cannot be changed"));
  const whereItRuns = screen.getByRole("radio", { name: /Apive server/ });
  const authentication = screen.getByRole("radio", { name: "Personal access token" });
  expect(url.compareDocumentPosition(whereItRuns) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(whereItRuns.compareDocumentPosition(authentication) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

test("Next stays on the step while one of its visible fields has an issue, and its focus moves to that field", async () => {
  renderSetup("/sources/new/confluence", {
    routes: {
      "POST /api/v1/genes/confluence/config-check": () => ({
        ...NO_ISSUES,
        issues: [{ key: "base_url", message: "Wiki URL must use HTTPS." }],
      }),
    },
  });

  await userEvent.type(await screen.findByLabelText("Wiki URL"), "http://wiki.example.com");
  await userEvent.type(screen.getByLabelText("Personal Access Token"), "token-1");
  await next();

  expect(await screen.findByText("Wiki URL must use HTTPS.")).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Confluence site" })).toBeInTheDocument();
  await waitFor(() => expect(screen.getByLabelText("Wiki URL")).toHaveFocus());
  expect(screen.getByRole("button", { name: "Confluence site, 1 issue" })).toHaveAttribute("aria-current", "step");
});

test("Next leaves issues of later steps for their step", async () => {
  renderSetup("/sources/new/confluence", {
    routes: {
      "POST /api/v1/genes/confluence/config-check": () => ({
        ...NO_ISSUES,
        issues: [{ key: "spaces", message: "Spaces to Sync is required." }],
      }),
    },
  });

  await fillConfluenceSite();

  expect(await screen.findByRole("heading", { name: "Pages to sync" })).toBeInTheDocument();
  expect(screen.queryByText("Spaces to Sync is required.")).not.toBeInTheDocument();
  await next();
  expect(await screen.findByText("Spaces to Sync is required.")).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Pages to sync" })).toBeInTheDocument();
});

test("Next stays while a required field of the step is empty", async () => {
  renderSetup("/sources/new/confluence");

  await userEvent.click(await screen.findByRole("button", { name: "Next" }));

  expect(await screen.findByText("Wiki URL is required.")).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Confluence site" })).toBeInTheDocument();
});

test("Name follows the suggested name until the person edits it", async () => {
  let suggested = "PAY";
  const { calls } = renderSetup("/sources/new/confluence", {
    routes: {
      "POST /api/v1/genes/confluence/config-check": () => ({ ...NO_ISSUES, suggested_name: suggested }),
      "POST /api/v1/sources": () => CREATED,
    },
  });

  await fillConfluence();
  const name = screen.getByLabelText("Source name");
  expect(name).toHaveValue("PAY");
  expect(name).toHaveAccessibleDescription(expect.stringContaining("Suggested from what this source reads."));
  await userEvent.click(screen.getByRole("button", { name: "Back" }));
  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "OPS{Enter}");
  suggested = "PAY, OPS";
  await next();
  await waitFor(() => expect(screen.getByLabelText("Source name")).toHaveValue("PAY, OPS"));

  await userEvent.type(screen.getByLabelText("Source name"), " wiki");
  await userEvent.click(screen.getByRole("button", { name: "Back" }));
  suggested = "Something else";
  await next();
  expect(await screen.findByLabelText("Source name")).toHaveValue("PAY, OPS wiki");
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));
  expect(await bodyOf(calls, "POST", "/api/v1/sources")).toMatchObject({ name: "PAY, OPS wiki" });
});

test("the rail marks a step complete only once the person has reached it", async () => {
  renderSetup("/sources/new/confluence", {
    routes: { "POST /api/v1/genes/confluence/config-check": () => ({ ...NO_ISSUES, suggested_name: "wiki.example.com" }) },
  });

  await fillConfluenceSite();
  const rail = screen.getByRole("navigation", { name: "Setup steps" });
  expect(within(rail).getByRole("button", { name: "Confluence site, complete" })).toBeEnabled();
  const details = within(rail).getByRole("button", { name: "Details" });
  expect(details).toBeDisabled();
  expect(details).toHaveTextContent(/^3Details$/);
});

test("Create source asks for a name when none is suggested or typed", async () => {
  const { calls } = renderSetup("/sources/new/confluence");

  await fillConfluence();
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));

  expect(await screen.findByText("Name this source.")).toBeInTheDocument();
  await waitFor(() => expect(screen.getByLabelText("Source name")).toHaveFocus());
  expect(requestsTo(calls, "POST", "/api/v1/sources")).toHaveLength(0);
});

test("an OSS user with only built-in projects can create a source without a project step", async () => {
  const { calls } = renderSetup("/sources/new/confluence", {
    routes: {
      ...OSS_EDITION_ROUTE,
      "GET /api/v1/projects": () => ({ data: [SHARED], can_manage: true }),
      "POST /api/v1/sources": () => CREATED,
    },
  });
  await fillConfluence();
  await userEvent.type(screen.getByLabelText("Source name"), "Runbooks");
  expect(screen.queryByRole("combobox", { name: "Project" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "New project" })).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));
  expect(await bodyOf(calls, "POST", "/api/v1/sources")).toMatchObject({ project_binding: null });
});

test("inline project creation selects the new project", async () => {
  let projects = [SHARED, PAYROLL];
  const payments = { id: "p-new", key: "PAYMENTS", name: "Payments", created_at: null };
  renderSetup("/sources/new/confluence?step=details", {
    routes: {
      "GET /api/v1/projects": () => ({ data: projects, can_manage: true }),
      "POST /api/v1/projects": () => {
        projects = [...projects, { ...payments, memory_count: 0 }];
        return payments;
      },
    },
  });

  await userEvent.click(await screen.findByRole("button", { name: "New project" }));
  const dialog = await screen.findByRole("dialog", { name: "New project" });
  await userEvent.type(within(dialog).getByLabelText(/Name/), "Payments");
  await userEvent.click(within(dialog).getByRole("button", { name: "Create" }));

  await waitFor(() => expect(screen.getByRole("combobox", { name: "Project" })).toHaveTextContent("Payments"));
  expect(screen.queryByRole("dialog", { name: "New project" })).not.toBeInTheDocument();
});

test("Check setup lists the first five items", async () => {
  const items = Array.from({ length: 5 }, (_, index) => ({
    item_id: `page-${index}`,
    title: `Payroll page ${index + 1}`,
    source_url: `https://wiki.example.com/pages/${index}`,
  }));
  const { calls } = renderSetup("/sources/new/confluence", {
    routes: {
      "POST /api/v1/genes/confluence/preview-discovery": () => ({ source_type: "confluence", count: 5, items, truncated: true }),
    },
  });

  await fillConfluenceSite();
  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "PAY{Enter}");
  await userEvent.click(screen.getByRole("button", { name: "Check setup" }));

  const found = await screen.findByRole("list", { name: "First items found" });
  expect(within(found).getAllByRole("link").map((link) => link.textContent)).toEqual(items.map((item) => item.title));
  expect(screen.getByText("The first 5 items found")).toBeInTheDocument();
  expect(await bodyOf(calls, "POST", "/api/v1/genes/confluence/preview-discovery")).toEqual({
    config: { base_url: "https://wiki.example.com", pat: "token-1", spaces: ["PAY"] },
    limit: 5,
    source_id: null,
    executor: "server",
  });
});

test("first local folder setup shows one action at a time and waits for a real device", async () => {
  const { calls } = renderSetup("/sources/new/local_markdown", {
    routes: { ...OSS_EDITION_ROUTE, "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([]) },
  });
  const start = await screen.findByRole("button", { name: "Start setup" });
  expect(screen.queryByText(/127\.0\.0\.1|pipx|apive setup|Waiting for this computer/)).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Folder Path")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Next" })).not.toBeInTheDocument();

  await userEvent.click(start);
  expect(await screen.findByText("http://127.0.0.1:8765")).toBeInTheDocument();
  expect(screen.getByText(/starts when you sign in/)).toBeInTheDocument();
  expect(screen.queryByText(/pipx|apive setup/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Use this server" }));
  expect(screen.getByText("Local Apive server")).toBeVisible();
  expect(screen.getByText("Run this on this computer. Requires uv.")).toBeVisible();
  expect(screen.getByText("uv tool install --python 3.12 apive")).toBeVisible();
  expect(screen.getByText("pipx install --python python3.12 apive").closest("details")).not.toHaveAttribute("open");
  expect(screen.queryByText(/apive setup|Waiting for this computer/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Continue" }));
  expect(screen.getByText("apive setup --api-url 'http://127.0.0.1:8765'")).toBeInTheDocument();
  expect(screen.queryByText(/pipx/)).not.toBeInTheDocument();
  expect(screen.getByText("Waiting for this computer…")).toBeInTheDocument();
  const help = screen.getByText("Still waiting?");
  expect(help.closest("details")).not.toHaveAttribute("open");
  await userEvent.click(help);
  expect(screen.getByText("apive daemon status")).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Back to installation" }));
  expect(screen.queryByText(/apive setup/)).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Choose folder" })).not.toBeInTheDocument();
  expect(requestsTo(calls, "POST", "/api/v1/sources")).toHaveLength(0);
  expect(requestsTo(calls, "POST", "/api/v1/local-agent/jobs")).toHaveLength(0);
});

test("changing the server hides commands until the new address is valid and confirmed", async () => {
  const { calls } = renderSetup("/sources/new/local_markdown", {
    routes: { ...OSS_EDITION_ROUTE, "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([]) },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Start setup" }));
  await userEvent.click(await screen.findByRole("button", { name: "Use this server" }));
  await userEvent.click(screen.getByRole("button", { name: "Continue" }));
  await userEvent.click(screen.getByRole("button", { name: "Change" }));
  const api = screen.getByLabelText("Apive API address");
  expect(screen.queryByText(/apive setup/)).not.toBeInTheDocument();
  fireEvent.change(api, { target: { value: "https://wiki.example.com' extra" } });
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(api).toHaveAttribute("aria-invalid", "true");
  expect(screen.queryByText(/apive setup|pipx/)).not.toBeInTheDocument();
  fireEvent.change(api, { target: { value: "http://localhost:8876" } });
  fireEvent.keyDown(api, { key: "Enter" });
  expect(screen.queryByText(/apive setup|pipx/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Use this server" }));
  await userEvent.click(screen.getByRole("button", { name: "Continue" }));
  expect(screen.getByText("apive setup --api-url 'http://localhost:8876'")).toBeInTheDocument();
  expect(requestsTo(calls, "POST", "/api/v1/sources")).toHaveLength(0);
});

test("a late edition response keeps the server address being entered", async () => {
  let resolveEdition!: (value: typeof OSS_CAPABILITY) => void;
  const edition = new Promise<typeof OSS_CAPABILITY>((resolve) => { resolveEdition = resolve; });
  renderSetup("/sources/new/local_markdown", {
    routes: {
      "GET /.well-known/apive": () => edition,
      "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([]),
    },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Start setup" }));
  const address = "http://localhost:9999";
  fireEvent.change(await screen.findByLabelText("Apive API address"), { target: { value: address } });
  resolveEdition(OSS_CAPABILITY);
  await screen.findByText(/Use the loopback address/);
  expect(screen.getByLabelText("Apive API address")).toHaveValue(address);
});

test.each(["local_markdown", "teams"])("%s resumes the confirmed connection after a failed poll", async (type) => {
  let offline = false;
  const { queryClient } = renderSetup(`/sources/new/${type}`, {
    routes: {
      "GET /api/cloud/local-agent/status": () => offline ? errorResponse(503, "Unavailable") : makeLocalSyncStatus([]),
    },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Start setup" }));
  fireEvent.change(await screen.findByLabelText("Apive API address"), { target: { value: "https://apive.example.com" } });
  await userEvent.click(screen.getByRole("button", { name: "Review address" }));
  await userEvent.click(screen.getByRole("button", { name: "Use this server" }));
  await userEvent.click(screen.getByRole("button", { name: "Continue" }));
  expect(screen.getByText("Apive Cloud server")).toBeVisible();
  offline = true;
  await act(async () => { await queryClient.invalidateQueries(); });
  const retry = await screen.findByRole("button", { name: "Try again" });
  expect(screen.queryByRole("button", { name: /Copy apive setup/ })).not.toBeInTheDocument();
  offline = false;
  await userEvent.click(retry);
  expect(await screen.findByRole("button", { name: "Copy apive setup --api-url 'https://apive.example.com'" })).toBeVisible();
});

test("a Cloud folder uses the collector without browser support", async () => {
  renderSetup("/sources/new/local_markdown", {
    routes: { "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([]) },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Start setup" }));
  fireEvent.change(await screen.findByLabelText("Apive API address"), { target: { value: "https://apive.example.com" } });
  await userEvent.click(screen.getByRole("button", { name: "Review address" }));
  await userEvent.click(screen.getByRole("button", { name: "Use this server" }));
  expect(screen.getByText("uv tool install --python 3.12 apive-collector")).toBeVisible();
  expect(screen.getByText("pipx install --python python3.12 apive-collector").closest("details")).not.toHaveAttribute("open");
});

test("a status error offers a retry and reuses a connected computer without setup", async () => {
  let retry = false;
  renderSetup("/sources/new/local_markdown", {
    routes: {
      "GET /api/cloud/local-agent/status": () => retry ? makeLocalSyncStatus() : errorResponse(503, "Unavailable"),
    },
  });
  expect(await screen.findByText("Could not check your computers.")).toBeInTheDocument();
  expect(screen.queryByText("Connect your computer")).not.toBeInTheDocument();
  retry = true;
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByRole("radio", { name: /Alex's MacBook/ })).toBeChecked();
  expect(await screen.findByRole("button", { name: "Choose folder" })).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Start setup" })).not.toBeInTheDocument();
});

test("Teams with no registered computer explains setup before asking for browser access", async () => {
  const { calls } = renderSetup("/sources/new/teams", {
    routes: { "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([]) },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Start setup" }));
  const api = await screen.findByLabelText("Apive API address");
  expect(api).toHaveValue("");
  fireEvent.change(api, { target: { value: "https://apive.example.com" } });
  await userEvent.click(screen.getByRole("button", { name: "Review address" }));
  await userEvent.click(screen.getByRole("button", { name: "Use this server" }));
  expect(screen.getByText("uv tool install --python 3.12 apive-collector")).toBeVisible();
  expect(screen.getByText("pipx install --python python3.12 apive-collector")).toBeInTheDocument();
  expect(screen.queryByText(/Google Chrome|\[browser\]/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Continue" }));
  expect(screen.getByText("apive setup --api-url 'https://apive.example.com'")).toBeInTheDocument();
  expect(requestsTo(calls, "POST", "/api/v1/local-agent/jobs")).toHaveLength(0);
});

test("adding another computer skips the introduction and leaves the existing selection in place", async () => {
  renderSetup("/sources/new/local_markdown", {
    routes: { ...OSS_EDITION_ROUTE, "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus() },
  });
  const selected = await screen.findByRole("radio", { name: /Alex's MacBook/ });
  expect(selected).toBeChecked();
  await userEvent.click(screen.getByRole("button", { name: "Connect another computer" }));
  await userEvent.click(await screen.findByRole("button", { name: "Use this server" }));
  await userEvent.click(screen.getByRole("button", { name: "Change" }));
  const field = screen.getByLabelText("Apive API address");
  expect(field).toHaveFocus();
  fireEvent.change(field, { target: { value: "http://localhost:9999" } });
  await userEvent.click(screen.getByRole("button", { name: "Cancel edit" }));
  expect(screen.getByText("http://127.0.0.1:8765")).toBeInTheDocument();
  expect(screen.queryByText(/pipx|apive setup/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Hide setup" }));
  expect(selected).toBeChecked();
  expect(screen.getByRole("button", { name: "Choose folder" })).toBeEnabled();
});

test("a new local folder uses the chosen computer for both the folder picker and sync", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const { calls } = renderSetup("/sources/new/local_markdown?step=connection", {
    routes: {
      "POST /api/v1/genes/local_markdown/config-check": () => NO_ISSUES,
      "POST /api/v1/sources": () => ({ ...CREATED, type: "local_markdown" }),
      ...setupJobRoutes({ local_markdown_pick_root: { status: "succeeded", result: { operation: "local_markdown_pick_root", root: "/Users/alex/notes" } } }, created),
      "GET /api/cloud/local-agent/status": () =>
        makeLocalSyncStatus([makeDevice(), makeDevice({ device_id: "dev-desktop", name: "Alex's desktop" })]),
    },
  });

  expect(await screen.findByRole("button", { name: "Choose folder" })).toBeDisabled();
  await userEvent.click(await screen.findByRole("radio", { name: /Alex's desktop/ }));
  await userEvent.click(await screen.findByRole("button", { name: "Choose folder" }));

  await waitFor(() => expect(screen.getByLabelText("Folder Path")).toHaveValue("/Users/alex/notes"));
  expect(created).toEqual([
    {
      source_id: "",
      source_type: "local_markdown",
      operation: "local_markdown_pick_root",
      payload: { title: "Choose folder to sync", initial_directory: null },
      device_id: "dev-desktop",
    },
  ]);
  await next();
  expect(await screen.findByRole("heading", { name: "Files to sync" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Check setup" })).not.toBeInTheDocument();
  await createNamed("Notes");
  expect(await bodyOf(calls, "POST", "/api/v1/sources")).toMatchObject({
    executor: "device",
    execution_device_id: "dev-desktop",
    config: { root: "/Users/alex/notes" },
  });
  expect(requestsTo(calls, "POST", "/api/v1/sources/src-new/sync")).toHaveLength(0);
});

test("a connection step draws its group's panel after its fields", async () => {
  renderSetup("/sources/new/teams", {
    routes: {
      "POST /api/v1/genes/teams/config-check": () => NO_ISSUES,
      ...setupJobRoutes({ teams_auth_check: { status: "succeeded", result: { operation: "teams_auth_check", region: "emea", authenticated: true, expires_in_minutes: 50 } } }),
    },
  });

  expect(await screen.findByText("Teams session active")).toBeInTheDocument();
  expect(screen.getByRole("radio", { name: "EMEA" }).compareDocumentPosition(screen.getByText("Teams session active")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

test("a type's connection step shows its group's description under the step's heading", async () => {
  renderSetup("/sources/new/notion", { routes: { "POST /api/v1/genes/notion/config-check": () => NO_ISSUES } });

  expect(await screen.findByRole("heading", { name: "Connection" })).toBeInTheDocument();
  expect(screen.getByText(/Create an internal connection at notion.so\/profile/)).toBeInTheDocument();
});

test("a pasted Confluence page URL fills the page tree root and switches an unchosen sync scope to page tree", async () => {
  const pageUrl = "https://wiki.example.com/pages/viewpage.action?pageId=12345";
  const { calls } = renderSetup("/sources/new/confluence?step=connection", {
    routes: {
      "POST /api/v1/genes/confluence/config-check": () => ({
        derived: { base_url: "https://wiki.example.com", page_tree_root: "12345", sync_mode: "page_tree" },
        facts: [{ label: "Detected site", value: "wiki.example.com" }],
        issues: [],
      }),
    },
  });

  await userEvent.type(await screen.findByLabelText("Wiki URL"), pageUrl);
  await userEvent.tab();
  await waitFor(() => expect(requestsTo(calls, "POST", "/api/v1/genes/confluence/config-check")).not.toHaveLength(0));
  expect(screen.getByLabelText("Wiki URL")).toHaveValue(pageUrl);
  expect(await bodyOf(calls, "POST", "/api/v1/genes/confluence/config-check")).toEqual({ config: { base_url: pageUrl }, source_id: null, executor: "server" });
  await userEvent.type(screen.getByLabelText("Personal Access Token"), "token-1");
  await next();

  expect(await screen.findByRole("radio", { name: "This page tree" })).toBeChecked();
  expect(within(screen.getByRole("region", { name: "Detected settings" })).getByText("wiki.example.com")).toBeInTheDocument();
  expect(screen.getByLabelText("Page Tree Root")).toHaveValue("12345");
  expect(screen.getByLabelText("Page Tree Root")).toHaveAccessibleDescription(expect.stringContaining("Filled from the URL"));
  expect(screen.queryByLabelText("Spaces to Sync")).not.toBeInTheDocument();
});

test("a sync scope the user chose is not overwritten by a derived value", async () => {
  renderSetup("/sources/new/confluence?step=scope", {
    routes: {
      "POST /api/v1/genes/confluence/config-check": () => ({ derived: { sync_mode: "page_tree" }, facts: [], issues: [] }),
    },
  });

  await userEvent.click(await screen.findByRole("radio", { name: "Whole space" }));

  await waitFor(() => expect(screen.getByRole("radio", { name: "Whole space" })).toBeChecked());
  expect(screen.getByLabelText("Spaces to Sync")).toBeInTheDocument();
  expect(screen.queryByLabelText("Page Tree Root")).not.toBeInTheDocument();
});

test("a radio change and a switch toggle check the configuration they commit", async () => {
  const { calls } = renderSetup("/sources/new/confluence?step=scope");
  const checks = () => requestsTo(calls, "POST", "/api/v1/genes/confluence/config-check");

  await userEvent.click(await screen.findByRole("radio", { name: "This page tree" }));
  await waitFor(() => expect(checks()).toHaveLength(1));
  expect(await checks()[0]!.clone().json()).toEqual({ config: { sync_mode: "page_tree" }, source_id: null, executor: "server" });

  await userEvent.click(screen.getByRole("switch", { name: "Include Child Pages" }));
  await waitFor(() => expect(checks()).toHaveLength(2));
  expect(await checks()[1]!.clone().json()).toEqual({ config: { sync_mode: "page_tree", include_children: false }, source_id: null, executor: "server" });
});

test("an untouched mode field is sent absent", async () => {
  const { calls } = renderSetup("/sources/new/jira", {
    routes: { "POST /api/v1/sources": () => ({ ...CREATED, type: "jira" }) },
  });

  expect(await screen.findByRole("radio", { name: "Personal access token" })).toBeChecked();
  await userEvent.type(screen.getByLabelText("Jira Base URL"), "https://jira.example.com");
  await userEvent.type(screen.getByLabelText("Personal Access Token"), "jira-pat");
  await next();
  await userEvent.type(await screen.findByLabelText("Projects to Sync"), "PAY{Enter}");
  await next();
  await userEvent.type(await screen.findByLabelText("Source name"), "Payroll Jira");
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));

  const body = (await bodyOf(calls, "POST", "/api/v1/sources")) as { config: Record<string, unknown> };
  expect(body.config).toEqual({ base_url: "https://jira.example.com", pat: "jira-pat", projects: ["PAY"] });
});

test.each([
  { action: "Start setup", devices: [] },
  { action: "Connect another computer", devices: [makeDevice(), makeDevice({ device_id: "dev-2", name: "Desktop" })] },
])("local Jira setup via $action keeps the base install for both sign-in methods", async ({ action, devices }) => {
  renderSetup("/sources/new/jira", {
    routes: { ...OSS_EDITION_ROUTE, "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus(devices) },
  });
  await chooseMyComputer();
  await userEvent.click(await screen.findByRole("button", { name: action }));
  await userEvent.click(await screen.findByRole("button", { name: "Use this server" }));
  expect(screen.getByText("uv tool install --python 3.12 apive")).toBeVisible();
  await userEvent.click(screen.getByRole("radio", { name: "Browser session" }));
  expect(screen.getByText("uv tool install --python 3.12 apive")).toBeVisible();
  expect(screen.getByText("pipx install --python python3.12 apive")).toBeInTheDocument();
  expect(screen.queryByText(/Google Chrome|\[browser\]/)).not.toBeInTheDocument();
});

test("server Jira sign-in uses one session for the confirmed API and current workspace without daemon setup", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
  const { calls } = renderSetup("/sources/new/jira", {
    routes: {
      ...OSS_EDITION_ROUTE,
      "GET /api/v1/auth/jira-session": () => ({ origin: "https://jira.example.com", status: "expired", provider: "jira" }),
    },
  });
  await userEvent.click(await screen.findByRole("radio", { name: "Browser session" }));
  fireEvent.change(screen.getByLabelText("Jira Base URL"), { target: { value: "https://jira.example.com" } });
  await screen.findByDisplayValue("http://127.0.0.1:8765");
  await userEvent.click(await screen.findByRole("button", { name: "Confirm address" }));
  expect(screen.getByText("uv tool install --python 3.12 apive")).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: /Copy .*apive adapter auth jira refresh/ }));
  expect(writeText).toHaveBeenCalledWith(
    "APIVE_API_URL='http://127.0.0.1:8765' APIVE_EDITION= APIVE_API_TOKEN= apive adapter auth jira refresh --base-url https://jira.example.com --workspace-id local",
  );
  expect(screen.queryByText(/apive setup/)).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Jira Base URL"), { target: { value: "https://jira.example.com' extra" } });
  expect(screen.queryByText(/apive adapter auth jira refresh/)).not.toBeInTheDocument();
  expect(requestsTo(calls, "GET", "/api/cloud/local-agent/status")).toHaveLength(0);
});

test("a new Jira source can choose a browser session instead of a token", async () => {
  const { calls } = renderSetup("/sources/new/jira", {
    routes: {
      "POST /api/v1/sources": () => ({ ...CREATED, type: "jira" }),
      "GET /api/v1/auth/jira-session": () => ({ origin: "https://jira.example.com", status: "active", provider: "jira" }),
    },
  });

  await userEvent.click(await screen.findByRole("radio", { name: "Browser session" }));
  expect(screen.queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Jira Base URL"), "https://jira.example.com");
  await next();
  await userEvent.type(await screen.findByLabelText("Projects to Sync"), "PAY{Enter}");
  await next();
  await userEvent.type(await screen.findByLabelText("Source name"), "Payroll Jira");
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));

  const body = (await bodyOf(calls, "POST", "/api/v1/sources")) as { config: Record<string, unknown> };
  expect(body.config).toEqual({ base_url: "https://jira.example.com", auth_mode: "browser_cookie", projects: ["PAY"] });
});

test("Access is chosen on Details when creating in a shared workspace", async () => {
  const { calls } = renderSetup("/sources/new/confluence", {
    workspace: SHARED_WORKSPACE,
    routes: { "POST /api/v1/sources": () => CREATED },
  });

  await fillConfluence();
  await userEvent.type(screen.getByLabelText("Source name"), "Payroll wiki");
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));
  expect(await screen.findByText("Choose who can use this source.")).toBeInTheDocument();
  // Focus moves into the choice, whose group has no focus of its own.
  await waitFor(() => expect(screen.getByRole("radiogroup", { name: "Who can use this source?" })).toContainElement(document.activeElement as HTMLElement));
  await userEvent.click(screen.getByRole("radio", { name: /Everyone in this workspace/ }));
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));

  expect(await bodyOf(calls, "POST", "/api/v1/sources")).toMatchObject({ access_policy: "workspace" });
});

test("the settings page shows every section at once, with a section nav and a sticky Save changes", async () => {
  renderSetup("/sources/src-wiki/settings", { sources: [makeSource({ config: CONFLUENCE_CONFIG })] });

  expect(await screen.findByRole("heading", { name: "Payroll wiki", level: 1 })).toBeInTheDocument();
  expect(screen.getByText("Confluence", { selector: "p" })).toBeInTheDocument();
  const nav = await screen.findByRole("navigation", { name: "Settings sections" });
  expect(within(nav).getAllByRole("button").map((section) => section.textContent)).toEqual(["Confluence site", "Pages to sync", "Details"]);
  expect(within(nav).getByRole("button", { name: "Confluence site" })).toHaveAttribute("aria-current", "location");
  for (const heading of ["Confluence site", "Pages to sync", "Details"]) {
    expect(screen.getByRole("heading", { name: heading, level: 2 })).toBeInTheDocument();
  }
  expect(screen.getByLabelText("Spaces to Sync")).toBeInTheDocument();
  expect(screen.getByLabelText("Source name")).toHaveValue("Payroll wiki");
  expect(screen.queryByRole("button", { name: "Next" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Back" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  await userEvent.type(screen.getByLabelText("Source name"), " handbook");
  expect(screen.getByRole("button", { name: "Save changes" })).toBeEnabled();
});

test("the settings page shows a namespace field as a plain value it cannot change, and sends it unchanged", async () => {
  const { calls } = renderSetup("/sources/src-wiki/settings", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: { "PUT /api/v1/sources/src-wiki": () => ({ ok: true, id: "src-wiki" }) },
  });

  const site = await screen.findByRole("group", { name: "Wiki URL" });
  expect(site).toHaveTextContent("https://wiki.example.com");
  expect(site).toHaveAccessibleDescription("Set when the source was created.");
  expect(screen.queryByRole("textbox", { name: "Wiki URL" })).not.toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Spaces to Sync"), "OPS{Enter}");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  const body = (await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki")) as { config: Record<string, unknown> };
  expect(body.config).toEqual({ base_url: "https://wiki.example.com", sync_mode: "space", spaces: ["PAY", "OPS"] });
});

test("the settings page shows Access in a shared workspace as a plain value that names where it changes", async () => {
  renderSetup("/sources/src-wiki/settings", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG, access_policy: "workspace" })],
    workspace: SHARED_WORKSPACE,
  });

  const access = await screen.findByRole("group", { name: "Who can use this source?" });
  expect(access).toHaveTextContent("Everyone in this workspace");
  expect(access).toHaveAccessibleDescription("Change it with “Change who can use this source” in the source's menu.");
  expect(within(access).queryByRole("button")).not.toBeInTheDocument();
  expect(screen.queryByRole("radio", { name: /Everyone in this workspace/ })).not.toBeInTheDocument();
});

test.each([
  [
    "a member who cannot change who can use it",
    { capabilities: { ...makeSource().capabilities!, can_change_access: false } },
    "Set by the source owner.",
  ],
  [
    "an owner while its access change is under way",
    { access_state: "changing" as const },
    "An access change is under way. Open the source on the Sources page to follow it.",
  ],
])("the settings page tells %s why Access cannot change from the menu", async (_viewer, overrides, hint) => {
  renderSetup("/sources/src-wiki/settings", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG, access_policy: "workspace", ...overrides })],
    workspace: SHARED_WORKSPACE,
  });

  const access = await screen.findByRole("group", { name: "Who can use this source?" });
  expect(access).toHaveAccessibleDescription(hint);
});

test.each([
  ["details", "Details"],
  ["scope", "Pages to sync"],
  ["connection", "Confluence site"],
])("?step=%s scrolls to and focuses the %s heading", async (step, heading) => {
  renderSetup(`/sources/src-wiki/settings?step=${step}`, { sources: [makeSource({ config: CONFLUENCE_CONFIG })] });

  await waitFor(() => expect(screen.getByRole("heading", { name: heading, level: 2 })).toHaveFocus());
  expect(within(screen.getByRole("navigation", { name: "Settings sections" })).getByRole("button", { name: heading })).toHaveAttribute(
    "aria-current",
    "location",
  );
});

test("the section nav moves to a section and focuses its heading", async () => {
  renderSetup("/sources/src-wiki/settings", { sources: [makeSource({ config: CONFLUENCE_CONFIG })] });

  const nav = await screen.findByRole("navigation", { name: "Settings sections" });
  await userEvent.click(within(nav).getByRole("button", { name: "Details" }));

  await waitFor(() => expect(screen.getByRole("heading", { name: "Details", level: 2 })).toHaveFocus());
  expect(within(nav).getByRole("button", { name: "Details" })).toHaveAttribute("aria-current", "location");
});

test("a stored Confluence source with a root and a blank sync scope opens with page tree", async () => {
  const source = makeSource({ config: { base_url: "https://wiki.example.com", page_tree_root: "12345", pat_configured: true } });
  const { calls } = renderSetup("/sources/src-wiki/settings?step=scope", {
    sources: [source],
    routes: {
      "POST /api/v1/genes/confluence/config-check": () => ({ derived: { sync_mode: "page_tree" }, facts: [], issues: [] }),
    },
  });

  expect(await screen.findByRole("heading", { name: "Payroll wiki", level: 1 })).toBeInTheDocument();
  expect(await screen.findByRole("radio", { name: "This page tree" })).toBeChecked();
  expect(screen.getByLabelText("Page Tree Root")).toHaveValue("12345");
  expect(await bodyOf(calls, "POST", "/api/v1/genes/confluence/config-check")).toEqual({
    config: { base_url: "https://wiki.example.com", page_tree_root: "12345" },
    source_id: "src-wiki",
    executor: "server",
  });
});

test("a config_invalid refusal of a new source opens the step of the first field it names", async () => {
  renderSetup("/sources/new/confluence", {
    routes: {
      "POST /api/v1/sources": () =>
        errorResponse(400, {
          code: "config_invalid",
          message: "Wiki URL must use HTTPS. The site did not answer.",
          fields: [
            { key: "base_url", message: "Wiki URL must use HTTPS." },
            { key: null, message: "The site did not answer." },
          ],
        }),
    },
  });

  await fillConfluence();
  await userEvent.type(screen.getByLabelText("Source name"), "Payroll wiki");
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));

  expect(await screen.findByText("Wiki URL must use HTTPS.")).toBeInTheDocument();
  expect(screen.getByLabelText("Wiki URL")).toHaveAccessibleDescription(expect.stringContaining("Wiki URL must use HTTPS."));
  expect(screen.getByText("The site did not answer.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Confluence site, 1 issue" })).toHaveAttribute("aria-current", "step");
});

test("a refused save on the settings page focuses the first field in error, above a summary of every issue", async () => {
  renderSetup("/sources/src-wiki/settings", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: {
      "PUT /api/v1/sources/src-wiki": () =>
        errorResponse(400, {
          code: "config_invalid",
          message: "Refused.",
          fields: [
            { key: "spaces", message: "Space OPS does not exist." },
            { key: null, message: "The site did not answer." },
          ],
        }),
    },
  });

  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "OPS{Enter}");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  const summary = await screen.findByText("Correct these settings to save");
  const notice = summary.closest("[role]") ?? summary.parentElement!;
  expect(notice).toHaveTextContent("Spaces to Sync: Space OPS does not exist.");
  expect(notice).toHaveTextContent("The site did not answer.");
  await waitFor(() => expect(screen.getByLabelText("Spaces to Sync")).toHaveFocus());
  expect(within(screen.getByRole("navigation", { name: "Settings sections" })).getByRole("button", { name: "Pages to sync, 1 issue" })).toBeInTheDocument();
});

test("a member who cannot configure the connection is told once, in its section, what they can still change", async () => {
  const source = makeSource({ config: CONFLUENCE_CONFIG });
  renderSetup("/sources/src-wiki/settings", { sources: [{ ...source, capabilities: { ...source.capabilities!, can_configure_connection: false } }] });

  expect(await screen.findAllByText(/Only the source owner can change its connection and content/)).toHaveLength(1);
  const content = screen.getByRole("region", { name: "Pages to sync" });
  expect(content).toHaveTextContent("Set by the source owner");
  expect(within(content).queryByLabelText("Spaces to Sync")).not.toBeInTheDocument();
});

test("editing details without connection access never binds a missing computer", async () => {
  const source = deviceSource("secret");
  source.execution!.device = null;
  source.capabilities = { ...source.capabilities!, can_configure_connection: false };
  const { calls } = renderSetup("/sources/src-wiki/settings", {
    sources: [source],
    routes: { "PUT /api/v1/sources/src-wiki": () => ({ ok: true }) },
  });
  fireEvent.change(await screen.findByLabelText("Source name"), { target: { value: "Reference" } });
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
  expect(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki")).toMatchObject({ name: "Reference" });
  expect(requestsTo(calls, "GET", "/api/cloud/local-agent/status")).toHaveLength(0);
});

function refusedSave(fields: { key: string | null; message: string }[]): Record<string, Route> {
  return { "PUT /api/v1/sources/src-wiki": () => errorResponse(400, { code: "config_invalid", message: "Refused.", fields }) };
}

test("a refused save focuses the chosen radio of a choice in error", async () => {
  renderSetup("/sources/src-wiki/settings", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: refusedSave([{ key: "sync_mode", message: "Choose a sync scope this site offers." }]),
  });

  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "OPS{Enter}");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  await waitFor(() => expect(screen.getByRole("radio", { name: "Whole space" })).toHaveFocus());
});

test("a refused save focuses a setting that cannot change, shown as a plain value", async () => {
  renderSetup("/sources/src-wiki/settings?step=details", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: refusedSave([{ key: "base_url", message: "Wiki URL no longer answers." }]),
  });

  await userEvent.type(await screen.findByLabelText("Source name"), " handbook");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  await waitFor(() => expect(screen.getByRole("group", { name: "Wiki URL" })).toHaveFocus());
});

test("a save that fails without a field to correct moves focus to the notice that says so", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: { "PUT /api/v1/sources/src-wiki": () => errorResponse(500, { code: "internal_error", message: "The server failed." }) },
  });

  await userEvent.type(await screen.findByLabelText("Source name"), " handbook");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  const notice = await screen.findByText("Could not save the source");
  await waitFor(() => expect(notice.closest("#setup-form-notices")).toHaveFocus());
});

test("editing a scope field previews the transition beside Check setup and save sends expected_scope_transition_id", async () => {
  const source = makeSource({ config: CONFLUENCE_CONFIG, scope_transition: makeScopeTransition() });
  const { calls } = renderSetup("/sources/src-wiki/settings?step=scope", {
    sources: [source],
    routes: {
      "POST /api/v1/sources/src-wiki/scope-change-preview": () => ({ outcome: "supersedes_transition", open_transition: true, refusal: null }),
      "PUT /api/v1/sources/src-wiki": () => ({ ok: true, id: "src-wiki" }),
    },
  });

  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "OPS{Enter}");

  const notice = await screen.findByText("This replaces the scope change in progress");
  const content = screen.getByRole("region", { name: "Pages to sync" });
  expect(content).toContainElement(notice);
  expect(content).toContainElement(screen.getByRole("button", { name: "Check setup" }));
  expect(await bodyOf(calls, "POST", "/api/v1/sources/src-wiki/scope-change-preview")).toEqual({
    config: { base_url: "https://wiki.example.com", sync_mode: "space", spaces: ["PAY", "OPS"] },
  });
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
  expect(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki")).toEqual({
    name: "Payroll wiki",
    sync_schedule: { enabled: false, interval_minutes: 1440 },
    project_binding: { mode: "fixed", project_key: "PAY" },
    config: { base_url: "https://wiki.example.com", sync_mode: "space", spaces: ["PAY", "OPS"] },
    expected_scope_transition_id: "scope-transition-1",
  });
});

test("a refused scope change explains why and blocks save", async () => {
  const source = makeSource({ config: CONFLUENCE_CONFIG });
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [source],
    routes: {
      "POST /api/v1/sources/src-wiki/scope-change-preview": () => ({
        outcome: "refused",
        open_transition: false,
        refusal: { code: "source_provider_namespace_immutable", message: null, mode: null },
      }),
    },
  });

  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "OPS{Enter}");

  expect(await screen.findByText("This change cannot be saved")).toBeInTheDocument();
  expect(screen.getByText(/points the source at another site or project/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  expect(screen.getByText("Save changes waits until the scope change can be made. The reason is in the Pages to sync section.")).toBeInTheDocument();
});

test("saving during a running sync stops it, waits for the run to end, then saves", async () => {
  const { calls } = renderSetup("/sources/src-wiki/settings", {
    sources: [running(makeSource({ config: CONFLUENCE_CONFIG }))],
    routes: {
      "POST /api/v1/sources/src-wiki/sync/stop": () => ({ source_id: "src-wiki", outcome: "stopping", run_id: "ssr-1", local_agent_job_ids: [] }),
      "GET /api/v1/sources/src-wiki/sync-runs/ssr-1": () => ({ run_id: "ssr-1", status: "failed" }),
      "PUT /api/v1/sources/src-wiki": () => ({ ok: true, id: "src-wiki" }),
    },
  });

  expect(await screen.findByText("A sync of this source is running")).toBeInTheDocument();
  const name = await screen.findByLabelText("Source name");
  await userEvent.clear(name);
  await userEvent.type(name, "Payroll handbook");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
  const dialog = await screen.findByRole("dialog", { name: "Stop the sync and save?" });
  expect(requestsTo(calls, "PUT", "/api/v1/sources/src-wiki")).toHaveLength(0);

  await userEvent.click(within(dialog).getByRole("button", { name: "Stop the sync and save" }));

  const body = (await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki")) as { name: string };
  expect(body.name).toBe("Payroll handbook");
  expect(requestsTo(calls, "POST", "/api/v1/sources/src-wiki/sync/stop")).toHaveLength(1);
  expect(requestsTo(calls, "GET", "/api/v1/sources/src-wiki/sync-runs/ssr-1")).toHaveLength(1);
  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent(/^\/sources$/);
});

test("Wait keeps the edit and does not stop the sync", async () => {
  const { calls } = renderSetup("/sources/src-wiki/settings", {
    sources: [running(makeSource({ config: CONFLUENCE_CONFIG }))],
  });

  const name = await screen.findByLabelText("Source name");
  await userEvent.clear(name);
  await userEvent.type(name, "Payroll handbook");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
  const dialog = await screen.findByRole("dialog", { name: "Stop the sync and save?" });
  await userEvent.click(within(dialog).getByRole("button", { name: "Wait" }));

  await waitFor(() => expect(screen.queryByRole("dialog", { name: "Stop the sync and save?" })).not.toBeInTheDocument());
  expect(screen.getByLabelText("Source name")).toHaveValue("Payroll handbook");
  expect(requestsTo(calls, "POST", "/api/v1/sources/src-wiki/sync/stop")).toHaveLength(0);
  expect(requestsTo(calls, "PUT", "/api/v1/sources/src-wiki")).toHaveLength(0);
});

test("a blank secret keeps the stored token", async () => {
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: { "PUT /api/v1/sources/src-wiki": () => ({ ok: true, id: "src-wiki" }) },
  });

  const token = await screen.findByLabelText("Personal Access Token");
  expect(token).toHaveValue("");
  expect(token).toHaveAccessibleDescription(expect.stringContaining("A value is stored. Leave this blank to keep it."));
  await userEvent.click(screen.getByRole("radio", { name: "This page tree" }));
  await userEvent.type(screen.getByLabelText("Page Tree Root"), "12345");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  const body = (await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki")) as { config: Record<string, unknown> };
  expect(body.config).toEqual({ base_url: "https://wiki.example.com", sync_mode: "page_tree", spaces: ["PAY"], page_tree_root: "12345" });
});

test("leaving with unsaved changes asks first", async () => {
  renderSetup("/sources/new/confluence");

  await userEvent.type(await screen.findByLabelText("Wiki URL"), "https://wiki.example.com");
  await userEvent.click(screen.getByText("Cancel", { selector: "a" }));
  const dialog = await screen.findByRole("dialog", { name: "Leave without saving?" });
  await userEvent.click(within(dialog).getByRole("button", { name: "Keep editing" }));
  expect(screen.getByLabelText("Wiki URL")).toHaveValue("https://wiki.example.com");

  await userEvent.click(screen.getByText("Cancel", { selector: "a" }));
  await userEvent.click(within(await screen.findByRole("dialog", { name: "Leave without saving?" })).getByRole("button", { name: "Leave without saving" }));
  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent(/^\/sources$/);
});

/** A device's one-time public key, as a credential_key job answers it. */
const DEVICE_PUBLIC_KEY = "BL18c7iLLptM7aYgIrLai-Exk6W1btwm5994QuJM0LXrBgWtp72oOsaiuA1-MUBA-kf_Frg7rIXO2wFEUbt85xo";

/** A Source that runs on the viewer's device, which no device report names yet. */
function deviceSource(
  credential: "secret" | "browser_session",
  overrides: Partial<Source> = {},
  site: string | null = null,
  token: SourceExecutionDevice["token"] = null,
): Source {
  return makeSource({
    config: { base_url: "https://wiki.example.com", sync_mode: "space", spaces: ["PAY"] },
    connection_status: { state: "action_required", reason: "authentication" },
    ownership: { ...makeSource().ownership, execution_owner_user_id: "local", viewer_is_execution_owner: true },
    execution: {
      kind: "local_agent",
      operation: "document_acquisition",
      credential_site: site,
      device: {
        id: "dev-1",
        name: "Alex's MacBook",
        state: "online",
        not_ready: [],
        installed_version: "0.2.0b7",
        required_version: "0.2.0b7",
        credential,
        token,
      },
    },
    ...overrides,
  });
}

/**
 * Config-check for a stored device Source, answering as the server does for
 * the executor the request names: on its device the server holds no token, so
 * a typed one is refused; on the server the token is required.
 */
async function deviceSourceConfigCheck(request: Request) {
  const { config, executor } = (await request.clone().json()) as { config: Record<string, unknown>; executor?: string };
  const answer = { ...NO_ISSUES, credential_site: originOf(config.base_url) };
  if ((executor ?? "device") === "device") {
    return config.pat ? { ...answer, issues: [{ key: "pat", message: "The token is stored on the device that runs this source, not on the server." }] } : answer;
  }
  return config.pat ? answer : { ...answer, issues: [{ key: "pat", message: "Personal Access Token is required." }] };
}

async function chooseMyComputer() {
  await userEvent.click(await screen.findByRole("radio", { name: /Local sync/ }));
}

/** From a create page's content step: moves on to Details, names the source and creates it. */
async function createNamed(name: string) {
  await next();
  await userEvent.type(await screen.findByLabelText("Source name"), name);
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));
}

/** The settings page's section nav. */
function sectionNav() {
  return within(screen.getByRole("navigation", { name: "Settings sections" }));
}

test("Where it runs on My computer creates the source on the chosen computer without its secret", async () => {
  let sources: Source[] = [];
  const { calls } = renderSetup("/sources/new/confluence", {
    routes: {
      "GET /api/v1/sources": () => ({ data: sources }),
      "POST /api/v1/sources": () => {
        sources = [deviceSource("secret", { id: "src-new", name: "Team wiki" }, WIKI)];
        return { ...CREATED, name: "Team wiki" };
      },
      "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus(),
    },
  });

  expect(await screen.findByRole("radio", { name: /Apive server/ })).toBeChecked();
  await chooseMyComputer();
  // A single computer is chosen already, and its card holds the token fields, with no other computer to change to.
  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(within(card).getByText("Alex's MacBook")).toBeInTheDocument();
  expect(within(card).getByText("Online")).toBeInTheDocument();
  expect(within(card).getByLabelText("Personal Access Token")).toHaveValue("");
  expect(within(card).queryByRole("button", { name: "Change computer" })).not.toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Wiki URL"), "https://wiki.example.com");
  await next();
  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "PAY{Enter}");
  await createNamed("Team wiki");

  expect(await bodyOf(calls, "POST", "/api/v1/sources")).toMatchObject({
    executor: "device",
    execution_device_id: "dev-1",
    config: { base_url: "https://wiki.example.com", spaces: ["PAY"] },
  });
  const created = (await bodyOf(calls, "POST", "/api/v1/sources")) as { config: Record<string, unknown> };
  expect(created.config).not.toHaveProperty("pat");
  expect(requestsTo(calls, "POST", "/api/v1/genes/confluence/preview-discovery")).toHaveLength(0);
  // Empty token fields only create the source, whose settings then show what its computer reports.
  expect(await screen.findByRole("heading", { name: "Team wiki", level: 1 })).toBeInTheDocument();
  expect(within(await screen.findByRole("region", { name: "Your computer" })).getByText("Token required")).toBeInTheDocument();
  expect(sectionNav().getByRole("button", { name: /^Confluence site/ })).toHaveAttribute("aria-current", "location");
  expect(requestsTo(calls, "POST", "/api/v1/local-agent/jobs")).toHaveLength(0);
});

test.each([
  ["no device", [], "Connect your computer", "Start setup"],
  ["an offline device chosen", [makeDevice({ status: "offline" })], "Start Apive on that computer", "apive daemon start"],
  ["a device that needs an update chosen", [makeDevice({ acquisition_contracts: { confluence: 1 } })], "Update Apive on that computer", "apive upgrade"],
])("Where it runs disables Create source with %s and shows the step that makes it ready", async (_, devices, step, command) => {
  renderSetup("/sources/new/confluence?step=connection", {
    routes: { "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus(devices) },
  });

  await chooseMyComputer();
  expect(await screen.findByText(step)).toBeInTheDocument();
  expect(screen.getByText(command)).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Wiki URL"), "https://wiki.example.com");
  await next();
  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "PAY{Enter}");
  await next();
  expect(await screen.findByRole("button", { name: "Create source" })).toBeDisabled();
  expect(screen.getByText("Create source waits for the computer that runs this source. Its status is in the Confluence site step.")).toBeInTheDocument();

  await userEvent.click(screen.getByRole("button", { name: /^Confluence site/ }));
  await userEvent.click(await screen.findByRole("radio", { name: /Apive server/ }));
  expect(screen.getByLabelText("Personal Access Token")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: /^Details/ }));
  expect(await screen.findByRole("button", { name: "Create source" })).toBeEnabled();
});

test("Save changes says beside it that it waits for the chosen computer the settings page moves a source to", async () => {
  renderSetup("/sources/src-wiki/settings", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: { "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([makeDevice({ status: "offline" })]) },
  });

  await screen.findByLabelText("Source name");
  await chooseMyComputer();
  expect(await screen.findByText("Start Apive on that computer")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  expect(
    screen.getByText("Save changes waits for the computer that runs this source. Its status is in the Confluence site section."),
  ).toBeInTheDocument();
});

test("a server source moves to My computer through the executor change, and empty token fields only move it", async () => {
  const { calls } = renderSetup("/sources/src-wiki/settings", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: moveToDeviceRoutes([]),
  });

  await screen.findByLabelText("Source name");
  await chooseMyComputer();
  expect(await screen.findByRole("region", { name: "Your computer" })).toHaveTextContent("Alex's MacBook");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki/executor")).toEqual({ executor: "device", execution_device_id: "dev-1" });
  // The page stays on the source's connection step, whose computer shows what it reports.
  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(await within(step).findByText("Waiting for Alex's MacBook")).toBeInTheDocument();
  expect(within(step).getByRole("button", { name: "Enter a token" })).toBeInTheDocument();
  expect(sectionNav().getByRole("button", { name: /^Confluence site/ })).toHaveAttribute("aria-current", "location");
  expect(screen.getByRole("heading", { name: "Payroll wiki", level: 1 })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  expect(requestsTo(calls, "PUT", "/api/v1/sources/src-wiki")).toHaveLength(0);
  expect(requestsTo(calls, "POST", "/api/v1/local-agent/jobs")).toHaveLength(0);
});

/**
 * The routes of a server Source that Save changes moves to My computer: the executor change, after which the Sources
 * list answers it as running on Alex's MacBook for `site` (wiki.example.com unless given), which has not reported it
 * yet, and the jobs of a token entry, or `store` instead.
 */
function moveToDeviceRoutes(
  created: Parameters<typeof setupJobRoutes>[1],
  { store, site = WIKI }: { store?: FakeSetupJob; site?: string | null } = {},
): Record<string, Route> {
  let current: Source = makeSource({ config: CONFLUENCE_CONFIG });
  return {
    ...setupJobRoutes(tokenEntryJobs(store), created),
    "GET /api/v1/sources": () => ({ data: [current] }),
    "PUT /api/v1/sources/src-wiki/executor": () => {
      current = deviceSource("secret", { connection_status: null }, site);
      return { executor: "device", cancelled_jobs: 0 };
    },
  };
}

test("a server source moving to My computer shows the computer's card in the token field's place, keeping what was typed", async () => {
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: {
      "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus(),
      "PUT /api/v1/sources/src-wiki": () => ({ ok: true, id: "src-wiki" }),
    },
  });

  await userEvent.type(await screen.findByLabelText("Personal Access Token"), "token-2");
  await chooseMyComputer();

  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(screen.getByLabelText("Wiki URL").compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  const field = within(card).getByLabelText("Personal Access Token");
  expect(field).toHaveValue("token-2");
  // The type names its site by the Wiki URL, so the card asks what the token is used for, starting with the site.
  expect(within(card).getByRole("radio", { name: "Every Confluence source at wiki.example.com" })).toBeChecked();
  expect(field).toHaveAccessibleDescription("Kept on Alex's MacBook. Other Confluence sources at wiki.example.com on Alex's MacBook use it too.");
  // Save changes stays the page's one action; the card has no Save token of its own before the source runs there.
  expect(within(card).queryByRole("button", { name: "Save token" })).not.toBeInTheDocument();
  await userEvent.clear(field);
  await userEvent.type(field, "token-3");

  // Back on the server, the field holds what was typed, and Save changes sends it to the server as before.
  await userEvent.click(screen.getByRole("radio", { name: /Apive server/ }));
  expect(screen.queryByRole("region", { name: "Your computer" })).not.toBeInTheDocument();
  expect(screen.getByLabelText("Personal Access Token")).toHaveValue("token-3");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  const body = (await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki")) as { config: Record<string, unknown> };
  expect(body.config).toMatchObject({ pat: "token-3" });
  expect(requestsTo(calls, "POST", "/api/v1/local-agent/jobs")).toHaveLength(0);
});

test("Change computer on the chosen computer's card opens the choice in its place, and the typed token stays", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: {
      "GET /api/cloud/local-agent/status": () =>
        makeLocalSyncStatus([makeDevice(), makeDevice({ device_id: "dev-desktop", name: "Alex's desktop" })]),
    },
  });

  await chooseMyComputer();
  await userEvent.click(await screen.findByRole("radio", { name: /Alex's MacBook/ }));
  const card = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(card).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.click(within(card).getByRole("button", { name: "Change computer" }));
  await userEvent.click(await screen.findByRole("radio", { name: /Alex's desktop/ }));

  const desktop = await screen.findByRole("region", { name: "Your computer" });
  expect(within(desktop).getByText("Alex's desktop")).toBeInTheDocument();
  expect(within(desktop).getByLabelText("Personal Access Token")).toHaveValue("typed-token-123");

  // Cancel keeps the computer chosen before, with its card and the typed token.
  await userEvent.click(within(desktop).getByRole("button", { name: "Change computer" }));
  await userEvent.click(within(await screen.findByRole("region", { name: "Your computers" })).getByRole("button", { name: "Cancel" }));
  const kept = await screen.findByRole("region", { name: "Your computer" });
  expect(within(kept).getByText("Alex's desktop")).toBeInTheDocument();
  expect(within(kept).getByLabelText("Personal Access Token")).toHaveValue("typed-token-123");
});

test("Save changes moves a server source to My computer, then enters the typed token there and shows Token saved", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: moveToDeviceRoutes(created),
  });

  await chooseMyComputer();
  const card = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(card).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  // The source's own device step replaces the chosen computer's card once the token's result is known.
  const saved = await screen.findByText("Token saved");
  const step = screen.getByRole("region", { name: "Your computer" });
  expect(step).toContainElement(saved);
  expect(
    within(step).getByText("wiki.example.com accepted it. Alex's MacBook keeps it for every Confluence source at wiki.example.com."),
  ).toBeInTheDocument();
  expect(within(step).getAllByRole("status")).toHaveLength(1);
  // The source moved first, then its computer made the key and stored the sealed token.
  expect(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki/executor")).toEqual({ executor: "device", execution_device_id: "dev-1" });
  const move = calls.findIndex((request) => new URL(request.url).pathname === "/api/v1/sources/src-wiki/executor");
  const firstJob = calls.findIndex((request) => request.method === "POST" && new URL(request.url).pathname === "/api/v1/local-agent/jobs");
  expect(move).toBeLessThan(firstJob);
  expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_store"]);
  expect(created[0]).toMatchObject({ source_id: "src-wiki", device_id: "dev-1" });
  expect(created[1]).toMatchObject({ source_id: "src-wiki", device_id: "dev-1", payload: { key_job_id: "laj-credential_key", scope: "site" } });
  expect(JSON.stringify(created)).not.toContain("typed-token-123");
  expect(JSON.stringify(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki/executor"))).not.toContain("typed-token-123");
  // The page stays on the source's settings, saved, with nothing left to save.
  expect(screen.getByRole("heading", { name: "Payroll wiki", level: 1 })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
});

test("Save changes says what it waits for while it enters the typed token", async () => {
  const routes = moveToDeviceRoutes([]);
  const queue = routes["POST /api/v1/local-agent/jobs"]!;
  const release: Partial<Record<string, () => void>> = {};
  routes["POST /api/v1/local-agent/jobs"] = async (request) => {
    const { operation } = (await request.clone().json()) as { operation: string };
    await new Promise<void>((resolve) => (release[operation] = resolve));
    return queue(request);
  };
  renderSetup("/sources/src-wiki/settings?step=connection", { sources: [makeSource({ config: CONFLUENCE_CONFIG })], routes });

  await chooseMyComputer();
  await userEvent.type(within(await screen.findByRole("region", { name: "Your computer" })).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await screen.findByRole("button", { name: "Waiting for Alex's MacBook…" })).toBeDisabled();
  // Where it runs holds while the token is entered on the chosen computer.
  expect(screen.getByRole("radio", { name: /Apive server/ })).toHaveAttribute("aria-disabled", "true");
  await waitFor(() => expect(release.credential_key).toBeDefined());
  release.credential_key!();
  expect(await screen.findByRole("button", { name: "Checking the token…" })).toBeDisabled();
  await waitFor(() => expect(release.credential_store).toBeDefined());
  release.credential_store!();
  expect(await screen.findByText("Token saved")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save changes" })).toHaveTextContent(/^Save changes$/);
});

test("an edit made while Save changes enters the typed token stays unsaved", async () => {
  const routes = moveToDeviceRoutes([]);
  const queue = routes["POST /api/v1/local-agent/jobs"]!;
  let release: (() => void) | undefined;
  routes["POST /api/v1/local-agent/jobs"] = async (request) => {
    const { operation } = (await request.clone().json()) as { operation: string };
    if (operation === "credential_key") await new Promise<void>((resolve) => (release = resolve));
    return queue(request);
  };
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: { ...routes, "PUT /api/v1/sources/src-wiki": () => ({ ok: true, id: "src-wiki" }) },
  });

  await chooseMyComputer();
  await userEvent.type(within(await screen.findByRole("region", { name: "Your computer" })).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await screen.findByRole("button", { name: "Waiting for Alex's MacBook…" });
  const name = screen.getByLabelText("Source name");
  await userEvent.clear(name);
  await userEvent.type(name, "Payroll handbook");
  await waitFor(() => expect(release).toBeDefined());
  release!();

  expect(await screen.findByText("Token saved")).toBeInTheDocument();
  // The move saved what it sent; the name changed meanwhile is still to save.
  expect(requestsTo(calls, "PUT", "/api/v1/sources/src-wiki")).toHaveLength(0);
  expect(screen.getByLabelText("Source name")).toHaveValue("Payroll handbook");
  const save = screen.getByRole("button", { name: "Save changes" });
  expect(save).toBeEnabled();
  await userEvent.click(save);
  expect(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki")).toMatchObject({ name: "Payroll handbook" });
});

test("a token the provider refuses at Save changes keeps the moved source on its settings, with the refusal at open fields", async () => {
  const refused: FakeSetupJob = {
    status: "failed",
    result: { operation: "credential_store", authenticated: false, error: "401 Unauthorized for token [redacted]", error_type: "HTTPError" },
  };
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: moveToDeviceRoutes(created, { store: refused }),
  });

  await chooseMyComputer();
  await userEvent.type(within(await screen.findByRole("region", { name: "Your computer" })).getByLabelText("Personal Access Token"), "wrong-token");
  // Saved with another section in view, the result moves to the connection section, where the device step shows it.
  await userEvent.click(sectionNav().getByRole("button", { name: "Details" }));
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("401 Unauthorized for token [redacted]");
  const step = screen.getByRole("region", { name: "Your computer" });
  expect(step).toContainElement(alert);
  expect(sectionNav().getByRole("button", { name: /^Confluence site/ })).toHaveAttribute("aria-current", "location");
  expect(within(step).getByText("Waiting for Alex's MacBook")).toBeInTheDocument();
  expect(within(step).queryByText("Token saved")).not.toBeInTheDocument();
  expect(within(step).getByLabelText("Personal Access Token")).toHaveValue("");
  expect(screen.getByRole("heading", { name: "Payroll wiki", level: 1 })).toBeInTheDocument();

  // The owner corrects it there with Save token, which replaces the refusal with its own result.
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "right-token");
  await userEvent.click(within(step).getByRole("button", { name: "Save token" }));
  await waitFor(() => expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_store", "credential_key", "credential_store"]));
});

test("leaving while Create source enters the typed token asks nothing, since the source exists", async () => {
  let sources: Source[] = [];
  renderSetup("/sources/new/confluence", {
    routes: {
      ...setupJobRoutes(tokenEntryJobs()),
      "POST /api/v1/local-agent/jobs": () => new Promise<never>(() => undefined),
      "GET /api/v1/sources": () => ({ data: sources }),
      "POST /api/v1/sources": () => {
        sources = [deviceSource("secret", { id: "src-new", name: "Team wiki" }, WIKI)];
        return { ...CREATED, name: "Team wiki" };
      },
    },
  });

  await chooseMyComputer();
  await userEvent.type(screen.getByLabelText("Wiki URL"), "https://wiki.example.com");
  await userEvent.type(within(await screen.findByRole("region", { name: "Your computer" })).getByLabelText("Personal Access Token"), "typed-token-123");
  await next();
  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "PAY{Enter}");
  await createNamed("Team wiki");
  await screen.findByRole("button", { name: "Waiting for Alex's MacBook…" });

  await userEvent.click(screen.getByText("Cancel", { selector: "a" }));
  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent(/^\/sources$/);
  expect(screen.queryByRole("dialog", { name: "Leave without saving?" })).not.toBeInTheDocument();
});

/** The viewer's computer, which keeps the Confluence token for wiki.example.com that `sources` Sources there use. */
function keepsWikiToken(sources = 2) {
  return makeLocalSyncStatus([makeDevice({ site_tokens: [{ source_type: "confluence", origin: WIKI, sources }] })]);
}

test("a chosen computer that keeps the site's token says the source uses it, and Save changes only moves the source", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: { ...moveToDeviceRoutes(created), "GET /api/cloud/local-agent/status": () => keepsWikiToken() },
  });

  // A token typed for the server stays in the form, but the closed fields never enter it.
  await userEvent.type(await screen.findByLabelText("Personal Access Token"), "server-token");
  await chooseMyComputer();
  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(within(card).getByRole("status")).toHaveTextContent("Uses Alex's MacBook's token");
  expect(
    within(card).getByText(
      "Alex's MacBook keeps one Confluence token for wiki.example.com, which 2 sources use. This source uses it too once saved, and Alex's MacBook checks it then.",
    ),
  ).toBeInTheDocument();
  expect(within(card).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
  expect(within(card).queryByRole("radio")).not.toBeInTheDocument();
  expect(within(card).getByRole("button", { name: "Replace token" })).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki/executor")).toEqual({ executor: "device", execution_device_id: "dev-1" });
  expect(await within(await screen.findByRole("region", { name: "Your computer" })).findByText("Waiting for Alex's MacBook")).toBeInTheDocument();
  expect(created).toEqual([]);
  expect(requestsTo(calls, "POST", "/api/v1/local-agent/jobs")).toHaveLength(0);
});

test("Replace token on the chosen computer's card opens the fields for the site, and Save changes enters the typed token", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const routes = moveToDeviceRoutes(created);
  const queue = routes["POST /api/v1/local-agent/jobs"]!;
  const release: Partial<Record<string, () => void>> = {};
  routes["POST /api/v1/local-agent/jobs"] = async (request) => {
    const { operation } = (await request.clone().json()) as { operation: string };
    await new Promise<void>((resolve) => (release[operation] = resolve));
    return queue(request);
  };
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: { ...routes, "GET /api/cloud/local-agent/status": () => keepsWikiToken(1) },
  });

  await chooseMyComputer();
  const card = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.click(within(card).getByRole("button", { name: "Replace token" }));
  expect(within(card).getByRole("radio", { name: "Every Confluence source at wiki.example.com" })).toBeChecked();
  expect(within(card).getByRole("radiogroup", { name: "Use it for" })).toHaveAccessibleDescription(
    "Replaces the token Alex's MacBook keeps for wiki.example.com, which 1 other source uses. Alex's MacBook then checks it again with that source.",
  );
  // Cancel closes the fields again, dropping what was typed, and the card says the source uses the kept token.
  await userEvent.type(within(card).getByLabelText("Personal Access Token"), "dropped-token");
  await userEvent.click(within(card).getByRole("button", { name: "Cancel" }));
  expect(within(card).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
  await waitFor(() => expect(within(card).getByText("Uses Alex's MacBook's token").closest("[tabindex='-1']")).toHaveFocus());

  await userEvent.click(within(card).getByRole("button", { name: "Replace token" }));
  expect(within(card).getByLabelText("Personal Access Token")).toHaveValue("");
  await userEvent.type(within(card).getByLabelText("Personal Access Token"), "rotated-token");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  // The card keeps the fields it enters the token from, held, until the entry ends.
  const entering = () => {
    const held = within(screen.getByRole("region", { name: "Your computer" }));
    expect(held.getByLabelText("Personal Access Token")).toBeDisabled();
    expect(held.queryByText("Uses Alex's MacBook's token")).not.toBeInTheDocument();
    expect(held.queryByRole("button", { name: "Replace token" })).not.toBeInTheDocument();
  };
  await screen.findByRole("button", { name: "Waiting for Alex's MacBook…" });
  entering();
  await waitFor(() => expect(release.credential_key).toBeDefined());
  release.credential_key!();
  await screen.findByRole("button", { name: "Checking the token…" });
  entering();
  await waitFor(() => expect(release.credential_store).toBeDefined());
  release.credential_store!();

  expect(await screen.findByText("Token saved")).toBeInTheDocument();
  expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_store"]);
  expect(created[1]).toMatchObject({ source_id: "src-wiki", device_id: "dev-1", payload: { scope: "site" } });
  expect(JSON.stringify(created)).not.toContain("rotated-token");
});

test("the chosen computer's card recognises a site's token that only another workspace's sources use", async () => {
  // This workspace lists no other source on the computer; the server counts the computer's sources in every workspace.
  renderSetup("/sources/new/confluence?step=connection", {
    routes: { "GET /api/v1/sources": () => ({ data: [] }), "GET /api/cloud/local-agent/status": () => keepsWikiToken(1) },
  });

  await chooseMyComputer();
  await userEvent.type(screen.getByLabelText("Wiki URL"), "HTTPS://Wiki.Example.com:443/display/PAY");
  // Leaving the field asks the server, which names the site.
  await userEvent.tab();
  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(await within(card).findByText("Uses Alex's MacBook's token")).toBeInTheDocument();
  expect(within(card).getByText(/which 1 source uses\./)).toBeInTheDocument();
  expect(within(card).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
});

/**
 * Mistypes the Wiki URL as wiki.example.co, a site the computer keeps no token for, which `fixWikiUrl` fixes; leaving
 * the field asks the server, which names the site.
 */
async function mistypeWikiUrl() {
  const url = await screen.findByLabelText("Wiki URL");
  await userEvent.clear(url);
  await userEvent.type(url, "https://wiki.example.co");
  await userEvent.tab();
}

async function fixWikiUrl() {
  await userEvent.type(screen.getByLabelText("Wiki URL"), "m");
  await userEvent.tab();
}

test("a token typed in the open fields stays open to replace the site's kept token once the Wiki URL names that site", async () => {
  renderSetup("/sources/new/confluence", {
    routes: { "GET /api/cloud/local-agent/status": () => keepsWikiToken(1) },
  });

  await chooseMyComputer();
  await mistypeWikiUrl();
  const card = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(card).getByLabelText("Personal Access Token"), "typed-token-123");
  // Fixing the Wiki URL names the site the computer keeps a token for; the typed token now replaces it.
  await fixWikiUrl();
  expect(within(card).getByLabelText("Personal Access Token")).toHaveValue("typed-token-123");
  expect(within(card).queryByText("Uses Alex's MacBook's token")).not.toBeInTheDocument();
  expect(await within(card).findByRole("radiogroup", { name: "Use it for" })).toHaveAccessibleDescription(
    "Replaces the token Alex's MacBook keeps for wiki.example.com, which 1 other source uses. Alex's MacBook then checks it again with that source.",
  );
});

test("a token typed in the open fields stays open to replace the kept token when Change computer picks a computer that keeps it", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: {
      "GET /api/cloud/local-agent/status": () =>
        makeLocalSyncStatus([
          makeDevice(),
          makeDevice({
            device_id: "dev-desktop",
            name: "Alex's desktop",
            site_tokens: [{ source_type: "confluence", origin: WIKI, sources: 1 }],
          }),
        ]),
    },
  });

  await chooseMyComputer();
  await userEvent.click(await screen.findByRole("radio", { name: /Alex's MacBook/ }));
  const card = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(card).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.click(within(card).getByRole("button", { name: "Change computer" }));
  await userEvent.click(await screen.findByRole("radio", { name: /Alex's desktop/ }));

  const desktop = await screen.findByRole("region", { name: "Your computer" });
  expect(within(desktop).getByLabelText("Personal Access Token")).toHaveValue("typed-token-123");
  expect(within(desktop).queryByText("Uses Alex's desktop's token")).not.toBeInTheDocument();
  expect(within(desktop).getByRole("radiogroup", { name: "Use it for" })).toHaveAccessibleDescription(
    "Replaces the token Alex's desktop keeps for wiki.example.com, which 1 other source uses. Alex's desktop then checks it again with that source.",
  );
});

test("empty fields close once the Wiki URL names a site the chosen computer keeps a token for", async () => {
  renderSetup("/sources/new/confluence", {
    routes: { "GET /api/cloud/local-agent/status": () => keepsWikiToken(1) },
  });

  await chooseMyComputer();
  await mistypeWikiUrl();
  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(within(card).getByLabelText("Personal Access Token")).toBeInTheDocument();
  await fixWikiUrl();
  expect(await within(card).findByText("Uses Alex's MacBook's token")).toBeInTheDocument();
  expect(within(card).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
});

test("a chosen computer without the site's token keeps the fields open and says what storing it for the site means", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: {
      "GET /api/cloud/local-agent/status": () =>
        makeLocalSyncStatus([
          makeDevice({
            site_tokens: [
              { source_type: "confluence", origin: "https://docs.example.com", sources: 2 },
              { source_type: "jira", origin: WIKI, sources: 1 },
            ],
          }),
        ]),
    },
  });

  await chooseMyComputer();
  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(within(card).queryByText("Uses Alex's MacBook's token")).not.toBeInTheDocument();
  expect(within(card).getByLabelText("Personal Access Token")).toBeInTheDocument();
  expect(within(card).getByRole("radio", { name: "Every Confluence source at wiki.example.com" })).toBeChecked();
  expect(within(card).getByRole("radiogroup", { name: "Use it for" })).toHaveAccessibleDescription(
    "Kept on Alex's MacBook. Other Confluence sources at wiki.example.com on Alex's MacBook use it too.",
  );
  expect(within(card).queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();
});

test("a token typed before the move is kept for this source alone when Use it for says so, keeping what was typed", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: moveToDeviceRoutes(created),
  });

  await chooseMyComputer();
  const card = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(card).getByLabelText("Personal Access Token"), "own-token");
  await userEvent.click(within(card).getByRole("radio", { name: "This source only" }));
  expect(within(card).getByLabelText("Personal Access Token")).toHaveValue("own-token");
  expect(within(card).getByRole("radiogroup", { name: "Use it for" })).toHaveAccessibleDescription("Kept on Alex's MacBook for this source only.");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  const kept = await screen.findByText("wiki.example.com accepted it. Alex's MacBook keeps it for this source only.");
  expect(screen.getByRole("region", { name: "Your computer" })).toContainElement(kept);
  expect(created[1]).toMatchObject({ source_id: "src-wiki", device_id: "dev-1", payload: { scope: "source" } });
});

test("the chosen computer's card of a type that keeps each token per source asks no Use it for", async () => {
  renderSetup("/sources/new/notion?step=connection", {
    routes: { "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus() },
  });

  await chooseMyComputer();
  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(within(card).queryByRole("radiogroup", { name: "Use it for" })).not.toBeInTheDocument();
  expect(within(card).getByLabelText("Internal connection token")).toHaveAccessibleDescription("Kept on Alex's MacBook for this source only.");
});

test("a server source's card names the site the server reports for it before the page's own check answers", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG, execution: { kind: "server", operation: null, credential_site: WIKI } })],
    routes: {
      "POST /api/v1/genes/confluence/config-check": () => new Promise<never>(() => undefined),
      "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus(),
    },
  });

  await chooseMyComputer();
  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(within(card).getByRole("radio", { name: "Every Confluence source at wiki.example.com" })).toBeChecked();
});

const REPO_HOST = "https://github.example.com";
const HANDBOOK_REPO = `${REPO_HOST}/acme/handbook`;

/** Config-check as the server answers a GitHub repository configuration: the site is the host of the repository. */
async function repoCheck(request: Request) {
  const { config } = (await request.clone().json()) as { config: Record<string, unknown> };
  return { ...NO_ISSUES, credential_site: originOf(config.repo_url) };
}

/** The viewer's computer, which keeps the GitHub repository token for the host that one other source there uses. */
function keepsRepoToken() {
  return makeLocalSyncStatus([makeDevice({ site_tokens: [{ source_type: "github_repo", origin: REPO_HOST, sources: 1 }] })]);
}

/** A new GitHub repository source on My computer, on its connection step. */
async function startRepoSourceOnMyComputer(routes: Record<string, Route> = {}) {
  const rendered = renderSetup("/sources/new/github_repo", {
    routes: {
      "POST /api/v1/genes/github_repo/config-check": repoCheck,
      "GET /api/cloud/local-agent/status": () => keepsRepoToken(),
      ...routes,
    },
  });
  await chooseMyComputer();
  return rendered;
}

test("a new GitHub repository source's card says Use it for comes once the repository URL names the site", async () => {
  await startRepoSourceOnMyComputer();

  const card = await screen.findByRole("region", { name: "Your computer" });
  // No repository URL names the site yet, so the card asks nothing about it.
  expect(within(card).queryByRole("radiogroup", { name: "Use it for" })).not.toBeInTheDocument();
  expect(within(card).queryByText("Uses Alex's MacBook's token")).not.toBeInTheDocument();
  expect(within(card).getByLabelText("Personal Access Token")).toHaveAccessibleDescription(
    "Kept on Alex's MacBook. Once this source's settings name its site, you can choose which sources use it.",
  );
});

test("a second GitHub repository source at a host whose token the computer keeps uses it once its URL names the site", async () => {
  await startRepoSourceOnMyComputer();
  await userEvent.type(await screen.findByLabelText("Repository URL"), HANDBOOK_REPO);
  await userEvent.tab();

  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(await within(card).findByText("Uses Alex's MacBook's token")).toBeInTheDocument();
  expect(
    within(card).getByText(
      "Alex's MacBook keeps one GitHub Repository token for github.example.com, which 1 source uses. This source uses it too once saved, and Alex's MacBook checks it then.",
    ),
  ).toBeInTheDocument();
  expect(within(card).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
});

test("Create source with a token typed before the site was known opens the card to choose Use it for, then saves", async () => {
  let sources: Source[] = [];
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  // The server names the site only in the check before save, as for a site the form has no field for.
  let siteNamed = false;
  const { calls } = await startRepoSourceOnMyComputer({
    ...setupJobRoutes(tokenEntryJobs(), created),
    "POST /api/v1/genes/github_repo/config-check": (request: Request) =>
      siteNamed ? repoCheck(request) : { ...NO_ISSUES, credential_site: null },
    "GET /api/cloud/local-agent/status": () => keepsRepoToken(),
    "GET /api/v1/sources": () => ({ data: sources }),
    "POST /api/v1/sources": () => {
      sources = [
        deviceSource(
          "secret",
          { id: "src-new", type: "github_repo", name: "Handbook", config: { repo_url: HANDBOOK_REPO } },
          REPO_HOST,
        ),
      ];
      return { ...CREATED, type: "github_repo", name: "Handbook" };
    },
  });
  await userEvent.type(within(await screen.findByRole("region", { name: "Your computer" })).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.type(screen.getByLabelText("Repository URL"), HANDBOOK_REPO);
  await next();
  await screen.findByLabelText("Folders or Files");
  siteNamed = true;
  await createNamed("Handbook");

  // The check before save names the site, whose kept token the typed one would replace: the card shows it first.
  expect(await screen.findByText("Choose which sources use the token")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /^Repository access/ })).toHaveAttribute("aria-current", "step");
  const card = screen.getByRole("region", { name: "Your computer" });
  expect(within(card).getByLabelText("Personal Access Token")).toHaveValue("typed-token-123");
  expect(within(card).getByRole("radio", { name: "Every GitHub Repository source at github.example.com" })).toBeChecked();
  expect(within(card).getByRole("radiogroup", { name: "Use it for" })).toHaveAccessibleDescription(
    "Replaces the token Alex's MacBook keeps for github.example.com, which 1 other source uses. Alex's MacBook then checks it again with that source.",
  );
  expect(requestsTo(calls, "POST", "/api/v1/sources")).toHaveLength(0);

  // The warning belongs to the card, so the files step does not show it.
  await next();
  expect(await screen.findByLabelText("Folders or Files")).toBeInTheDocument();
  expect(screen.queryByText("Choose which sources use the token")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: /^Repository access/ }));

  // Kept for this source alone, the token leaves the site's kept token as it is; choosing answers the warning.
  await userEvent.click(within(await screen.findByRole("region", { name: "Your computer" })).getByRole("radio", { name: "This source only" }));
  expect(screen.queryByText("Choose which sources use the token")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: /^Details/ }));
  await userEvent.click(await screen.findByRole("button", { name: "Create source" }));
  await waitFor(() => expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_store"]));
  expect(created[1]).toMatchObject({ source_id: "src-new", device_id: "dev-1", payload: { scope: "source" } });
  expect(requestsTo(calls, "POST", "/api/v1/sources")).toHaveLength(1);
});

test("a chosen computer that is offline keeps its card and the typed token, and says why Save changes waits", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: { "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([makeDevice({ status: "offline" })]) },
  });

  await userEvent.type(await screen.findByLabelText("Personal Access Token"), "typed-token-123");
  await chooseMyComputer();
  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(within(card).getByText("Offline")).toBeInTheDocument();
  expect(within(card).getByRole("status")).toHaveTextContent("Save changes waits until Alex's MacBook is online.");
  expect(within(card).getByText("apive daemon start")).toBeInTheDocument();
  expect(within(card).getByLabelText("Personal Access Token")).toHaveValue("typed-token-123");
  expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
});

test("a chosen computer that needs an update keeps its card and the typed token, and says why Save changes waits", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: { "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([makeDevice({ acquisition_contracts: { confluence: 1 } })]) },
  });

  await userEvent.type(await screen.findByLabelText("Personal Access Token"), "typed-token-123");
  await chooseMyComputer();
  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(within(card).getByText("Needs an update")).toBeInTheDocument();
  expect(within(card).getByRole("status")).toHaveTextContent("Save changes waits until Alex's MacBook runs this server's Apive version.");
  expect(within(card).getByText("apive upgrade")).toBeInTheDocument();
  expect(within(card).getByLabelText("Personal Access Token")).toHaveValue("typed-token-123");
  expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
});

test("a token typed before the move is kept for this source alone when the server names no site for the saved source", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: moveToDeviceRoutes(created, { site: null }),
  });

  await chooseMyComputer();
  const card = await screen.findByRole("region", { name: "Your computer" });
  // The browser reads a site in the typed URL, so the card offers it; the server's reading of the saved Source decides.
  expect(within(card).getByRole("radio", { name: "Every Confluence source at wiki.example.com" })).toBeChecked();
  await userEvent.type(within(card).getByLabelText("Personal Access Token"), "typed-token");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await screen.findByText(/keeps it for this source only\.$/)).toBeInTheDocument();
  expect(created[1]).toMatchObject({ source_id: "src-wiki", device_id: "dev-1", payload: { scope: "source" } });
});

test("a move saved before the other settings were refused still enters the typed token on the computer", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const { calls } = renderSetup("/sources/src-wiki/settings", {
    sources: [makeSource({ config: CONFLUENCE_CONFIG })],
    routes: {
      ...moveToDeviceRoutes(created),
      "PUT /api/v1/sources/src-wiki": () => errorResponse(503, "The database is unavailable."),
    },
  });

  const name = await screen.findByLabelText("Source name");
  await userEvent.clear(name);
  await userEvent.type(name, "Payroll handbook");
  await chooseMyComputer();
  await userEvent.type(within(await screen.findByRole("region", { name: "Your computer" })).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await screen.findByText("Could not save the source")).toBeInTheDocument();
  const saved = await screen.findByText("Token saved");
  expect(screen.getByRole("region", { name: "Your computer" })).toContainElement(saved);
  expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_store"]);
  expect(requestsTo(calls, "PUT", "/api/v1/sources/src-wiki")).toHaveLength(1);
  // The refused settings stay unsaved on the page.
  expect(screen.getByRole("heading", { name: "Payroll wiki", level: 1 })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save changes" })).toBeEnabled();
});

test("a new source whose token the provider refuses opens its settings with the refusal at open fields", async () => {
  const refused: FakeSetupJob = {
    status: "failed",
    result: { operation: "credential_store", authenticated: false, error: "401 Unauthorized for token [redacted]", error_type: "HTTPError" },
  };
  let sources: Source[] = [];
  renderSetup("/sources/new/confluence", {
    routes: {
      ...setupJobRoutes(tokenEntryJobs(refused)),
      "GET /api/v1/sources": () => ({ data: sources }),
      "POST /api/v1/sources": () => {
        sources = [deviceSource("secret", { id: "src-new", name: "Team wiki", connection_status: null }, WIKI)];
        return { ...CREATED, name: "Team wiki" };
      },
    },
  });

  await chooseMyComputer();
  await userEvent.type(screen.getByLabelText("Wiki URL"), "https://wiki.example.com");
  await userEvent.type(within(await screen.findByRole("region", { name: "Your computer" })).getByLabelText("Personal Access Token"), "wrong-token");
  await next();
  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "PAY{Enter}");
  await createNamed("Team wiki");

  expect(await screen.findByRole("heading", { name: "Team wiki", level: 1 })).toBeInTheDocument();
  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(await within(step).findByRole("alert")).toHaveTextContent("401 Unauthorized for token [redacted]");
  expect(within(step).queryByText("Token saved")).not.toBeInTheDocument();
  expect(within(step).getByLabelText("Personal Access Token")).toHaveValue("");
  expect(within(step).getByRole("button", { name: "Save token" })).toBeInTheDocument();

  // Shown once: back from the server choice, the computer shows what it reports.
  await userEvent.click(screen.getByRole("radio", { name: /Apive server/ }));
  await chooseMyComputer();
  const again = await screen.findByRole("region", { name: "Your computer" });
  expect(within(again).getByText("Waiting for Alex's MacBook")).toBeInTheDocument();
  expect(within(again).queryByRole("alert")).not.toBeInTheDocument();
});

test("a new source created on My computer with a token opens its settings with the token's result", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  let sources: Source[] = [];
  const { calls } = renderSetup("/sources/new/confluence", {
    routes: {
      ...setupJobRoutes(tokenEntryJobs(), created),
      "GET /api/v1/sources": () => ({ data: sources }),
      "POST /api/v1/sources": () => {
        sources = [deviceSource("secret", { id: "src-new", name: "Team wiki" }, WIKI)];
        return { ...CREATED, name: "Team wiki" };
      },
    },
  });

  await chooseMyComputer();
  await userEvent.type(screen.getByLabelText("Wiki URL"), "https://wiki.example.com");
  await userEvent.type(within(await screen.findByRole("region", { name: "Your computer" })).getByLabelText("Personal Access Token"), "typed-token-123");
  await next();
  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "PAY{Enter}");
  await createNamed("Team wiki");

  expect(await screen.findByRole("heading", { name: "Team wiki", level: 1 })).toBeInTheDocument();
  expect(within(await screen.findByRole("region", { name: "Your computer" })).getByText("Token saved")).toBeInTheDocument();
  expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_store"]);
  expect(created[1]).toMatchObject({ source_id: "src-new", device_id: "dev-1", payload: { scope: "site" } });
  const body = (await bodyOf(calls, "POST", "/api/v1/sources")) as { config: Record<string, unknown> };
  expect(requestsTo(calls, "POST", "/api/v1/sources/src-new/sync")).toHaveLength(0);
  expect(body.config).not.toHaveProperty("pat");
});

test("a device source moves to the server with the secret the form requires", async () => {
  const source = deviceSource("secret");
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [source],
    routes: {
      "POST /api/v1/genes/confluence/config-check": deviceSourceConfigCheck,
      "PUT /api/v1/sources/src-wiki": () => ({ ok: true, id: "src-wiki" }),
      "PUT /api/v1/sources/src-wiki/executor": () => ({ executor: "server", cancelled_jobs: 0 }),
    },
  });

  await userEvent.click(await screen.findByRole("radio", { name: /Apive server/ }));
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
  expect(await screen.findByText("Personal Access Token is required.")).toBeInTheDocument();
  expect(requestsTo(calls, "PUT", "/api/v1/sources/src-wiki/executor")).toHaveLength(0);

  await userEvent.type(screen.getByLabelText("Personal Access Token"), "token-2");
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await bodyOf(calls, "POST", "/api/v1/genes/confluence/config-check")).toMatchObject({ source_id: "src-wiki", executor: "server" });
  expect(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki/executor")).toEqual({ executor: "server", secrets: { pat: "token-2" } });
});

test("a device source moving to the server checks its setup through the server with the typed token", async () => {
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [deviceSource("secret")],
    routes: {
      "POST /api/v1/genes/confluence/config-check": deviceSourceConfigCheck,
      "POST /api/v1/genes/confluence/preview-discovery": () => ({ source_type: "confluence", count: 0, items: [], truncated: false }),
    },
  });

  await userEvent.click(await screen.findByRole("radio", { name: /Apive server/ }));
  await userEvent.type(screen.getByLabelText("Personal Access Token"), "token-2");
  await userEvent.click(await screen.findByRole("button", { name: "Check setup" }));

  expect(await bodyOf(calls, "POST", "/api/v1/genes/confluence/preview-discovery")).toMatchObject({
    source_id: "src-wiki",
    executor: "server",
    config: { pat: "token-2" },
  });
});

test("a device source's token is entered here and reaches its computer sealed, never in plain form", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const source = deviceSource("secret", undefined, "https://wiki.example.com");
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [source],
    routes: setupJobRoutes(
      {
        credential_key: {
          status: "succeeded",
          result: {
            operation: "credential_key",
            source_id: "src-wiki",
            key_job_id: "laj-credential_key",
            workspace_id: "ws-1",
            public_key: DEVICE_PUBLIC_KEY,
          },
        },
        credential_store: { status: "succeeded", result: { operation: "credential_store", authenticated: true } },
      },
      created,
    ),
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText("Token required")).toBeInTheDocument();
  expect(within(step).getByText("Alex's MacBook holds no token for this source yet. Enter it below.")).toBeInTheDocument();
  expect(within(step).getByRole("radio", { name: "Every Confluence source at wiki.example.com" })).toBeChecked();
  expect(within(step).getByRole("radio", { name: "This source only" })).not.toBeChecked();
  expect(
    within(step).getByText("Kept on Alex's MacBook. Other Confluence sources at wiki.example.com on Alex's MacBook use it too."),
  ).toBeInTheDocument();
  const save = within(step).getByRole("button", { name: "Save token" });
  await userEvent.click(save);
  const field = within(step).getByLabelText("Personal Access Token");
  expect(field).toHaveAttribute("aria-invalid", "true");
  expect(field).toHaveAccessibleDescription(/^Personal Access Token is required\./);
  expect(created).toEqual([]);
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.click(save);

  // The saved token replaces Token required until the computer reports again, and the fields close.
  expect(await within(step).findByText("Token saved")).toBeInTheDocument();
  expect(
    within(step).getByText("wiki.example.com accepted it. Alex's MacBook keeps it for every Confluence source at wiki.example.com."),
  ).toBeInTheDocument();
  expect(within(step).queryByText("Token required")).not.toBeInTheDocument();
  expect(within(step).getAllByRole("status")).toHaveLength(1);
  // The fields it was typed in close, so focus moves to the status that says the token is saved.
  await waitFor(() => expect(within(step).getByText("Token saved").closest("[tabindex='-1']")).toHaveFocus());
  expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_store"]);
  expect(created[1]).toMatchObject({
    source_id: "src-wiki",
    device_id: "dev-1",
    payload: { key_job_id: "laj-credential_key", scope: "site" },
  });
  expect(Object.keys(created[1]!.payload.sealed as object).sort()).toEqual(["ciphertext", "iv", "public_key"]);
  expect(JSON.stringify(created)).not.toContain("typed-token-123");
  expect(within(step).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
});

test("a device source's computer and token follow the connection fields, where a server source's token is", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", { sources: [deviceSource("secret", undefined, "https://wiki.example.com")] });

  const step = await screen.findByRole("region", { name: "Your computer" });
  const url = screen.getByLabelText("Wiki URL");
  expect(url.compareDocumentPosition(step) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  // One status at a time, and Save token asks for the token at its field instead of waiting disabled.
  expect(within(step).getAllByRole("status")).toHaveLength(1);
  expect(within(step).getByRole("button", { name: "Save token" })).toBeEnabled();
});

test("the device's next report replaces the saved token with what it reports", async () => {
  const source = deviceSource("secret", undefined, WIKI);
  const routes = setupJobRoutes(tokenEntryJobs());
  const queue = routes["POST /api/v1/local-agent/jobs"]!;
  routes["POST /api/v1/local-agent/jobs"] = async (request) => {
    const { operation } = (await request.clone().json()) as { operation: string };
    if (operation === "credential_store") {
      // The computer reports the site's token, accepted, by the time the page reads the source again.
      source.execution!.device!.token = { scope: "site", check: "accepted", shared_with: [], other_sources: 0 };
      source.connection_status = { state: "ready", reason: null };
    }
    return queue(request);
  };
  renderSetup("/sources/src-wiki/settings?step=connection", { sources: [source], routes });

  const step = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.click(within(step).getByRole("button", { name: "Save token" }));

  expect(await within(step).findByText("Token accepted by wiki.example.com")).toBeInTheDocument();
  expect(within(step).getByText("Alex's MacBook keeps one Confluence token for wiki.example.com. No other source uses it.")).toBeInTheDocument();
  expect(within(step).queryByText("Token saved")).not.toBeInTheDocument();
  expect(within(step).getAllByRole("status")).toHaveLength(1);
  expect(within(step).getByRole("button", { name: "Replace token" })).toBeInTheDocument();
});

test("another member sees a token source's missing token in the token's words", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [
      deviceSource("secret", {
        connection_status: { state: "action_required", reason: "authentication" },
        ownership: { ...makeSource().ownership, execution_owner_user_id: "alex", viewer_is_execution_owner: false },
      }),
    ],
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText("Token required")).toBeInTheDocument();
  expect(within(step).queryByText(/Alex's MacBook/)).not.toBeInTheDocument();
  expect(within(step).getByText(/Only the person whose computer runs this source can store its token/)).toBeVisible();
  expect(within(step).queryByText("Sign-in required")).not.toBeInTheDocument();
  expect(within(step).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
});

/** The jobs of a token entry: the device's key, then a sealed token it stores, or `store` instead. */
function tokenEntryJobs(store: FakeSetupJob = { status: "succeeded", result: { operation: "credential_store", authenticated: true } }) {
  return {
    credential_key: {
      status: "succeeded",
      result: {
        operation: "credential_key",
        source_id: "src-wiki",
        key_job_id: "laj-credential_key",
        workspace_id: "ws-1",
        public_key: DEVICE_PUBLIC_KEY,
      },
    },
    credential_store: store,
  } satisfies Parameters<typeof setupJobRoutes>[0];
}

type DeviceToken = NonNullable<SourceExecutionDevice["token"]>;
const READY = { connection_status: { state: "ready", reason: null } } as const;
const WIKI = "https://wiki.example.com";

test("a site's token shows the sources that share it, and its replacement starts with the site's scope", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const shared: DeviceToken = { scope: "site", check: "accepted", shared_with: [{ id: "src-release", name: "Release notes" }], other_sources: 1 };
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [deviceSource("secret", READY, WIKI, shared)],
    routes: setupJobRoutes(tokenEntryJobs(), created),
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(
    within(step).getByText(
      "Alex's MacBook keeps one Confluence token for wiki.example.com. Release notes and 1 other source use it too.",
    ),
  ).toBeInTheDocument();
  expect(within(step).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
  expect(within(step).queryByRole("radio")).not.toBeInTheDocument();

  await userEvent.click(within(step).getByRole("button", { name: "Replace token" }));
  expect(within(step).getByRole("radio", { name: "Every Confluence source at wiki.example.com" })).toBeChecked();
  expect(
    within(step).getByText(
      "Replaces the token Alex's MacBook keeps for wiki.example.com, which 2 other sources use. Alex's MacBook then checks it again with those sources.",
    ),
  ).toBeInTheDocument();
  await userEvent.click(within(step).getByRole("button", { name: "Cancel" }));
  expect(within(step).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();

  await userEvent.click(within(step).getByRole("button", { name: "Replace token" }));
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "rotated-token");
  await userEvent.click(within(step).getByRole("button", { name: "Save token" }));

  // Once the computer stores it, the fields close and the step says so.
  expect(await within(step).findByText("Token saved")).toBeInTheDocument();
  expect(within(step).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
  expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_store"]);
  expect(created[1]).toMatchObject({ payload: { scope: "site" } });
});

test("a shared site's token is replaced for this source alone through the scope choice", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const shared: DeviceToken = { scope: "site", check: "accepted", shared_with: [{ id: "src-release", name: "Release notes" }], other_sources: 0 };
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [deviceSource("secret", READY, WIKI, shared)],
    routes: setupJobRoutes(tokenEntryJobs(), created),
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.click(within(step).getByRole("button", { name: "Replace token" }));
  await userEvent.click(within(step).getByRole("radio", { name: "This source only" }));
  expect(within(step).getByText("Kept on Alex's MacBook for this source only.")).toBeInTheDocument();
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "own-token");
  await userEvent.click(within(step).getByRole("button", { name: "Save token" }));

  expect(await within(step).findByText("Token saved")).toBeInTheDocument();
  expect(within(step).getByText("wiki.example.com accepted it. Alex's MacBook keeps it for this source only.")).toBeInTheDocument();
  expect(created[1]).toMatchObject({ payload: { scope: "source" } });
});

test("a source's own token is replaced starting with the source's scope", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const own: DeviceToken = { scope: "source", check: null, shared_with: [], other_sources: 0 };
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [deviceSource("secret", READY, WIKI, own)],
    routes: setupJobRoutes(tokenEntryJobs(), created),
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText("Token accepted by wiki.example.com")).toBeInTheDocument();
  expect(within(step).getByText("Alex's MacBook keeps it for this source only.")).toBeInTheDocument();
  await userEvent.click(within(step).getByRole("button", { name: "Replace token" }));
  expect(within(step).getByRole("radio", { name: "This source only" })).toBeChecked();
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "rotated-token");
  await userEvent.click(within(step).getByRole("button", { name: "Save token" }));

  expect(await within(step).findByText("Token saved")).toBeInTheDocument();
  expect(created[1]).toMatchObject({ payload: { scope: "source" } });
});

test("a site's token refused for this source opens the fields for a token of its own", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const refused: DeviceToken = { scope: "site", check: "refused", shared_with: [], other_sources: 0 };
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [deviceSource("secret", undefined, WIKI, refused)],
    routes: setupJobRoutes(tokenEntryJobs(), created),
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText("Token not accepted")).toBeInTheDocument();
  expect(
    within(step).getByText("wiki.example.com did not accept Alex's MacBook's Confluence token for this source."),
  ).toBeInTheDocument();
  expect(within(step).getByRole("radio", { name: "This source only" })).toBeChecked();
  expect(
    within(step).getByText(
      "Kept on Alex's MacBook for this source only. Alex's MacBook then deletes its token for wiki.example.com, which no other source uses.",
    ),
  ).toBeInTheDocument();
  // The site's scope keeps what was typed, and says what storing it there changes.
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "site-token");
  await userEvent.click(within(step).getByRole("radio", { name: "Every Confluence source at wiki.example.com" }));
  expect(within(step).getByText("Replaces the token Alex's MacBook keeps for wiki.example.com, which no other source uses.")).toBeInTheDocument();
  expect(within(step).getByLabelText("Personal Access Token")).toHaveValue("site-token");
  await userEvent.click(within(step).getByRole("button", { name: "Save token" }));

  expect(await within(step).findByText("Token saved")).toBeInTheDocument();
  expect(created[1]).toMatchObject({ payload: { scope: "site" } });
});

test("a site's token the computer is still checking with this source can be replaced meanwhile", async () => {
  const pending: DeviceToken = { scope: "site", check: "pending", shared_with: [{ id: "src-release", name: "Release notes" }], other_sources: 0 };
  renderSetup("/sources/src-wiki/settings?step=connection", { sources: [deviceSource("secret", undefined, WIKI, pending)] });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText("Checking the token")).toBeInTheDocument();
  expect(within(step).getByText("Alex's MacBook is checking its Confluence token for wiki.example.com with this source.")).toBeInTheDocument();
  expect(within(step).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
  await userEvent.click(within(step).getByRole("button", { name: "Replace token" }));
  expect(within(step).getByRole("radio", { name: "This source only" })).toBeChecked();
});

test("a ready source that reads without a token offers to enter one", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", { sources: [deviceSource("secret", READY, WIKI)] });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText("Alex's MacBook reads this source without a token.")).toBeInTheDocument();
  await userEvent.click(within(step).getByRole("button", { name: "Enter a token" }));
  expect(within(step).getByRole("radio", { name: "Every Confluence source at wiki.example.com" })).toBeChecked();
});

test("Enter in the token field saves the token and never submits the source's form around it", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [deviceSource("secret")],
    routes: setupJobRoutes(tokenEntryJobs(), created),
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "typed-token-123{Enter}");

  expect(await within(step).findByText("Token saved")).toBeInTheDocument();
  expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_store"]);
  expect(calls.filter((request) => request.method !== "GET" && new URL(request.url).pathname.startsWith("/api/v1/sources"))).toEqual([]);
});

test("another member sees no token step on a source that runs on the owner's computer", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [
      deviceSource("secret", {
        connection_status: { state: "ready", reason: null },
        ownership: { ...makeSource().ownership, execution_owner_user_id: "alex", viewer_is_execution_owner: false },
      }),
    ],
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).queryByRole("button", { name: "Replace token" })).not.toBeInTheDocument();
});

test("a key that expired before the token reached the computer is made again once", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const routes = setupJobRoutes(tokenEntryJobs(), created);
  const queue = routes["POST /api/v1/local-agent/jobs"]!;
  let stores = 0;
  routes["POST /api/v1/local-agent/jobs"] = async (request) => {
    const { operation } = (await request.clone().json()) as { operation: string };
    if (operation === "credential_store" && ++stores === 1) {
      return errorResponse(409, { code: "credential_key_expired", message: "The computer's one-time key for this token expired." });
    }
    return queue(request);
  };
  renderSetup("/sources/src-wiki/settings?step=connection", { sources: [deviceSource("secret")], routes });

  const step = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.click(within(step).getByRole("button", { name: "Save token" }));

  expect(await within(step).findByText("Token saved")).toBeInTheDocument();
  expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_key", "credential_store"]);
});

const DEVICE_KEY_EXPIRED: FakeSetupJob = {
  status: "failed",
  result: {
    operation: "credential_store",
    authenticated: null,
    error: "This computer no longer holds the one-time key for this token entry.",
    error_type: "credential_key_expired",
  },
};

test("a key the computer no longer holds is made again once", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const routes = setupJobRoutes(tokenEntryJobs(), created);
  const queue = routes["POST /api/v1/local-agent/jobs"]!;
  const accepted = routes["GET /api/cloud/local-agent/jobs/laj-credential_store"]!;
  let stores = 0;
  routes["POST /api/v1/local-agent/jobs"] = async (request) => {
    const { operation } = (await request.clone().json()) as { operation: string };
    if (operation === "credential_store") stores += 1;
    return queue(request);
  };
  routes["GET /api/cloud/local-agent/jobs/laj-credential_store"] = (request) =>
    stores === 1 ? { job_id: "laj-credential_store", last_error: null, ...DEVICE_KEY_EXPIRED } : accepted(request);
  renderSetup("/sources/src-wiki/settings?step=connection", { sources: [deviceSource("secret")], routes });

  const step = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.click(within(step).getByRole("button", { name: "Save token" }));

  expect(await within(step).findByText("Token saved")).toBeInTheDocument();
  expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_store", "credential_key", "credential_store"]);
});

test("a key lost twice is shown, and the token is entered again", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [deviceSource("secret")],
    routes: setupJobRoutes(tokenEntryJobs(DEVICE_KEY_EXPIRED), created),
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "typed-token-123");
  await userEvent.click(within(step).getByRole("button", { name: "Save token" }));

  expect(await within(step).findByRole("alert")).toHaveTextContent("no longer holds the one-time key");
  expect(created.map((job) => job.operation)).toEqual(["credential_key", "credential_store", "credential_key", "credential_store"]);
});

test("a token the provider refuses says why, and nothing is saved", async () => {
  const refused: FakeSetupJob = {
    status: "failed",
    result: { operation: "credential_store", authenticated: false, error: "401 Unauthorized for token [redacted]", error_type: "HTTPError" },
  };
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [deviceSource("secret")],
    routes: setupJobRoutes(tokenEntryJobs(refused)),
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "wrong-token");
  await userEvent.click(within(step).getByRole("button", { name: "Save token" }));

  expect(await within(step).findByRole("alert")).toHaveTextContent("401 Unauthorized for token [redacted]");
  expect(within(step).queryByText("Token saved")).not.toBeInTheDocument();
});

test("a token is saved only to an online computer", async () => {
  const source = deviceSource("secret");
  source.execution!.device!.state = "offline";
  renderSetup("/sources/src-wiki/settings?step=connection", { sources: [source] });

  const step = await screen.findByRole("region", { name: "Your computer" });
  await userEvent.type(within(step).getByLabelText("Personal Access Token"), "typed-token-123");
  expect(within(step).getByRole("button", { name: "Save token" })).toBeDisabled();
  expect(within(step).getByText("Alex's MacBook must be online and up to date.")).toBeInTheDocument();
});

test("a page that is not secure cannot seal a token and says how to open one that is", async () => {
  vi.stubGlobal("isSecureContext", false);
  renderSetup("/sources/src-wiki/settings?step=connection", { sources: [deviceSource("secret")] });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText(/^Entering a token needs HTTPS\./)).toBeInTheDocument();
  expect(within(step).getByText("Personal Access Token")).toBeInTheDocument();
  expect(within(step).getAllByRole("status")).toHaveLength(1);
  expect(within(step).queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
});

test("a page that is not secure keeps an accepted token's status and offers no replacement", async () => {
  vi.stubGlobal("isSecureContext", false);
  const shared: DeviceToken = { scope: "site", check: "accepted", shared_with: [], other_sources: 0 };
  renderSetup("/sources/src-wiki/settings?step=connection", { sources: [deviceSource("secret", READY, WIKI, shared)] });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText("Token accepted by wiki.example.com")).toBeInTheDocument();
  expect(within(step).getByText(/^Entering a token needs HTTPS\./)).toBeInTheDocument();
  expect(within(step).queryByRole("button", { name: "Replace token" })).not.toBeInTheDocument();
});

test("a type that keeps each token per source offers no site token", async () => {
  renderSetup("/sources/src-wiki/settings?step=connection", { sources: [deviceSource("secret")] });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByLabelText("Personal Access Token")).toBeInTheDocument();
  expect(within(step).getByText("Kept on Alex's MacBook for this source only.")).toBeInTheDocument();
  expect(within(step).queryByRole("radiogroup")).not.toBeInTheDocument();
});

test("a device source with a browser session signs in through a credential check on its computer", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const source = deviceSource("browser_session", {
    type: "jira",
    config: { base_url: "https://jira.example.com", sync_mode: "cloud", auth_mode: "browser_cookie", projects: ["ACME"] },
  });
  renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [source],
    routes: setupJobRoutes({ credential_check: { status: "succeeded", result: { ok: true } } }, created),
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(screen.queryByRole("region", { name: "Jira browser session" })).not.toBeInTheDocument();
  await userEvent.click(within(step).getByRole("button", { name: "Sign in" }));
  await waitFor(() => expect(created).toHaveLength(1));
  expect(created[0]).toMatchObject({ operation: "credential_check", source_id: "src-wiki", device_id: "dev-1" });
});

test("a choice of two computers waits for the person to choose one", async () => {
  renderSetup("/sources/new/confluence?step=connection", {
    routes: {
      "GET /api/cloud/local-agent/status": () =>
        makeLocalSyncStatus([makeDevice(), makeDevice({ device_id: "dev-desktop", name: "Alex's desktop" })]),
    },
  });

  await chooseMyComputer();
  expect(await screen.findByText("Choose the computer that runs this source")).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Wiki URL"), "https://wiki.example.com");
  await next();
  await userEvent.type(await screen.findByLabelText("Spaces to Sync"), "PAY{Enter}");
  await next();
  expect(await screen.findByRole("button", { name: "Create source" })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: /^Confluence site/ }));
  await userEvent.click(await screen.findByRole("radio", { name: /Alex's desktop/ }));
  expect(screen.queryByText("Choose the computer that runs this source")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: /^Details/ }));
  expect(await screen.findByRole("button", { name: "Create source" })).toBeEnabled();
});

test("a device source whose computer is offline moves to another of the person's computers", async () => {
  const source = deviceSource("secret", {
    connection_status: { state: "action_required", reason: "authentication" },
  });
  source.execution!.device!.state = "offline";
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [source],
    routes: {
      "POST /api/v1/genes/confluence/config-check": deviceSourceConfigCheck,
      "GET /api/cloud/local-agent/status": () =>
        makeLocalSyncStatus([makeDevice({ status: "offline" }), makeDevice({ device_id: "dev-desktop", name: "Alex's desktop" })]),
      "PUT /api/v1/sources/src-wiki/executor": () => ({ executor: "device", cancelled_jobs: 0 }),
    },
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText("Offline")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  await userEvent.click(within(step).getByRole("button", { name: "Change computer" }));
  // The current computer is chosen, and offline: save waits until another is chosen.
  expect(await screen.findByRole("radio", { name: /Alex's MacBook/ })).toBeChecked();
  expect(screen.getByText("Start Apive on that computer")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("radio", { name: /Alex's desktop/ }));
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki/executor")).toEqual({
    executor: "device",
    execution_device_id: "dev-desktop",
  });
});

test("a device source whose computer is online changes to another of the person's computers", async () => {
  const source = deviceSource("secret", { connection_status: { state: "ready", reason: null } });
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [source],
    routes: {
      "POST /api/v1/genes/confluence/config-check": deviceSourceConfigCheck,
      "GET /api/cloud/local-agent/status": () =>
        makeLocalSyncStatus([makeDevice(), makeDevice({ device_id: "dev-desktop", name: "Alex's desktop" })]),
      "PUT /api/v1/sources/src-wiki/executor": () => ({ executor: "device", cancelled_jobs: 0 }),
    },
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText("Online")).toBeInTheDocument();
  await userEvent.click(within(step).getByRole("button", { name: "Change computer" }));
  const current = await screen.findByRole("radio", { name: /Alex's MacBook/ });
  expect(current).toBeChecked();
  // The choice opens where the computer was, after the connection fields.
  expect(screen.getByLabelText("Wiki URL").compareDocumentPosition(current) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  await userEvent.click(screen.getByRole("radio", { name: /Alex's desktop/ }));
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki/executor")).toEqual({
    executor: "device",
    execution_device_id: "dev-desktop",
  });
});

test("another member takes over a device source by choosing their own computer", async () => {
  const source = deviceSource("secret", {
    connection_status: { state: "ready", reason: null },
    ownership: { ...makeSource().ownership, execution_owner_user_id: "alex", viewer_is_execution_owner: false },
  });
  source.execution!.device!.name = null;
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [source],
    routes: {
      "POST /api/v1/genes/confluence/config-check": deviceSourceConfigCheck,
      "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([makeDevice({ device_id: "dev-sam", name: "Sam's laptop" })]),
      "PUT /api/v1/sources/src-wiki/executor": () => ({ executor: "device", cancelled_jobs: 0 }),
    },
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText("its owner's computer")).toBeInTheDocument();
  await userEvent.click(within(step).getByRole("button", { name: "Change computer" }));
  // Their single computer is chosen already.
  expect(await screen.findByRole("radio", { name: /Sam's laptop/ })).toBeChecked();
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki/executor")).toEqual({ executor: "device", execution_device_id: "dev-sam" });
});

test("a device source without a computer shows Finish setup by choosing one", async () => {
  const source = deviceSource("secret", { connection_status: { state: "action_required", reason: "configuration" } });
  source.execution!.device = null;
  const { calls } = renderSetup("/sources/src-wiki/settings?step=connection", {
    sources: [source],
    routes: {
      "POST /api/v1/genes/confluence/config-check": deviceSourceConfigCheck,
      "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus(),
      "PUT /api/v1/sources/src-wiki/executor": () => ({ executor: "device", cancelled_jobs: 0 }),
    },
  });

  expect(await screen.findByRole("radio", { name: /Local sync/ })).toBeChecked();
  expect(await screen.findByRole("radio", { name: /Alex's MacBook/ })).toBeChecked();
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await bodyOf(calls, "PUT", "/api/v1/sources/src-wiki/executor")).toEqual({ executor: "device", execution_device_id: "dev-1" });
});

test("cancelling a computer change restores the folder on the original device", async () => {
  const source = deviceSource("secret", { type: "local_markdown", config: { root: "/Users/alex/notes" } });
  const { calls } = renderSetup("/sources/src-wiki/settings", {
    sources: [source],
    routes: {
      "POST /api/v1/genes/local_markdown/config-check": () => NO_ISSUES,
      "GET /api/cloud/local-agent/status": () =>
        makeLocalSyncStatus([makeDevice(), makeDevice({ device_id: "dev-2", name: "Desktop" })]),
    },
  });
  await userEvent.click(await screen.findByRole("button", { name: "Change computer" }));
  await userEvent.click(await screen.findByRole("radio", { name: /Desktop/ }));
  expect(screen.getByText(/Files missing from the new folder/)).toBeInTheDocument();
  expect(await screen.findByLabelText("Folder Path")).toHaveValue("");
  fireEvent.change(screen.getByLabelText("Folder Path"), { target: { value: "/home/alex/new" } });
  await userEvent.click(within(screen.getByRole("region", { name: "Your computers" })).getByRole("button", { name: "Cancel" }));
  expect(await screen.findByLabelText("Folder Path")).toHaveValue("/Users/alex/notes");
  expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  expect(calls.some((call) => call.method === "PUT")).toBe(false);
});

test("a device source whose folder is missing shows Finish setup with the folder and the computer", async () => {
  const source = makeSource({
    id: "src-notes",
    type: "local_markdown",
    config: { root: "/Users/alex/notes" },
    connection_status: { state: "action_required", reason: "configuration" },
    ownership: { ...makeSource().ownership, execution_owner_user_id: "local", viewer_is_execution_owner: true },
    execution: {
      kind: "local_agent",
      operation: "document_acquisition",
      credential_site: null,
      device: {
        id: "dev-1",
        name: "Alex's MacBook",
        state: "online",
        not_ready: [{ kind: "location", field: "root", path: "/Users/alex/notes" }],
        installed_version: "0.2.0b7",
        required_version: "0.2.0b7",
        credential: "secret",
        token: null,
      },
    },
  });
  renderSetup("/sources/src-notes/settings?step=connection", {
    sources: [source],
    routes: { "POST /api/v1/genes/local_markdown/config-check": () => NO_ISSUES },
  });

  const step = await screen.findByRole("region", { name: "Your computer" });
  expect(within(step).getByText("Finish setup")).toBeInTheDocument();
  expect(within(step).getByText("Folder")).toBeInTheDocument();
  expect(within(step).queryByText("Token")).not.toBeInTheDocument();
  expect(step).toHaveTextContent("The folder /Users/alex/notes is missing on Alex's MacBook.");
});

test("an offline computer the person no longer uses is removed after they confirm", async () => {
  const { calls } = renderSetup("/sources/new/confluence?step=connection", {
    routes: {
      "GET /api/cloud/local-agent/status": () =>
        makeLocalSyncStatus([makeDevice(), makeDevice({ device_id: "dev-old", name: "Old laptop", status: "offline" })]),
      "DELETE /api/cloud/local-agent/devices/dev-old": () => ({ device_id: "dev-old", source_ids: ["src-wiki"] }),
    },
  });

  await chooseMyComputer();
  await userEvent.click(await screen.findByRole("button", { name: "Remove Old laptop" }));
  expect(screen.getByText(/Sources it runs show Finish setup/)).toBeInTheDocument();
  expect(requestsTo(calls, "DELETE", "/api/cloud/local-agent/devices/dev-old")).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Remove" }));

  await waitFor(() => expect(requestsTo(calls, "DELETE", "/api/cloud/local-agent/devices/dev-old")).toHaveLength(1));
});

const DOCS_ROOT = "https://docs.example.com/handbook/";
const DOCS_PAGE = "https://docs.example.com/handbook/guides/deploy/";
const PAGES_PAGE = "https://pages.github.example.com/acme/handbook/latest/guides/deploy/";
const SITE_OPENS = { outcome: "opens", site_url: DOCS_ROOT, sitemap_url: `${DOCS_ROOT}sitemap.xml`, repo_url: null, status: 200 };
const GITHUB_SIGN_IN = {
  outcome: "github_sign_in",
  site_url: null,
  sitemap_url: null,
  repo_url: "https://github.example.com/acme/handbook",
  status: null,
};

/** The routes of a new documentation website whose site check answers `answer`, from the server. */
function documentationSiteRoutes(answer: Record<string, unknown>): Record<string, Route> {
  return {
    "POST /api/v1/genes/documentation_website/config-check": () => NO_ISSUES,
    "POST /api/v1/genes/documentation_website/site-check": () => answer,
  };
}

async function pasteSiteUrl(url: string) {
  await userEvent.type(await screen.findByLabelText("Site URL"), url);
  await userEvent.tab();
}

test("a pasted page is checked as Site URL is left: the site's root replaces it, and the page becomes the scope", async () => {
  const { calls } = renderSetup("/sources/new/documentation_website", {
    routes: { ...documentationSiteRoutes(SITE_OPENS), "POST /api/v1/sources": () => ({ ...CREATED, type: "documentation_website" }) },
  });

  await pasteSiteUrl(DOCS_PAGE);

  expect(await screen.findByText("The site opens without a sign-in.")).toBeInTheDocument();
  expect(screen.getByLabelText("Site URL")).toHaveValue(DOCS_ROOT);
  // The form says what it filled in for the person.
  expect(screen.getByLabelText("Site URL")).toHaveAccessibleDescription(
    expect.stringContaining("Set to the site's root. The page you pasted is in Pages to sync."),
  );
  expect(await bodyOf(calls, "POST", "/api/v1/genes/documentation_website/site-check")).toEqual({ url: DOCS_PAGE });
  await next();
  expect(await screen.findByRole("heading", { name: "Pages to sync" })).toBeInTheDocument();
  // Site URL's own check answered already, so Next asked nothing more.
  expect(requestsTo(calls, "POST", "/api/v1/genes/documentation_website/site-check")).toHaveLength(1);
  expect(screen.getByLabelText("Page URLs")).toBeInTheDocument();
  expect(screen.getByText(DOCS_PAGE)).toBeInTheDocument();
  await createNamed("Handbook");

  expect(await bodyOf(calls, "POST", "/api/v1/sources")).toMatchObject({
    type: "documentation_website",
    executor: "server",
    config: { base_url: DOCS_ROOT, page_scope: "selected_pages", page_urls: [DOCS_PAGE], sitemap_authoritative: true },
  });
});

test("Site URL edited after the check fills it keeps the edit and the scope, and the check only says it opens", async () => {
  const { calls } = renderSetup("/sources/new/documentation_website", { routes: documentationSiteRoutes(SITE_OPENS) });
  await pasteSiteUrl(DOCS_PAGE);
  await waitFor(() => expect(screen.getByLabelText("Site URL")).toHaveValue(DOCS_ROOT));

  await userEvent.clear(screen.getByLabelText("Site URL"));
  await pasteSiteUrl("https://docs.example.com/");

  await waitFor(() => expect(requestsTo(calls, "POST", "/api/v1/genes/documentation_website/site-check")).toHaveLength(2));
  expect(screen.getByLabelText("Site URL")).toHaveValue("https://docs.example.com/");
  await next();
  expect(await screen.findByText(DOCS_PAGE)).toBeInTheDocument();
});

test("a site that needs a GitHub sign-in stops step 1, and Use the repository opens a GitHub repository for it", async () => {
  const { calls } = renderSetup("/sources/new/documentation_website", {
    routes: {
      ...documentationSiteRoutes(GITHUB_SIGN_IN),
      "POST /api/v1/genes/github_repo/config-check": () => NO_ISSUES,
    },
  });
  await pasteSiteUrl(PAGES_PAGE);

  expect(await screen.findByText("This site needs a GitHub sign-in")).toBeInTheDocument();
  expect(screen.getByText("Apive reads it from its repository.")).toBeInTheDocument();
  await next();
  expect(screen.getByRole("heading", { name: "Documentation site" })).toBeInTheDocument();
  const siteUrl = screen.getByLabelText("Site URL");
  await waitFor(() => expect(siteUrl).toHaveFocus());
  // Focus lands on a field that says why the step stopped, and the step counts it as the step's issue.
  expect(siteUrl).toHaveAttribute("aria-invalid", "true");
  expect(siteUrl).toHaveAccessibleDescription(expect.stringContaining("This site needs a GitHub sign-in"));
  expect(screen.getByRole("button", { name: "Documentation site, 1 issue" })).toHaveAttribute("aria-current", "step");

  await userEvent.click(screen.getByRole("button", { name: "Use the repository" }));

  expect(await screen.findByRole("heading", { name: "Add GitHub Repository" })).toBeInTheDocument();
  expect(await screen.findByLabelText("Repository URL")).toHaveValue("https://github.example.com/acme/handbook");
  expect(screen.getByRole("radio", { name: /Apive server/ })).toBeChecked();
  expect(screen.queryByRole("dialog", { name: "Leave without saving?" })).not.toBeInTheDocument();
  expect(requestsTo(calls, "POST", "/api/v1/sources")).toHaveLength(0);
});

test.each([
  [
    "a sign-in Apive cannot use",
    { outcome: "sign_in", site_url: null, sitemap_url: null, repo_url: null, status: 401 },
    "This site needs a sign-in",
    "Apive cannot use a sign-in for a website. Enter the URL of a site that opens without one.",
  ],
  [
    "no answer",
    { outcome: "unreachable", site_url: null, sitemap_url: null, repo_url: null, status: 404 },
    "The site answered HTTP 404",
    "Check the URL, or run this source on a computer that can reach the site.",
  ],
])("a site with %s shows why, with no action, and Next waits", async (_, answer, title, message) => {
  renderSetup("/sources/new/documentation_website", { routes: documentationSiteRoutes(answer) });
  await pasteSiteUrl(DOCS_PAGE);

  expect(await screen.findByText(title)).toBeInTheDocument();
  expect(screen.getByText(message)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Use the repository" })).not.toBeInTheDocument();
  await next();
  expect(screen.getByRole("heading", { name: "Documentation site" })).toBeInTheDocument();
});

test("Next checks a site nobody left Site URL for before step 2 opens", async () => {
  const { calls } = renderSetup("/sources/new/documentation_website", { routes: documentationSiteRoutes(SITE_OPENS) });
  await userEvent.type(await screen.findByLabelText("Site URL"), DOCS_ROOT);

  await next();

  expect(await screen.findByRole("heading", { name: "Pages to sync" })).toBeInTheDocument();
  expect(await bodyOf(calls, "POST", "/api/v1/genes/documentation_website/site-check")).toEqual({ url: DOCS_ROOT });
});

test("pressing Next keeps focus in Site URL, so the check's status cannot move Next before the press ends", async () => {
  renderSetup("/sources/new/documentation_website", { routes: documentationSiteRoutes(SITE_OPENS) });
  await userEvent.type(await screen.findByLabelText("Site URL"), DOCS_ROOT);

  // A press whose default is prevented moves no focus, so Site URL is not left and its status does not appear yet.
  expect(fireEvent.mouseDown(screen.getByRole("button", { name: "Next" }))).toBe(false);
  await next();

  expect(await screen.findByRole("heading", { name: "Pages to sync" })).toBeInTheDocument();
});

const SITE_SIGN_IN = { outcome: "sign_in", site_url: null, sitemap_url: null, repo_url: null, status: 401 };

test("Create returns to step 1 when Site URL was changed since to a site that does not open", async () => {
  let answer: Record<string, unknown> = SITE_OPENS;
  const { calls } = renderSetup("/sources/new/documentation_website", {
    routes: { ...documentationSiteRoutes(SITE_OPENS), "POST /api/v1/genes/documentation_website/site-check": () => answer },
  });
  await pasteSiteUrl(DOCS_PAGE);
  await waitFor(() => expect(screen.getByLabelText("Site URL")).toHaveValue(DOCS_ROOT));
  await next();
  await screen.findByRole("heading", { name: "Pages to sync" });
  await next();
  expect(await screen.findByLabelText("Source name")).toBeInTheDocument();

  answer = SITE_SIGN_IN;
  const rail = within(screen.getByRole("navigation", { name: "Setup steps" }));
  await userEvent.click(rail.getByRole("button", { name: /Documentation site/ }));
  await userEvent.clear(await screen.findByLabelText("Site URL"));
  await pasteSiteUrl("https://docs.example.com/private/");
  expect(await screen.findByText("This site needs a sign-in")).toBeInTheDocument();
  await userEvent.click(rail.getByRole("button", { name: /Details/ }));
  await userEvent.type(await screen.findByLabelText("Source name"), "Handbook");
  await userEvent.click(screen.getByRole("button", { name: "Create source" }));

  expect(await screen.findByRole("heading", { name: "Documentation site" })).toBeInTheDocument();
  await waitFor(() => expect(screen.getByLabelText("Site URL")).toHaveFocus());
  expect(requestsTo(calls, "POST", "/api/v1/sources")).toHaveLength(0);
});

test("a create the server refuses because the site no longer opens shows the site check's answer once, at Site URL", async () => {
  let answer: Record<string, unknown> = SITE_OPENS;
  const refusal = "This site needs a sign-in, which Apive cannot use for a website.";
  const { calls } = renderSetup("/sources/new/documentation_website", {
    routes: {
      ...documentationSiteRoutes(SITE_OPENS),
      "POST /api/v1/genes/documentation_website/site-check": () => answer,
      "POST /api/v1/sources": () => {
        answer = SITE_SIGN_IN;
        return errorResponse(400, { code: "config_invalid", message: refusal, fields: [{ key: "base_url", message: refusal }] });
      },
    },
  });
  await pasteSiteUrl(DOCS_PAGE);
  await waitFor(() => expect(screen.getByLabelText("Site URL")).toHaveValue(DOCS_ROOT));
  await next();
  await screen.findByRole("heading", { name: "Pages to sync" });
  await createNamed("Handbook");

  expect(await screen.findByText("This site needs a sign-in")).toBeInTheDocument();
  const siteUrl = screen.getByLabelText("Site URL");
  await waitFor(() => expect(siteUrl).toHaveFocus());
  expect(siteUrl).toHaveAttribute("aria-invalid", "true");
  // The site was asked again, and its status is the one message at Site URL.
  expect(requestsTo(calls, "POST", "/api/v1/genes/documentation_website/site-check")).toHaveLength(2);
  expect(screen.queryByText(refusal)).not.toBeInTheDocument();
});

test("on My computer the site is checked by the chosen computer, and a GitHub sign-in opens the repository there", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  const { calls } = renderSetup("/sources/new/documentation_website", {
    routes: {
      ...documentationSiteRoutes(SITE_OPENS),
      "POST /api/v1/genes/github_repo/config-check": () => NO_ISSUES,
      ...setupJobRoutes(
        { documentation_site_check: { status: "succeeded", result: { operation: "documentation_site_check", ...GITHUB_SIGN_IN } } },
        created,
      ),
    },
  });
  await chooseMyComputer();
  await pasteSiteUrl(PAGES_PAGE);

  expect(await screen.findByText("This site needs a GitHub sign-in")).toBeInTheDocument();
  expect(created).toEqual([
    {
      source_id: "",
      source_type: "documentation_website",
      operation: "documentation_site_check",
      payload: { url: PAGES_PAGE },
      device_id: "dev-1",
    },
  ]);
  expect(requestsTo(calls, "POST", "/api/v1/genes/documentation_website/site-check")).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Use the repository" }));

  expect(await screen.findByLabelText("Repository URL")).toHaveValue("https://github.example.com/acme/handbook");
  expect(screen.getByRole("radio", { name: /Local sync/ })).toBeChecked();
  expect(await screen.findByRole("region", { name: "Your computer" })).toBeInTheDocument();
});

test("a computer that is not ready checks nothing: its card says what it needs, and Next waits for it", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderSetup("/sources/new/documentation_website", {
    routes: {
      ...documentationSiteRoutes(SITE_OPENS),
      ...setupJobRoutes({}, created),
      "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([makeDevice({ status: "offline" })]),
    },
  });
  await chooseMyComputer();
  await pasteSiteUrl(DOCS_PAGE);

  expect(await screen.findByText("The site is checked from Alex's MacBook once it is ready. Its status is below.")).toBeInTheDocument();
  expect(screen.queryByText("Could not check the site")).not.toBeInTheDocument();
  expect(screen.getByLabelText("Site URL")).not.toHaveAttribute("aria-invalid");
  await next();
  expect(screen.getByRole("heading", { name: "Documentation site" })).toBeInTheDocument();
  expect(await screen.findByText("Next waits for the computer that checks the site. Its status is above.")).toBeInTheDocument();
  await waitFor(() => expect(document.getElementById("source-computer")).toContainElement(document.activeElement as HTMLElement));
  expect(created).toEqual([]);
});

test("with no computer chosen, Next moves to the computer choice instead of Site URL", async () => {
  renderSetup("/sources/new/documentation_website", {
    routes: {
      ...documentationSiteRoutes(SITE_OPENS),
      "GET /api/cloud/local-agent/status": () =>
        makeLocalSyncStatus([makeDevice(), makeDevice({ device_id: "dev-2", name: "Office desktop" })]),
    },
  });
  await chooseMyComputer();
  await pasteSiteUrl(DOCS_PAGE);
  expect(await screen.findByText("The site is checked from the computer that runs this source. Choose it below.")).toBeInTheDocument();

  await next();

  await waitFor(() => expect(screen.getByRole("radio", { name: /Alex's MacBook/ })).toHaveFocus());
});

test("a site that did not answer is asked again by Check again", async () => {
  let answer: Record<string, unknown> = { outcome: "unreachable", site_url: null, sitemap_url: null, repo_url: null, status: 503 };
  const { calls } = renderSetup("/sources/new/documentation_website", {
    routes: { ...documentationSiteRoutes(SITE_OPENS), "POST /api/v1/genes/documentation_website/site-check": () => answer },
  });
  await pasteSiteUrl(DOCS_ROOT);
  expect(await screen.findByText("The site answered HTTP 503")).toBeInTheDocument();

  answer = SITE_OPENS;
  await userEvent.click(screen.getByRole("button", { name: "Check again" }));

  const opens = await screen.findByText("The site opens without a sign-in.");
  expect(requestsTo(calls, "POST", "/api/v1/genes/documentation_website/site-check")).toHaveLength(2);
  // Check again left with its notice, so focus moved to the status that answers it.
  expect(opens.closest("#config-base_url-site-check")).toHaveFocus();
});

test("a check the server could not run says so in plain words, never the server's error text", async () => {
  renderSetup("/sources/new/documentation_website", {
    routes: {
      ...documentationSiteRoutes(SITE_OPENS),
      "POST /api/v1/genes/documentation_website/site-check": () => new Response("Internal Server Error", { status: 500 }),
    },
  });

  await pasteSiteUrl(DOCS_ROOT);

  expect(await screen.findByText("Could not check the site")).toBeInTheDocument();
  expect(screen.getByText("Apive could not run the check. Check again.")).toBeInTheDocument();
  expect(screen.queryByText(/Internal Server Error/)).not.toBeInTheDocument();
  // A check that could not run says nothing about the URL, so Site URL stays valid and is described by the status.
  const siteUrl = screen.getByLabelText("Site URL");
  expect(siteUrl).not.toHaveAttribute("aria-invalid");
  expect(siteUrl).toHaveAccessibleDescription(expect.stringContaining("Could not check the site"));
});

test("Where it runs on a documentation website says which network reads the site, since it has no credential", async () => {
  renderSetup("/sources/new/documentation_website", { routes: documentationSiteRoutes(SITE_OPENS) });

  expect(await screen.findByRole("radio", { name: /Apive server/ })).toHaveAccessibleDescription("Use your existing Apive server to read the site.");
  expect(screen.getByRole("radio", { name: /Local sync/ })).toHaveAccessibleDescription(
    "Use your computer when only its network can reach the site.",
  );
  expect(screen.queryByText(/credential/)).not.toBeInTheDocument();
});

test("on My computer an address that is not HTTPS is refused once, at Site URL, and never checked", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderSetup("/sources/new/documentation_website", {
    routes: {
      ...documentationSiteRoutes(SITE_OPENS),
      "POST /api/v1/genes/documentation_website/config-check": () => ({
        ...NO_ISSUES,
        issues: [{ key: "base_url", message: "Enter the site's address as an https:// URL" }],
      }),
      ...setupJobRoutes({ documentation_site_check: { status: "failed", result: { error: "Enter the site's address as an https:// URL" }, last_error: "Enter the site's address as an https:// URL" } }, created),
    },
  });
  await chooseMyComputer();
  await pasteSiteUrl("http://docs.example.com/handbook/");
  await next();

  expect(await screen.findAllByText("Enter the site's address as an https:// URL")).toHaveLength(1);
  expect(screen.queryByText("Could not check the site")).not.toBeInTheDocument();
  expect(created).toEqual([]);
});

test("a documentation website's settings never check its site", async () => {
  const { calls } = renderSetup("/sources/src-docs/settings", {
    sources: [
      makeSource({
        id: "src-docs",
        type: "documentation_website",
        name: "Handbook",
        config: { base_url: DOCS_ROOT, page_scope: "whole_site" },
      }),
    ],
    routes: documentationSiteRoutes(SITE_OPENS),
  });

  expect(await screen.findByLabelText("Source name")).toBeInTheDocument();
  expect(screen.getByText(DOCS_ROOT)).toBeInTheDocument();
  expect(requestsTo(calls, "POST", "/api/v1/genes/documentation_website/site-check")).toHaveLength(0);
});

test("a GitHub repository opened for a sign-in site suggests the site's folder once the server reads the repository", async () => {
  const path = `/sources/new/github_repo?${new URLSearchParams({
    repo_url: "https://github.example.com/acme/handbook",
    page_url: PAGES_PAGE,
    executor: "server",
  })}`;
  const { calls } = renderSetup(path, {
    routes: {
      "POST /api/v1/genes/github_repo/config-check": () => NO_ISSUES,
      "POST /api/v1/genes/github_repo/browse-tree": () => ({
        source_type: "github_repo",
        ref: "main",
        count: 2,
        truncated: false,
        items: [
          { path: "docs", type: "tree" },
          { path: "docs/guides/deploy.md", type: "blob", size: 10 },
        ],
        pages_source: { folder: "docs", page_file: "docs/guides/deploy.md" },
      }),
    },
  });

  expect(await screen.findByLabelText("Repository URL")).toHaveValue("https://github.example.com/acme/handbook");
  expect(screen.getByLabelText("Repository URL")).toHaveAccessibleDescription(expect.stringContaining("Filled from the site's check."));
  await userEvent.type(screen.getByLabelText("Personal Access Token"), "token-1");
  await next();

  expect(await screen.findByText("Suggested from the site")).toBeInTheDocument();
  expect(screen.getByText("docs/guides/deploy.md")).toBeInTheDocument();
  expect(await bodyOf(calls, "POST", "/api/v1/genes/github_repo/browse-tree")).toMatchObject({
    page_url: PAGES_PAGE,
    config: { repo_url: "https://github.example.com/acme/handbook", pat: "token-1" },
  });
  await userEvent.click(screen.getByRole("button", { name: "+ docs" }));
  expect(screen.getByText("docs")).toBeInTheDocument();
});

test("a GitHub repository opened for a privately published site asks for the repository the site is published from", async () => {
  const path = `/sources/new/github_repo?${new URLSearchParams({ repo_url: "", page_url: "https://abc123.pages.github.io/guide/", executor: "server" })}`;
  renderSetup(path, { routes: { "POST /api/v1/genes/github_repo/config-check": () => NO_ISSUES } });

  const repoUrl = await screen.findByLabelText("Repository URL");
  expect(repoUrl).toHaveValue("");
  expect(repoUrl).toHaveAccessibleDescription(expect.stringContaining("Enter the repository the site is published from."));
});

test("a GitHub repository opened for a sign-in site on My computer prefills only its repository", async () => {
  const path = `/sources/new/github_repo?${new URLSearchParams({
    repo_url: "https://github.example.com/acme/handbook",
    page_url: PAGES_PAGE,
    executor: "device",
    device: "dev-desktop",
  })}`;
  const { calls } = renderSetup(path, {
    routes: {
      "POST /api/v1/genes/github_repo/config-check": () => NO_ISSUES,
      "GET /api/cloud/local-agent/status": () =>
        makeLocalSyncStatus([makeDevice(), makeDevice({ device_id: "dev-desktop", name: "Alex's desktop" })]),
    },
  });

  expect(await screen.findByLabelText("Repository URL")).toHaveValue("https://github.example.com/acme/handbook");
  expect(screen.getByRole("radio", { name: /Local sync/ })).toBeChecked();
  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(within(card).getByText("Alex's desktop")).toBeInTheDocument();
  await next();

  expect(await screen.findByLabelText("Folders or Files")).toBeInTheDocument();
  expect(screen.queryByText("Suggested from the site")).not.toBeInTheDocument();
  expect(requestsTo(calls, "POST", "/api/v1/genes/github_repo/browse-tree")).toHaveLength(0);
});

const jiraBrowser = { playwright: false, cookie_reader: false, chrome: "available" as const };

function browserJira(browser: SourceExecutionDevice["browser"], active = false) {
  const source = deviceSource("browser_session", {
    type: "jira",
    config: { base_url: "https://jira.example.com", auth_mode: "browser_cookie", projects: ["ACME"] },
  });
  source.execution!.device!.browser = browser;
  if (active) source.connection_status = { state: "ready", reason: null };
  return source;
}

test("a newly chosen device only shows the prerequisite for browser sign-in", async () => {
  renderSetup("/sources/new/jira", {
    routes: { "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([makeDevice({ browser: jiraBrowser })]) },
  });
  await chooseMyComputer();
  const card = await screen.findByRole("region", { name: "Your computer" });
  expect(within(card).queryByText(/apive browser enable/)).toBeNull();
  await userEvent.click(screen.getByRole("radio", { name: "Browser session" }));
  expect(within(card).getByRole("status")).toHaveTextContent("apive browser enable");
});

test.each([
  [jiraBrowser, /apive browser enable/],
  [{ ...jiraBrowser, playwright: true, chrome: "invalid_path" as const }, /Correct APIVE_CHROME_PATH/],
] as const)("saved Jira only blocks sign-in when no capture path can run (%o)", async (browser, remedy) => {
  renderSetup("/sources/src-wiki/settings", { sources: [browserJira(browser)] });
  const card = within(await screen.findByRole("region", { name: "Your computer" }));
  expect(card.getByRole("status")).toHaveTextContent(remedy);
  expect(card.getByRole("button", { name: "Sign in" })).toBeDisabled();
});

test("a valid Jira session stays active with a single renewal warning", async () => {
  renderSetup("/sources/src-wiki/settings", { sources: [browserJira(jiraBrowser, true)] });
  const card = within(await screen.findByRole("region", { name: "Your computer" }));
  expect(card.getByRole("status")).toHaveTextContent(/Jira session active.*cannot renew.*apive browser enable/);
  expect(card.queryByRole("button", { name: "Sign in" })).toBeNull();
});

test("cookie capture stays available even when the job reports a missing interactive prerequisite", async () => {
  renderSetup("/sources/src-wiki/settings", {
    sources: [browserJira({ ...jiraBrowser, cookie_reader: true })],
    routes: setupJobRoutes({ credential_check: { status: "failed", result: { error_type: "browser_extra_missing", error: "private error" } } }),
  });
  const card = within(await screen.findByRole("region", { name: "Your computer" }));
  await userEvent.click(card.getByRole("button", { name: "Sign in" }));
  await card.findByText(/apive browser enable/);
  expect(card.getByRole("status")).not.toHaveTextContent("private error");
  expect(card.getByRole("button", { name: "Sign in" })).toBeEnabled();
});

test("Teams keeps its automatic computer through reordered heartbeats, sign-in and browsing", async () => {
  const jobs: Parameters<typeof setupJobRoutes>[1] = [];
  const browser = { ...jiraBrowser, playwright: true };
  const laptop = makeDevice({ name: "Laptop", browser });
  const desktop = makeDevice({ name: "Desktop", device_id: "dev-2", browser });
  const { queryClient } = renderSetup("/sources/new/teams", {
    routes: {
      "POST /api/v1/genes/teams/config-check": () => NO_ISSUES,
      ...setupJobRoutes({
        teams_auth_check: (read) => ({ status: read === 1 ? "failed" : "succeeded", result: { authenticated: read > 1 } }),
        teams_auth: { status: "succeeded", result: { authenticated: true } },
        teams_browse: { status: "succeeded", result: { group_chats: [{ id: "chat", topic: "Laptop chat" }] } },
      }, jobs),
      "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([laptop, desktop]),
    },
  });
  await screen.findByRole("button", { name: "Connect" });
  function report(devices: typeof laptop[]) {
    act(() => { queryClient.setQueryData(localSyncKeys.status, makeLocalSyncStatus(devices)); });
  }
  report([desktop, laptop]);
  await waitFor(() => expect(screen.getAllByRole("radio", { name: /Desktop|Laptop/ })[0]).toHaveAccessibleName("Desktop"));
  expect(screen.getByRole("radio", { name: "Laptop" })).toBeChecked();
  await userEvent.click(screen.getByRole("button", { name: "Connect" }));
  await screen.findByText("Teams session active");
  await next();
  await screen.findByText("Laptop chat");
  expect(jobs.map(({ operation, device_id }) => [operation, device_id])).toEqual([
    ["teams_auth_check", "dev-1"], ["teams_auth", "dev-1"], ["teams_auth_check", "dev-1"], ["teams_browse", "dev-1"],
  ]);
  await userEvent.click(screen.getByRole("button", { name: "Back" }));
  report([desktop, { ...laptop, status: "offline" }]);
  await waitFor(() => expect(jobs.at(-1)).toMatchObject({ operation: "teams_auth_check", device_id: "dev-2" }));
  report([laptop, desktop]);
  expect(await screen.findByRole("radio", { name: "Desktop" })).toBeChecked();
});

test("Teams keeps the selected computer across steps and isolates cached conversation lists", async () => {
  const jobs: Parameters<typeof setupJobRoutes>[1] = [];
  renderSetup("/sources/new/teams", {
    routes: {
      "POST /api/v1/genes/teams/config-check": () => NO_ISSUES,
      ...setupJobRoutes({
        teams_auth_check: { status: "succeeded", result: { authenticated: true } },
        teams_browse: (read) => ({
          status: "succeeded",
          result: { group_chats: [{ id: "chat-" + read, topic: read === 1 ? "Laptop chat" : "Desktop chat" }] },
        }),
      }, jobs),
      "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([
        makeDevice({ name: "Laptop", browser: jiraBrowser }),
        makeDevice({ name: "Desktop", device_id: "dev-2", browser: { ...jiraBrowser, playwright: true } }),
      ]),
    },
  });
  await screen.findByText("Teams session active");
  await userEvent.click(screen.getByRole("radio", { name: "Laptop" }));
  await screen.findByText(/apive browser enable/);
  await next();
  await screen.findByText("Laptop chat");
  await userEvent.click(screen.getByRole("button", { name: "Back" }));
  expect(await screen.findByRole("radio", { name: "Laptop" })).toBeChecked();
  await userEvent.click(screen.getByRole("radio", { name: "Desktop" }));
  await next();
  expect(await screen.findByText("Desktop chat")).toBeVisible();
  expect(screen.queryByText("Laptop chat")).toBeNull();
  expect(jobs.map((job) => [job.operation, job.device_id])).toEqual([
    ["teams_auth_check", "dev-2"], ["teams_auth_check", "dev-1"], ["teams_browse", "dev-1"], ["teams_browse", "dev-2"],
  ]);
});

test("a saved Teams source hides setup and never reads another member's local devices", async () => {
  const source = makeSource({
    type: "teams",
    ownership: { ...makeSource().ownership, execution_owner_user_id: "other", viewer_is_execution_owner: false },
    execution: { kind: "local_agent", operation: "teams_sync", credential_site: null },
  });
  const { calls } = renderSetup("/sources/src-wiki/settings", { sources: [source] });
  await screen.findByText(/Only the source owner can change/);
  const section = within(screen.getByRole("region", { name: "Teams session" }));
  expect(section.queryByRole("button")).toBeNull();
  expect(section.queryByText(/apive browser|apive daemon/)).toBeNull();
  expect(calls.some((request) => request.url.includes("local-agent"))).toBe(false);
});
