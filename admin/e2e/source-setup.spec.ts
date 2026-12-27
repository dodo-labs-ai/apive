import { FORMS } from "./support/sourceTypeForms";
import { expect, test, type Page, type Route } from "./support/test";
import { appPath, appUrl } from "./support/appPath";
import { localSyncStatus } from "./support/localSync";

const CONFLUENCE_CONFIG = { base_url: "https://wiki.example.com", sync_mode: "space", spaces: ["PAY"], pat_configured: true };

const SOURCE = {
  id: "src-wiki",
  type: "confluence",
  name: "Payroll wiki",
  config: CONFLUENCE_CONFIG,
  status: "active",
  access_policy: "workspace",
  access_state: "active",
  last_sync: new Date().toISOString(),
  doc_count: 412,
  memory_count: 96,
  sync: { status: "success", run_id: "run-1", started_at: null, finished_at: null, error_message: null },
  connection_status: { state: "ready", reason: null },
  created_at: "2026-09-01T00:00:00Z",
  project_binding: { mode: "fixed", project_key: "PAY" },
  capabilities: { can_sync: true, can_subscribe: true, can_configure: true, can_configure_connection: true, can_delete: true },
  execution: { kind: "server", operation: null, credential_site: "https://wiki.example.com" },
  enabled_for_me: true,
  pinned_for_me: false,
  sync_schedule: null,
};

const RESPONSES: Record<string, unknown> = {
  "GET /api/v1/genes": FORMS.genes,
  "GET /api/v1/genes/confluence/config-schema": FORMS.schemas.confluence,
  "GET /api/v1/projects": { data: [{ id: "p1", key: "PAY", name: "Payroll", memory_count: 1 }], can_manage: true },
  "GET /api/v1/source-list/preferences": { sort_mode: "name" },
  "GET /api/cloud/local-agent/status": localSyncStatus(true),
  "GET /api/v1/local-agent/jobs/current": { data: [] },
  "POST /api/v1/genes/confluence/config-check": { derived: {}, facts: [], issues: [], credential_site: "https://wiki.example.com" },
};

/** Stubs the API: `routes` answers first, then the shared responses; anything else is a 404 the test would notice. */
async function stubApi(page: Page, routes: Record<string, (route: Route) => unknown>) {
  await page.route("**/api/**", (route) => {
    const request = route.request();
    const key = `${request.method()} ${new URL(request.url()).pathname}`;
    const handler = routes[key];
    if (handler) return handler(route);
    const body = RESPONSES[key];
    return body === undefined ? route.fallback() : route.fulfill({ json: body });
  });
}

test("a Confluence source is created from the type picker", async ({ page }) => {
  const created: unknown[] = [];
  await stubApi(page, {
    "GET /api/v1/sources": (route) => route.fulfill({ json: { data: created.length > 0 ? [SOURCE] : [] } }),
    "POST /api/v1/sources/src-wiki/sync": (route) => route.fulfill({ status: 202, json: { ok: true, coalesced: false } }),
    "POST /api/v1/sources": (route) => {
      created.push(route.request().postDataJSON());
      return route.fulfill({ json: { id: "src-wiki", name: "Payroll wiki", type: "confluence", access_policy: "private" } });
    },
  });

  await page.goto(appPath("sources"));
  await page.getByRole("button", { name: "Add source" }).first().click();
  await expect(page).toHaveURL(appUrl("sources/new"));
  await page.getByRole("list", { name: "Source types" }).getByRole("link", { name: /Confluence/ }).click();
  await expect(page).toHaveURL(appUrl("sources/new/confluence"));

  await page.getByLabel("Wiki URL").fill("https://wiki.example.com");
  await page.getByLabel("Personal Access Token").fill("token-1");
  await page.getByRole("button", { name: "Next" }).click();
  await page.getByLabel("Spaces to Sync").fill("PAY");
  await page.getByLabel("Spaces to Sync").press("Enter");
  await page.getByRole("button", { name: "Next" }).click();
  await page.getByLabel("Source name").fill("Payroll wiki");
  await page.getByRole("button", { name: "Create source" }).click();

  await expect.poll(() => created).toEqual([
    {
      name: "Payroll wiki",
      type: "confluence",
      access_policy: "private",
      config: { base_url: "https://wiki.example.com", pat: "token-1", spaces: ["PAY"] },
      executor: "server",
      project_binding: null,
      sync_schedule: { enabled: false, interval_minutes: 1440 },
    },
  ]);
  await expect(page).toHaveURL(appUrl("sources"));
});

test("a scope edit saved during a running sync stops the sync first", async ({ page }) => {
  const saved: unknown[] = [];
  const stopped: string[] = [];
  const running = {
    ...SOURCE,
    sync: { status: "running", run_id: "ssr-1", started_at: new Date().toISOString(), finished_at: null, error_message: null },
  };
  await stubApi(page, {
    "GET /api/v1/sources": (route) => route.fulfill({ json: { data: [running] } }),
    "POST /api/v1/sources/src-wiki/scope-change-preview": (route) =>
      route.fulfill({ json: { outcome: "opens_transition", open_transition: false, refusal: null } }),
    "POST /api/v1/sources/src-wiki/sync/stop": (route) => {
      stopped.push("src-wiki");
      return route.fulfill({ json: { source_id: "src-wiki", outcome: "stopping", run_id: "ssr-1", local_agent_job_ids: [] } });
    },
    "GET /api/v1/sources/src-wiki/sync-runs/ssr-1": (route) => route.fulfill({ json: { run_id: "ssr-1", status: "failed" } }),
    "PUT /api/v1/sources/src-wiki": (route) => {
      saved.push(route.request().postDataJSON());
      return route.fulfill({ json: { ok: true, id: "src-wiki" } });
    },
  });

  await page.goto(appPath("sources/src-wiki/settings?step=scope"));
  await expect(page.getByText("A sync of this source is running")).toBeVisible();
  await page.getByLabel("Spaces to Sync").fill("OPS");
  await page.getByLabel("Spaces to Sync").press("Enter");
  await page.getByRole("button", { name: "Save changes" }).click();
  const dialog = page.getByRole("dialog", { name: "Stop the sync and save?" });
  await dialog.getByRole("button", { name: "Stop the sync and save" }).click();

  await expect.poll(() => saved).toEqual([
    {
      name: "Payroll wiki",
      sync_schedule: { enabled: false, interval_minutes: 1440 },
      project_binding: { mode: "fixed", project_key: "PAY" },
      config: { base_url: "https://wiki.example.com", sync_mode: "space", spaces: ["PAY", "OPS"] },
    },
  ]);
  expect(stopped).toEqual(["src-wiki"]);
  await expect(page).toHaveURL(appUrl("sources"));
});

/** Stubs local setup jobs: each job is named for its operation and completes with what `results` gives it. */
function setupJobs(results: Record<string, unknown>, created: unknown[]): Record<string, (route: Route) => unknown> {
  const routes: Record<string, (route: Route) => unknown> = {
    "POST /api/v1/local-agent/jobs": (route) => {
      const body = route.request().postDataJSON() as { operation: string };
      created.push(body);
      return route.fulfill({ status: 201, json: { job_id: `laj-${body.operation}`, status: "queued" } });
    },
  };
  for (const [operation, result] of Object.entries(results)) {
    routes[`GET /api/cloud/local-agent/jobs/laj-${operation}`] = (route) =>
      route.fulfill({ json: { job_id: `laj-${operation}`, status: "succeeded", last_error: null, result: { operation, error: null, ...(result as object) } } });
  }
  return routes;
}

test("a Teams source is created with the conversations its session lists", async ({ page }) => {
  const created: unknown[] = [];
  const jobs: unknown[] = [];
  await stubApi(page, {
    "GET /api/v1/sources": (route) => route.fulfill({ json: { data: [] } }),
    "GET /api/v1/genes/teams/config-schema": (route) => route.fulfill({ json: FORMS.schemas.teams }),
    "POST /api/v1/genes/teams/config-check": (route) => route.fulfill({ json: { derived: {}, facts: [], issues: [], credential_site: null } }),
    "POST /api/v1/sources/src-teams/sync": (route) =>
      route.fulfill({ status: 202, json: { ok: true, coalesced: false } }),
    "POST /api/v1/sources": (route) => {
      created.push(route.request().postDataJSON());
      return route.fulfill({ json: { id: "src-teams", name: "Team chats", type: "teams", access_policy: "private" } });
    },
    ...setupJobs(
      {
        teams_auth_check: { region: "emea", authenticated: true, expires_in_minutes: 50 },
        teams_browse: {
          region: "emea",
          favorites: [],
          teams: [{ id: "t-eng", displayName: "Engineering", channels: [{ id: "19:arch@thread.tacv2", displayName: "Architecture" }] }],
          group_chats: [{ id: "19:planning@thread.v2", topic: "Planning chat", lastActivity: null }],
          individual_chats: [],
        },
      },
      jobs,
    ),
  });

  await page.goto(appPath("sources/new/teams"));
  await expect(page.getByText("Teams session active")).toBeVisible();
  await page.getByRole("button", { name: "Next" }).click();
  await page.getByRole("list", { name: "Teams conversations" }).getByRole("button", { name: /Planning chat/ }).click();
  await expect(page.getByRole("list", { name: "Selected conversations" })).toContainText("Planning chat");
  await page.getByRole("button", { name: "Next" }).click();
  await page.getByLabel("Source name").fill("Team chats");
  await page.getByRole("button", { name: "Create source" }).click();

  await expect.poll(() => created).toEqual([
    {
      name: "Team chats",
      type: "teams",
      access_policy: "private",
      config: { conversation_ids: ["19:planning@thread.v2"] },
      executor: "server",
      project_binding: null,
      sync_schedule: { enabled: false, interval_minutes: 60 },
    },
  ]);
  expect(jobs).toEqual([
    { device_id: "dev-1", source_id: "", source_type: "teams", operation: "teams_auth_check", payload: { region: "emea" } },
    { device_id: "dev-1", source_id: "", source_type: "teams", operation: "teams_browse", payload: { region: "emea" } },
  ]);
  await expect(page).toHaveURL(appUrl("sources"));
});

test("a GitHub repository source syncs the folder chosen from its tree", async ({ page }) => {
  const created: unknown[] = [];
  const syncs: unknown[] = [];
  await stubApi(page, {
    "GET /api/v1/sources": (route) => route.fulfill({ json: { data: [] } }),
    "GET /api/v1/genes/github_repo/config-schema": (route) => route.fulfill({ json: FORMS.schemas.github_repo }),
    // The server names the repository URL's origin as the site, once the configuration has one.
    "POST /api/v1/genes/github_repo/config-check": (route) => {
      const repoUrl = (route.request().postDataJSON() as { config: { repo_url?: string } }).config.repo_url;
      return route.fulfill({ json: { derived: {}, facts: [], issues: [], credential_site: repoUrl ? new URL(repoUrl).origin : null } });
    },
    "POST /api/v1/genes/github_repo/browse-tree": (route) =>
      route.fulfill({
        json: {
          source_type: "github_repo",
          ref: "main",
          count: 3,
          truncated: false,
          items: [
            { path: "docs", type: "tree" },
            { path: "docs/guide.md", type: "blob", size: 10 },
            { path: "README.md", type: "blob", size: 10 },
          ],
        },
      }),
    "POST /api/v1/sources/src-repo/sync": (route) => {
      syncs.push(route.request().postDataJSON());
      return route.fulfill({ status: 202, json: { ok: true, coalesced: false } });
    },
    "POST /api/v1/sources": (route) => {
      created.push(route.request().postDataJSON());
      return route.fulfill({ json: { id: "src-repo", name: "Docs repo", type: "github_repo", access_policy: "private" } });
    },
  });

  await page.goto(appPath("sources/new/github_repo"));
  await page.getByLabel("Repository URL").fill("https://github.com/acme/docs");
  await page.getByRole("button", { name: "Next" }).click();
  await page.getByRole("button", { name: "Browse repository" }).first().click();
  await page.getByRole("tree", { name: "Repository paths" }).getByRole("checkbox", { name: "docs", exact: true }).click();
  await page.getByRole("button", { name: "Next" }).click();
  await page.getByLabel("Source name").fill("Docs repo");
  await page.getByRole("button", { name: "Create source" }).click();

  await expect.poll(() => created).toEqual([
    {
      name: "Docs repo",
      type: "github_repo",
      access_policy: "private",
      config: { repo_url: "https://github.com/acme/docs", include_paths: ["docs"] },
      executor: "server",
      project_binding: null,
      sync_schedule: { enabled: false, interval_minutes: 1440 },
    },
  ]);
  await expect(page).toHaveURL(appUrl("sources"));
  expect(syncs).toEqual([{ dry_run: false, force_full_sync: false }]);
});

const NO_ISSUES = { derived: {}, facts: [], issues: [], credential_site: null };

test("a documentation site is created from a pasted page, with the site's root and the page as its scope", async ({ page }) => {
  const created: unknown[] = [];
  const checked: unknown[] = [];
  await stubApi(page, {
    "POST /api/v1/sources/src-docs/sync": (route) => route.fulfill({ status: 503, json: { detail: "Unavailable" } }),
    "GET /api/v1/sources": (route) => route.fulfill({ json: { data: [] } }),
    "GET /api/v1/genes/documentation_website/config-schema": (route) => route.fulfill({ json: FORMS.schemas.documentation_website }),
    "POST /api/v1/genes/documentation_website/config-check": (route) => route.fulfill({ json: NO_ISSUES }),
    "POST /api/v1/genes/documentation_website/site-check": (route) => {
      checked.push(route.request().postDataJSON());
      return route.fulfill({
        json: { outcome: "opens", site_url: "https://docs.example.com/handbook/", sitemap_url: null, repo_url: null, status: 200 },
      });
    },
    "POST /api/v1/sources": (route) => {
      created.push(route.request().postDataJSON());
      return route.fulfill({ json: { id: "src-docs", name: "Handbook", type: "documentation_website", access_policy: "private" } });
    },
  });

  await page.goto(appPath("sources/new/documentation_website"));
  await page.getByLabel("Site URL").fill("https://docs.example.com/handbook/guides/deploy/");
  await page.getByLabel("Site URL").blur();
  await expect(page.getByText("The site opens without a sign-in.")).toBeVisible();
  await expect(page.getByLabel("Site URL")).toHaveValue("https://docs.example.com/handbook/");
  await page.getByRole("button", { name: "Next" }).click();
  await expect(page.getByRole("heading", { name: "Pages to sync" })).toBeVisible();
  await page.getByRole("button", { name: "Next" }).click();
  await page.getByLabel("Source name").fill("Handbook");
  await page.getByRole("button", { name: "Create source" }).click();

  await expect.poll(() => created).toEqual([
    {
      name: "Handbook",
      type: "documentation_website",
      access_policy: "private",
      config: {
        base_url: "https://docs.example.com/handbook/",
        page_scope: "selected_pages",
        page_urls: ["https://docs.example.com/handbook/guides/deploy/"],
      },
      executor: "server",
      project_binding: null,
      sync_schedule: { enabled: false, interval_minutes: 1440 },
    },
  ]);
  expect(checked).toEqual([{ url: "https://docs.example.com/handbook/guides/deploy/" }]);
  await expect(page.getByText(/Handbook created. Could not confirm the first sync/)).toBeVisible();
  await expect(page).toHaveURL(appUrl("sources"));
});

test("Check again keeps keyboard focus on the site check's status while it asks and once it answers", async ({ page }) => {
  let answer: Record<string, unknown> = { outcome: "unreachable", site_url: null, sitemap_url: null, repo_url: null, status: 503 };
  let release: (() => void) | null = null;
  await stubApi(page, {
    "GET /api/v1/sources": (route) => route.fulfill({ json: { data: [] } }),
    "GET /api/v1/genes/documentation_website/config-schema": (route) => route.fulfill({ json: FORMS.schemas.documentation_website }),
    "POST /api/v1/genes/documentation_website/config-check": (route) => route.fulfill({ json: NO_ISSUES }),
    "POST /api/v1/genes/documentation_website/site-check": async (route) => {
      const answered = answer;
      if (answered.outcome === "opens") await new Promise<void>((resolve) => (release = resolve));
      return route.fulfill({ json: answered });
    },
  });

  await page.goto(appPath("sources/new/documentation_website"));
  await page.getByLabel("Site URL").fill("https://docs.example.com/handbook/");
  await page.getByLabel("Site URL").blur();
  await expect(page.getByText("The site answered HTTP 503")).toBeVisible();

  answer = { outcome: "opens", site_url: "https://docs.example.com/handbook/", sitemap_url: null, repo_url: null, status: 200 };
  await page.getByRole("button", { name: "Check again" }).focus();
  await page.keyboard.press("Enter");
  const status = page.locator("#config-base_url-site-check");
  await expect(page.getByText("Checking the site…")).toBeVisible();
  await expect(status).toBeFocused();
  await expect.poll(() => release !== null).toBe(true);
  release!();

  await expect(page.getByText("The site opens without a sign-in.")).toBeVisible();
  await expect(status).toBeFocused();
});

test("a site that needs a GitHub sign-in is read from its repository, with the site's folder suggested", async ({ page }) => {
  const browsed: unknown[] = [];
  await stubApi(page, {
    "GET /api/v1/sources": (route) => route.fulfill({ json: { data: [] } }),
    "GET /api/v1/genes/documentation_website/config-schema": (route) => route.fulfill({ json: FORMS.schemas.documentation_website }),
    "GET /api/v1/genes/github_repo/config-schema": (route) => route.fulfill({ json: FORMS.schemas.github_repo }),
    "POST /api/v1/genes/documentation_website/config-check": (route) => route.fulfill({ json: NO_ISSUES }),
    "POST /api/v1/genes/github_repo/config-check": (route) => route.fulfill({ json: NO_ISSUES }),
    "POST /api/v1/genes/documentation_website/site-check": (route) =>
      route.fulfill({
        json: { outcome: "github_sign_in", site_url: null, sitemap_url: null, repo_url: "https://github.example.com/acme/handbook", status: null },
      }),
    "POST /api/v1/genes/github_repo/browse-tree": (route) => {
      browsed.push(route.request().postDataJSON());
      return route.fulfill({
        json: {
          source_type: "github_repo",
          ref: "main",
          count: 3,
          truncated: false,
          items: [
            { path: "docs", type: "tree" },
            { path: "docs/guides/deploy.md", type: "blob", size: 10 },
            { path: "README.md", type: "blob", size: 10 },
          ],
          pages_source: { folder: "docs", page_file: "docs/guides/deploy.md" },
        },
      });
    },
  });
  const pageUrl = "https://pages.github.example.com/acme/handbook/latest/guides/deploy/";

  await page.goto(appPath("sources/new/documentation_website"));
  await page.getByLabel("Site URL").fill(pageUrl);
  await page.getByLabel("Site URL").blur();
  await expect(page.getByText("This site needs a GitHub sign-in")).toBeVisible();
  await page.getByRole("button", { name: "Use the repository" }).click();

  await expect(page.getByRole("heading", { name: "Add GitHub Repository" })).toBeVisible();
  await expect(page.getByLabel("Repository URL")).toHaveValue("https://github.example.com/acme/handbook");
  await page.getByLabel("Personal Access Token").fill("token-1");
  await page.getByRole("button", { name: "Next" }).click();
  await expect(page.getByText("The page you pasted is built from")).toBeVisible();
  await page.getByRole("button", { name: "+ docs" }).click();
  await expect(page.getByRole("button", { name: "+ docs" })).toHaveCount(0);
  expect(browsed[0]).toMatchObject({ page_url: pageUrl, config: { pat: "token-1" } });
});

test("a long step summary stays inside the setup page at a narrow window", async ({ page }) => {
  const pageUrl =
    "https://wiki.example.com/pages/viewpage.action?pageId=4815162342&spaceKey=PAYROLL&title=Payroll+processing+runbook+for+quarter+end+close";
  await stubApi(page, { "GET /api/v1/sources": (route) => route.fulfill({ json: { data: [] } }) });
  await page.setViewportSize({ width: 800, height: 900 });

  await page.goto(appPath("sources/new/confluence?step=scope"));
  await page.getByRole("radio", { name: "This page tree" }).click();
  await page.getByLabel("Page Tree Root").fill(pageUrl);
  await page.getByRole("button", { name: "Next" }).click();
  const summary = page.getByRole("navigation", { name: "Setup steps" }).getByText(`This page tree; ${pageUrl}`);
  await expect(summary).toBeVisible();

  // The main column does not scroll sideways.
  const overflow = await page.locator("main").evaluate((main: { scrollWidth: number; clientWidth: number }) => main.scrollWidth - main.clientWidth);
  expect(overflow).toBe(0);
  await expect(summary).toHaveAttribute("title", `This page tree; ${pageUrl}`);
});

test("the settings page keeps its sections and Save changes inside a narrow window", async ({ page }) => {
  await stubApi(page, { "GET /api/v1/sources": (route) => route.fulfill({ json: { data: [SOURCE] } }) });
  await page.setViewportSize({ width: 800, height: 900 });

  await page.goto(appPath("sources/src-wiki/settings?step=details"));
  await expect(page.getByRole("heading", { name: "Details", level: 2 })).toBeFocused();
  await expect(page.getByRole("button", { name: "Save changes" })).toBeInViewport();

  const overflow = await page.locator("main").evaluate((main: { scrollWidth: number; clientWidth: number }) => main.scrollWidth - main.clientWidth);
  expect(overflow).toBe(0);
});

test("the settings page's section nav marks the section scrolled into view", async ({ page }) => {
  await stubApi(page, { "GET /api/v1/sources": (route) => route.fulfill({ json: { data: [SOURCE] } }) });
  await page.setViewportSize({ width: 1280, height: 700 });

  await page.goto(appPath("sources/src-wiki/settings"));
  const nav = page.getByRole("navigation", { name: "Settings sections" });
  await expect(nav.getByRole("button", { name: /^Confluence site/ })).toHaveAttribute("aria-current", "location");

  // The main column scrolls, not the window.
  await page.locator("main").evaluate((main) => main.scrollTo({ top: main.scrollHeight }));
  await expect(nav.getByRole("button", { name: /^Details/ })).toHaveAttribute("aria-current", "location");
  await page.locator("main").evaluate((main) => main.scrollTo({ top: 0 }));
  await expect(nav.getByRole("button", { name: /^Confluence site/ })).toHaveAttribute("aria-current", "location");
});

test("a settings link to a section keeps that section marked in the nav once it scrolls there", async ({ page }) => {
  await stubApi(page, { "GET /api/v1/sources": (route) => route.fulfill({ json: { data: [SOURCE] } }) });
  await page.setViewportSize({ width: 1280, height: 900 });

  await page.goto(appPath("sources/src-wiki/settings?step=details"));
  await expect(page.getByRole("heading", { name: "Details", level: 2 })).toBeFocused();
  const nav = page.getByRole("navigation", { name: "Settings sections" });
  // Wait out the smooth scroll, whose scroll events pass the earlier sections.
  await page.waitForTimeout(1000);
  await expect(nav.getByRole("button", { name: /^Details/ })).toHaveAttribute("aria-current", "location");
});

test("a control focused with Tab on the settings page shows above the sticky Save changes bar", async ({ page }) => {
  await stubApi(page, { "GET /api/v1/sources": (route) => route.fulfill({ json: { data: [SOURCE] } }) });
  await page.setViewportSize({ width: 1280, height: 600 });

  await page.goto(appPath("sources/src-wiki/settings"));
  await page.getByRole("heading", { name: "Confluence site", level: 2 }).focus();
  const barTop = await page.getByRole("button", { name: "Save changes" }).evaluate((save) => save.parentElement!.getBoundingClientRect().top);
  let checked = 0;
  for (let press = 0; press < 60; press += 1) {
    await page.keyboard.press("Tab");
    const focused = await page.locator(":focus").evaluate(
      (element: {
        closest(selector: string): unknown;
        getBoundingClientRect(): { bottom: number; height: number };
        id: string;
        tagName: string;
      }) => {
        // Past the last section's controls, focus reaches the bar itself.
        if (!element.closest("form") || element.closest(".sticky")) return null;
        const { bottom, height } = element.getBoundingClientRect();
        return { bottom, height, name: element.id || element.tagName };
      },
    );
    if (focused === null) break;
    if (focused.height === 0) continue;
    checked += 1;
    expect(focused.bottom, `${focused.name} is under the Save changes bar`).toBeLessThanOrEqual(barTop);
  }
  expect(checked).toBeGreaterThan(5);
});

test("Teams checks each computer and opens sign-in on the selected computer", async ({ page }) => {
  const status = localSyncStatus(true);
  const device = status.devices[0]!;
  const devices = [
    { ...device, name: "Laptop", browser: { playwright: false, cookie_reader: true, chrome: "available" } },
    { ...device, device_id: "dev-2", name: "Desktop", browser: { playwright: true, cookie_reader: false, chrome: "available" } },
  ];
  const jobs: { operation: string; device_id: string }[] = [];
  await stubApi(page, {
    "GET /api/v1/genes/teams/config-schema": (route) => route.fulfill({ json: FORMS.schemas.teams }),
    "GET /api/cloud/local-agent/status": (route) => route.fulfill({ json: { ...status, devices } }),
    ...setupJobs({ teams_auth: { authenticated: true }, teams_auth_check: {} }, jobs),
    "GET /api/cloud/local-agent/jobs/laj-teams_auth_check": (route) => route.fulfill({
      json: { status: "succeeded", result: { authenticated: jobs.some((job) => job.operation === "teams_auth") } },
    }),
  });

  await page.goto(appPath("sources/new/teams"));
  const panel = page.getByRole("region", { name: "Teams session" });
  await expect(panel.getByRole("radio", { name: "Desktop" })).toBeChecked();
  await expect(panel.getByRole("button", { name: "Connect" })).toBeVisible();
  await panel.getByRole("radio", { name: "Laptop" }).click();
  await expect(panel.getByRole("status")).toContainText("apive browser enable");
  await expect(panel.getByRole("button", { name: "Connect" })).toHaveCount(0);
  await panel.getByRole("radio", { name: "Desktop" }).click();
  await panel.getByRole("button", { name: "Connect" }).click();
  await expect(panel.getByText("Teams session active")).toBeVisible();
  expect(jobs.map(({ operation, device_id }) => [operation, device_id])).toEqual([
    ["teams_auth_check", "dev-2"], ["teams_auth_check", "dev-1"], ["teams_auth", "dev-2"], ["teams_auth_check", "dev-2"],
  ]);
});
