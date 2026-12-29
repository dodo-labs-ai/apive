import { makeOverview } from "../src/test/evaluationFixtures";
import { FORMS } from "./support/sourceTypeForms";
import { expect, test } from "./support/test";
import { appPath, appUrl } from "./support/appPath";
import { localSyncStatus } from "./support/localSync";

const SOURCE = {
  id: "src-wiki",
  type: "confluence",
  name: "Payroll wiki",
  config: {},
  status: "active",
  access_policy: "workspace",
  access_state: "active",
  last_sync: new Date().toISOString(),
  doc_count: 412,
  memory_count: 96,
  sync: { status: "success", started_at: null, finished_at: null, error_message: null },
  connection_status: { state: "ready", reason: null },
  created_at: "2026-09-01T00:00:00Z",
  project_binding: { mode: "fixed", project_key: "PAY" },
  capabilities: { can_sync: true, can_subscribe: true, can_configure: true, can_delete: true },
  execution: { kind: "server", operation: null, credential_site: null },
  enabled_for_me: true,
  pinned_for_me: false,
};

const RESPONSES: Record<string, unknown> = {
  "/api/v1/sources": { data: [SOURCE] },
  "/api/v1/projects": { data: [{ id: "p1", key: "PAY", name: "Payroll" }], can_manage: true },
  "/api/v1/genes/confluence/config-schema": FORMS.schemas.confluence,
  "/api/v1/genes": [{ name: "confluence", display_name: "Confluence" }],
  "/api/v1/source-list/preferences": { sort_mode: "name" },
  "/api/cloud/local-agent/status": localSyncStatus(false),
  "/api/v1/local-agent/jobs/current": { data: [] },
};

test("the Sources page renders in the shell", async ({ page }) => {
  await page.route("**/api/**", (route) => {
    const body = RESPONSES[new URL(route.request().url()).pathname];
    return body === undefined ? route.fallback() : route.fulfill({ json: body });
  });

  await page.goto(appPath());

  await expect(page).toHaveURL(appUrl("sources"));
  await expect(page.getByRole("heading", { name: "Sources" })).toBeVisible();
  await expect(page.getByRole("table", { name: "Sources" }).getByText("Payroll wiki")).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Sources" })).toHaveAttribute("aria-current", "page");
  await expect(page.getByRole("link", { name: "Memories" })).toHaveCount(0);
  await expect(page.getByText("Local sync offline")).toHaveCount(0);
});

test("a source's scope change in progress shows in its drawer and restores the previous scope", async ({ page }) => {
  const restoreConfig = { base_url: "https://wiki.example", sync_mode: "spaces", spaces: ["ENG"] };
  const source = {
    ...SOURCE,
    scope_transition: {
      id: "scope-transition-1",
      status: "failed",
      previous_scope: { sync_mode: "spaces", spaces: ["ENG"] },
      target_scope: { sync_mode: "spaces", spaces: ["ENG", "OPS"] },
      created_at: "2026-09-29T09:00:00Z",
      updated_at: "2026-09-29T11:00:00Z",
      members_committed: 117,
      listed_count: 120,
      excluded_scopes_due: false,
      error: null,
      failing_items: { count: 0, retrying_after_upgrade: 0, items: [] },
      restore_config: restoreConfig,
      removes: "at_completion",
    },
  };
  const saved: unknown[] = [];
  await page.route("**/api/**", (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "POST" && path === "/api/v1/sources/src-wiki/scope-change-preview") {
      return route.fulfill({
        json: { outcome: "returns_to_previous_scope", open_transition: true, removes: "at_completion", refusal: null },
      });
    }
    if (request.method() === "PUT" && path === "/api/v1/sources/src-wiki") {
      saved.push(request.postDataJSON());
      return route.fulfill({ json: { ok: true, id: "src-wiki" } });
    }
    const body = path === "/api/v1/sources" ? { data: [source] } : RESPONSES[path];
    return body === undefined ? route.fallback() : route.fulfill({ json: body });
  });

  await page.goto(appPath("sources"));
  await page.getByRole("table", { name: "Sources" }).getByText("Payroll wiki").click();
  const drawer = page.getByRole("dialog", { name: "Payroll wiki" });
  await expect(drawer.getByRole("heading", { name: "Scope change in progress" })).toBeVisible();
  await expect(drawer.getByText("117 of 120 listed items synced under the new scope")).toBeVisible();

  await drawer.getByRole("button", { name: "Restore the previous scope" }).click();
  await page.getByRole("dialog", { name: "Restore the previous scope?" }).getByRole("button", { name: "Restore" }).click();

  await expect.poll(() => saved).toEqual([{ config: restoreConfig, expected_scope_transition_id: "scope-transition-1" }]);
});

test.describe("Cloud deletion", () => {
  test.use({ edition: "cloud" });

  test("deleting a source is one confirmation with nothing to type", async ({ page }) => {
    const name = "Engineering handbook";
    let deleted = false;
    await page.route("**/api/**", (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (request.method() === "DELETE" && path === `/api/v1/sources/${SOURCE.id}`) {
        deleted = true;
        return route.fulfill({ json: { status: "deleted" } });
      }
      if (new URL(route.request().url()).pathname === "/api/v1/agent-evaluations/online-overview") {
        return route.fulfill({ json: makeOverview({ sources: [] }) });
      }
      const body = path === "/api/v1/sources" ? { data: [{ ...SOURCE, name }] } : RESPONSES[path];
      return body === undefined ? route.fallback() : route.fulfill({ json: body });
    });

    await page.goto(appPath("sources"));
    await page.getByRole("button", { name: `More actions for ${name}` }).click();
    await page.getByRole("menuitem", { name: "Delete source" }).click();

    const dialog = page.getByRole("dialog", { name: `Delete ${name}?` });
    await expect(dialog).toContainText("412 items it synced");
    await expect(dialog).toContainText("96 memories");
    await expect(dialog.getByRole("textbox")).toHaveCount(0);
    await dialog.getByRole("button", { name: "Delete source" }).click();

    await expect(dialog).toBeHidden();
    expect(deleted).toBe(true);
  });
});

test("first folder setup fits a narrow window and reveals the picker on a device report", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 820 });
  await page.clock.install();
  let connected = false;
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/cloud/local-agent/status") return route.fulfill({ json: localSyncStatus(connected) });
    if (path === "/api/v1/genes") return route.fulfill({ json: FORMS.genes });
    if (path === "/api/v1/genes/local_markdown/config-schema") return route.fulfill({ json: FORMS.schemas.local_markdown });
    const body = RESPONSES[path];
    return body === undefined ? route.fallback() : route.fulfill({ json: body });
  });

  await page.goto(appPath("sources/new/local_markdown"));
  const panel = page.getByRole("region", { name: "Your computers" });
  const button = (name: string) => panel.getByRole("button", { name, exact: true });
  await expect(button("Start setup")).toBeVisible();
  const main = page.getByRole("main");
  const fitsWindow = () => main.evaluate((node) => node.scrollWidth <= node.clientWidth);
  expect(await fitsWindow()).toBe(true);
  await expect(panel).toBeInViewport({ ratio: 1 });
  await expect(page.getByLabel("Folder Path")).toHaveCount(0);
  await button("Start setup").click();
  await button("Use this server").click();
  await expect(panel.getByRole("button", { name: "Copy uv tool install --python 3.12 apive", exact: true })).toBeInViewport({ ratio: 1 });
  await expect(panel.getByText(/Google Chrome|\[browser\]/)).toHaveCount(0);
  await button("Continue").click();
  await expect(panel.getByRole("button", { name: /^Copy apive setup/ })).toBeInViewport({ ratio: 1 });
  await expect(page.getByText("Waiting for this computer…")).toBeVisible();
  expect(await fitsWindow()).toBe(true);
  connected = true;
  await page.clock.fastForward(10_000);
  await expect(page.getByRole("button", { name: "Choose folder" })).toBeEnabled();
  await expect(page.getByRole("radio", { name: /Alex's MacBook/ })).toBeChecked();
  await expect(page.getByRole("button", { name: "Next" })).toBeVisible();
  await expect(panel.getByText("Waiting for this computer…")).toHaveCount(0);
  await expect(page.getByRole("status").filter({ hasText: "Computer connected. Choose a folder to sync." })).toHaveCount(1);
});

test("a Teams renewal warning opens the connection step and preserves the cached session", async ({ page }) => {
  const status = localSyncStatus(true);
  const source = {
    ...SOURCE, id: "src-teams", type: "teams", name: "Team chats",
    config: { region: "emea", conversation_ids: ["19:planning@thread.v2"] },
    ownership: { viewer_is_execution_owner: true, execution_owner_user_id: "local" },
    capabilities: { ...SOURCE.capabilities, can_configure_connection: true },
    connection_status: null,
    execution: {
      kind: "local_agent", operation: "teams_sync", credential_site: null,
      browser: { online: 1, missing_chrome: 1, missing_playwright: 0, capable: 0, unknown: 0 },
    },
  };
  const bodies: Record<string, unknown> = {
    ...RESPONSES,
    "/api/v1/sources": { data: [source] },
    "/api/v1/genes": FORMS.genes,
    "/api/v1/genes/teams/config-schema": FORMS.schemas.teams,
    "/api/v1/genes/teams/config-check": { derived: {}, facts: [], issues: [], credential_site: null },
    "/api/cloud/local-agent/status": {
      ...status, teams_sources: 1,
      devices: [{ ...status.devices[0], browser: { playwright: true, cookie_reader: true, chrome: "not_found" } }],
    },
    "/api/cloud/local-agent/jobs/teams_auth_check": { status: "succeeded", result: { authenticated: true } },
    "/api/cloud/local-agent/jobs/teams_browse": { status: "succeeded", result: { teams: [], group_chats: [], individual_chats: [] } },
  };
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/v1/local-agent/jobs") {
      const job = route.request().postDataJSON();
      expect(job.device_id).toBe("dev-1");
      return route.fulfill({ json: { job_id: job.operation, status: "queued" } });
    }
    return bodies[path] ? route.fulfill({ json: bodies[path] }) : route.fallback();
  });

  await page.goto(appPath("sources"));
  const table = page.getByRole("table", { name: "Sources" });
  await expect(table.getByText("Google Chrome required for renewal")).toBeVisible();
  await table.getByRole("button", { name: "Configure", exact: true }).click();
  await expect(page).toHaveURL(appUrl("sources/src-teams/settings?step=connection"));
  const panel = page.locator('section[aria-label="Teams session"]');
  await expect(panel.getByRole("status")).toContainText("Teams session active");
  await expect(panel.getByRole("status")).toContainText("Install Google Chrome");
  await expect(panel.getByRole("button", { name: "Check again" })).toBeEnabled();
});

test("View details brings a missing attachment into view in a short drawer", async ({ page }) => {
  await page.setViewportSize({ width: 820, height: 520 });
  const source = {
    ...SOURCE,
    attachment_warnings: {
      count: 1, retrying_after_upgrade: 0,
      items: [{ document_id: "doc-1", title: "Travel policy", message: "The page synced, but Apive could not find “map.png”." }],
    },
  };
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    const body = path === "/api/v1/sources" ? { data: [source] } : RESPONSES[path];
    return body === undefined ? route.fallback() : route.fulfill({ json: body });
  });

  await page.goto(appPath("sources"));
  await page.getByRole("table", { name: "Sources" }).getByText("Payroll wiki").click();
  const drawer = page.getByRole("dialog", { name: "Payroll wiki" });
  const message = drawer.getByText(/map\.png/);
  await expect(message).not.toBeInViewport();
  await drawer.getByRole("button", { name: "View details" }).click();
  await expect(drawer.getByRole("region", { name: "Sync details" })).toBeFocused();
  await expect(message).toBeInViewport({ ratio: 1 });
});
