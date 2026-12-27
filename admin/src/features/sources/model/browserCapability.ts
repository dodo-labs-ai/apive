import type { components } from "@/api/schema.gen";
import { BROWSER_ENABLE_COMMAND } from "./deviceCommands";
import type { Source } from "./types";

type Device = components["schemas"]["LocalAgentDeviceStatus"];
type Browser = Device["browser"];
type Provider = "teams" | "jira";
export type BrowserRequirement = "browser_support_required" | "chrome_required";

export function browserFailureRequirement(code: string | null | undefined): BrowserRequirement | null {
  if (code === "browser_extra_missing") return "browser_support_required";
  if (code === "chrome_not_found" || code === "chrome_path_invalid") return "chrome_required";
  return null;
}

/** System cookies are an independent Jira capture path. Teams always needs Playwright and Chrome. */
export function browserRequirement(browser: Browser, provider: Provider): BrowserRequirement | null {
  if (!browser || (provider === "jira" && browser.cookie_reader)) return null;
  if (!browser.playwright) return "browser_support_required";
  return browser.chrome === "available" ? null : "chrome_required";
}

export function browserRemedy(reason: BrowserRequirement, chrome?: NonNullable<Browser>["chrome"]) {
  if (reason === "browser_support_required") return `Run ${BROWSER_ENABLE_COMMAND} on this computer.`;
  return chrome === "invalid_path"
    ? "Correct APIVE_CHROME_PATH and run apive daemon install again."
    : "Install Google Chrome or set APIVE_CHROME_PATH and run apive daemon install again.";
}

/** Keep report order within each group. An older daemon may still have a working browser. */
export function preferredComputer(devices: readonly Device[], provider: Provider) {
  const online = devices.filter((device) => device.status === "online");
  return online.find((device) => device.browser && !browserRequirement(device.browser, provider))
    ?? online.find((device) => !device.browser)
    ?? (provider === "teams" ? online[0] : undefined);
}

export function sourceBrowserRequirement(source: Source): BrowserRequirement | null {
  const device = source.execution?.device;
  if (!device && !source.execution?.browser) return null;
  if (!source.ownership.viewer_is_execution_owner) return null;
  if (device?.credential === "browser_session") return browserRequirement(device.browser, "jira");
  const summary = source.execution?.browser;
  if (source.type !== "teams" || !summary?.online || summary.capable || summary.unknown) return null;
  if (summary.missing_playwright) return "browser_support_required";
  return summary.missing_chrome ? "chrome_required" : null;
}
