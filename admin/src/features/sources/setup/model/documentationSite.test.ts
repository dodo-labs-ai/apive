import { expect, test } from "vitest";
import { canonicalPageUrl, siteCheckRefusal, valuesFromSite, type SiteCheckAnswer } from "./documentationSite";

const ROOT = "https://docs.example.com/handbook/";

function answer(overrides: Partial<SiteCheckAnswer>): SiteCheckAnswer {
  return { outcome: "opens", site_url: ROOT, sitemap_url: null, repo_url: null, status: 200, ...overrides };
}

test("a pasted root keeps the whole site, and a found sitemap makes it authoritative", () => {
  expect(valuesFromSite(answer({ sitemap_url: `${ROOT}sitemap.xml` }), "https://Docs.example.com/handbook")).toEqual({
    base_url: ROOT,
    sitemap_authoritative: true,
  });
});

test("a pasted page becomes the one selected page under the site's root", () => {
  expect(valuesFromSite(answer({}), " https://docs.example.com/handbook/guides/deploy/ ")).toEqual({
    base_url: ROOT,
    page_scope: "selected_pages",
    page_urls: ["https://docs.example.com/handbook/guides/deploy/"],
  });
});

test("an answer other than opens fills nothing", () => {
  expect(valuesFromSite(answer({ outcome: "github_sign_in", site_url: null }), ROOT)).toEqual({});
});

test("each answer that stops step 1 says why, and only a GitHub sign-in offers the repository", () => {
  expect(siteCheckRefusal(answer({}), false)).toBeNull();
  expect(siteCheckRefusal(answer({ outcome: "github_sign_in" }), false)).toMatchObject({ tone: "warn", usesRepository: true });
  expect(siteCheckRefusal(answer({ outcome: "sign_in", status: 401 }), false)).toMatchObject({ tone: "danger", usesRepository: false });
  expect(siteCheckRefusal(answer({ outcome: "unreachable", status: null }), true)).toEqual({
    tone: "danger",
    title: "The site did not answer",
    message: "Check the URL, or choose a computer that can reach the site.",
    usesRepository: false,
  });
});

test("a page URL compares as the server identifies the page", () => {
  expect(canonicalPageUrl("https://Docs.Example.com//handbook/guide?x=1#top")).toBe("https://docs.example.com/handbook/guide/");
  expect(canonicalPageUrl("https://docs.example.com/handbook/index.html")).toBe("https://docs.example.com/handbook/");
});
