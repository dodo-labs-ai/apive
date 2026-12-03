import type { components } from "@/api";
import type { ConfigValues } from "./configForm";

/**
 * A documentation website's site check, as setup reads it (Documentation
 * website source §2 and §3).
 *
 * The check requests the URL the person pasted, without credentials, from
 * where the Source will run, and answers one outcome:
 *
 * - `opens`: the site is read as a documentation website. The first such
 *   answer replaces Site URL with the site's root and carries the pasted URL
 *   into the scope: a page other than the root becomes the one selected page,
 *   and a sitemap the check found makes the sitemap authoritative. A later
 *   answer only says whether the edited Site URL opens.
 * - `github_sign_in`: a GitHub Pages site that needs a GitHub sign-in, read as
 *   a GitHub repository instead.
 * - `sign_in`: another sign-in, which a documentation website cannot use.
 * - `unreachable`: no answer, or another status.
 */

export const DOCUMENTATION_WEBSITE = "documentation_website";

export type SiteCheckAnswer = components["schemas"]["DocumentationSiteCheckResponse"];
export type SiteCheckOutcome = SiteCheckAnswer["outcome"];

/** What setup shows for an answer other than `opens`: a notice at Site URL, and whether it offers Use the repository. */
export interface SiteCheckRefusal {
  tone: "warn" | "danger";
  title: string;
  message: string;
  usesRepository: boolean;
}

/** The notice at Site URL for an answer that stops step 1; null for `opens`. */
export function siteCheckRefusal(answer: SiteCheckAnswer, onComputer: boolean): SiteCheckRefusal | null {
  switch (answer.outcome) {
    case "opens":
      return null;
    case "github_sign_in":
      return {
        tone: "warn",
        title: "This site needs a GitHub sign-in",
        message: "MemForge reads it from its repository.",
        usesRepository: true,
      };
    case "sign_in":
      return {
        tone: "danger",
        title: "This site needs a sign-in",
        message: "MemForge cannot use a sign-in for a website. Enter the URL of a site that opens without one.",
        usesRepository: false,
      };
    case "unreachable":
      return {
        tone: "danger",
        title: answer.status === null ? "The site did not answer" : `The site answered HTTP ${answer.status}`,
        message: onComputer
          ? "Check the URL, or choose a computer that can reach the site."
          : "Check the URL, or run this source on a computer that can reach the site.",
        usesRepository: false,
      };
  }
}

/** A page URL as the server identifies a page: lower-case host, no query or fragment, a folder's index.html as the folder, one trailing slash. */
export function canonicalPageUrl(url: string): string {
  try {
    const parsed = new URL(url.trim());
    const path = parsed.pathname
      .replace(/\/{2,}/g, "/")
      .replace(/\/index\.html?$/, "/")
      .replace(/\/+$/, "");
    return `${parsed.protocol}//${parsed.host.toLowerCase()}${path}/`;
  } catch {
    return url.trim();
  }
}

/**
 * The values the first `opens` answer fills from the pasted URL: Site URL becomes the site's root; a pasted page
 * other than the root becomes the selected page, which the person can widen to its section; and a sitemap the check
 * found makes the sitemap authoritative.
 */
export function valuesFromSite(answer: SiteCheckAnswer, pastedUrl: string): ConfigValues {
  if (answer.outcome !== "opens" || !answer.site_url) return {};
  const values: ConfigValues = { base_url: answer.site_url };
  if (canonicalPageUrl(pastedUrl) !== canonicalPageUrl(answer.site_url)) {
    values.page_scope = "selected_pages";
    values.page_urls = [pastedUrl.trim()];
  }
  if (answer.sitemap_url) values.sitemap_authoritative = true;
  return values;
}
