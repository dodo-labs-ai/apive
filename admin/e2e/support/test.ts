import { expect, test as base } from "@playwright/test";
import { makeModelSettings } from "../../src/test/modelSettingsFixtures";
import { localSyncStatus } from "./localSync";
import { CLOUD_CAPABILITY, OSS_CAPABILITY } from "../../src/test/capabilities";

export { expect, type Page, type Route } from "@playwright/test";

/** The capability request lives outside the /api routes stubbed by each scenario. */
export const test = base.extend<{ edition: "oss" | "cloud" }>({
  edition: ["oss", { option: true }],
  page: async ({ page, edition }, provide) => {
    const capability = edition === "oss" ? OSS_CAPABILITY : CLOUD_CAPABILITY;
    await page.route("**/.well-known/apive", (route) => route.fulfill({ json: capability }));
    const unmatched: string[] = [];
    // Test-specific routes take precedence. An unhandled API call is a test failure
    // even when the page recovers from the rejected request.
    await page.route("**/api/**", async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (request.method() === "GET") {
        if (path === "/api/v1/model-settings") return route.fulfill({ json: makeModelSettings() });
        if (path === "/api/cloud/local-agent/status") return route.fulfill({ json: localSyncStatus(false) });
        if (edition === "oss" && path === "/api/v1/update-status") {
          return route.fulfill({
            json: {
              enabled: true,
              package: "apive",
              current_version: "0.6.0",
              latest_version: "0.6.0",
              channel: "stable",
              update_available: false,
              install_kind: "uv_tool",
              update_command: null,
              release_notes_url: null,
              checked_at: null,
            },
          });
        }
        if (edition === "cloud" && path === "/api/v1/memory-reviews") {
          return route.fulfill({ json: { data: [], total: 0, limit: 1, offset: 0 } });
        }
      }
      unmatched.push(`${request.method()} ${path}`);
      await route.fulfill({ status: 404, json: { detail: "Not stubbed" } });
    });
    await provide(page);
    expect(unmatched).toEqual([]);
  },
});
