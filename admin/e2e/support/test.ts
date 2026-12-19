import { test as base } from "@playwright/test";
import { CLOUD_CAPABILITY, OSS_CAPABILITY } from "../../src/test/capabilities";

export { expect, type Page, type Route } from "@playwright/test";

/** The capability request lives outside the /api routes stubbed by each scenario. */
export const test = base.extend<{ edition: "oss" | "cloud" }>({
  edition: ["oss", { option: true }],
  page: async ({ page, edition }, provide) => {
    const capability = edition === "oss" ? OSS_CAPABILITY : CLOUD_CAPABILITY;
    await page.route("**/.well-known/apive", (route) => route.fulfill({ json: capability }));
    await provide(page);
  },
});
