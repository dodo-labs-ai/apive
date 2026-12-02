import { describe, expect, it } from "vitest";
import { credentialSite } from "./credentialSite";

describe("credentialSite", () => {
  it.each([
    ["HTTPS://Jira.Example.TEST:443/browse", "https://jira.example.test"],
    ["http://jira.example.test:80/", "http://jira.example.test"],
    ["http://jira.example.test:8080/", "http://jira.example.test:8080"],
    ["https://[::1]:8443/jira", "https://[::1]:8443"],
    ["  https://github.com/acme/docs  ", "https://github.com"],
  ])("names %s's lower-case origin without a default port", (value, site) => {
    expect(credentialSite(value)).toBe(site);
  });

  it.each([["ftp://jira.example.test/"], ["not a url"], ["jira.example.test"], [""], [null], [undefined]])(
    "names no site for %s",
    (value) => {
      expect(credentialSite(value)).toBeNull();
    },
  );
});
