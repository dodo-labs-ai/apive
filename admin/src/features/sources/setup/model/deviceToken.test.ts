import { describe, expect, test } from "vitest";
import type { SourceExecutionDevice } from "../../model/types";
import { chosenTokenPlace, chosenTokenStep, deviceTokenStep, reportedTokenPlace, tokenEntryLine, tokenScopes } from "./deviceToken";
import type { ChooserDevice } from "./sourceExecutor";

const JIRA = "https://jira.example.com:8443";

function device(token: SourceExecutionDevice["token"]): SourceExecutionDevice {
  return {
    id: "dev-1",
    name: "MacBook",
    state: "online",
    installed_version: "0.2.0",
    required_version: "0.2.0",
    credential: "secret",
    token,
    not_ready: [],
  };
}

function site(names: string[], others: number, check: "accepted" | "refused" | "pending" = "accepted"): SourceExecutionDevice["token"] {
  return { scope: "site", check, shared_with: names.map((name, index) => ({ id: `s${index}`, name })), other_sources: others };
}

describe("deviceTokenStep", () => {
  test.each([
    [[], 0, "No other source uses it."],
    [["Bugs"], 0, "Bugs uses it too."],
    [[], 1, "1 other source uses it too."],
    [["Bugs", "Epics"], 0, "Bugs and Epics use it too."],
    [["Bugs", "Epics"], 2, "Bugs, Epics and 2 other sources use it too."],
  ])("a site's token shared with %j and %i more names them, and replacing it starts with the site's scope", (names, others, sentence) => {
    const step = deviceTokenStep(device(site(names, others)), JIRA, "ready", "Jira", "MacBook");

    expect(step).toMatchObject({ title: "Token accepted by jira.example.com:8443", settled: true });
    expect(step.summary).toBe(`MacBook keeps one Jira token for jira.example.com:8443. ${sentence}`);
    expect(step.change).toEqual({ label: "Replace token", scope: "site" });
    expect(step.entry).toBeNull();
  });

  test("a source that needs a token opens the fields for the site's token, or its own without a site", () => {
    expect(deviceTokenStep(device(null), JIRA, "needs_credential", "Jira", "MacBook")).toMatchObject({
      title: "Token required",
      tone: "warn",
      settled: false,
      entry: "site",
      change: null,
    });
    expect(deviceTokenStep(device(null), null, "needs_credential", "Notion", "MacBook")).toMatchObject({ entry: "source" });
  });

  test("a refused site token opens the fields for a token of the source's own; a pending one offers to replace it", () => {
    expect(deviceTokenStep(device(site([], 0, "refused")), JIRA, "needs_credential", "Jira", "MacBook")).toMatchObject({
      summary: "jira.example.com:8443 did not accept MacBook's Jira token for this source.",
      entry: "source",
    });
    expect(deviceTokenStep(device(site([], 0, "pending")), JIRA, "waiting", "Jira", "MacBook")).toMatchObject({
      title: "Checking the token",
      entry: null,
      change: { label: "Replace token", scope: "source" },
    });
  });

  test("a token this page saved stands until the device reports a change, with the change of a token of its scope only", () => {
    expect(deviceTokenStep(device(null), JIRA, "needs_credential", "Jira", "MacBook", "site")).toEqual({
      title: "Token saved",
      tone: "ok",
      settled: true,
      summary: "jira.example.com:8443 accepted it. MacBook keeps it for every Jira source at jira.example.com:8443.",
      entry: null,
      change: null,
    });
    // A token of the Source's own, saved over the site's shared one: the site token's change would contradict it.
    expect(deviceTokenStep(device(site(["Bugs"], 0)), JIRA, "ready", "Jira", "MacBook", "source")).toMatchObject({
      summary: "jira.example.com:8443 accepted it. MacBook keeps it for this source only.",
      change: null,
    });
    expect(deviceTokenStep(device(site(["Bugs"], 0)), JIRA, "ready", "Jira", "MacBook", "site").change).toEqual({
      label: "Replace token",
      scope: "site",
    });
    expect(deviceTokenStep(device(null), null, "needs_credential", "Notion", "MacBook", "source").summary).toBe(
      "The provider accepted it. MacBook keeps it for this source only.",
    );
  });

  test("a source's own token the provider no longer accepts opens the fields for another", () => {
    const own = { scope: "source" as const, check: null, shared_with: [], other_sources: 0 };
    expect(deviceTokenStep(device(own), JIRA, "needs_credential", "Jira", "MacBook")).toMatchObject({
      title: "Token not accepted",
      tone: "warn",
      summary: "jira.example.com:8443 did not accept the token MacBook keeps for this source.",
      entry: "source",
    });
    expect(deviceTokenStep(device(own), JIRA, "ready", "Jira", "MacBook").change).toEqual({ label: "Replace token", scope: "source" });
  });

  test.each([
    [404, "It answered 404: the token cannot see what this source reads. Give the token's account access to it and, for an organization with single sign-on, authorize the token for it: MacBook checks the token again by itself and uses it once it can."],
    [403, "It answered 403: the token is not allowed to read this source. Check the token's scopes and, for an organization with single sign-on, its authorization: MacBook checks the token again by itself."],
    [401, "It answered 401: the token is not valid, or it expired."],
  ])("a refusal the computer reports with %i says what the answer means", (status, meaning) => {
    const refused = { ...site([], 0, "refused")!, refused_status: status };
    const step = deviceTokenStep(device(refused), JIRA, "needs_credential", "Jira", "MacBook");
    expect(step.summary.startsWith("jira.example.com:8443 did not accept MacBook's Jira token for this source. ")).toBe(true);
    expect(step.summary).toContain(meaning);
    const own = { scope: "source" as const, check: null, refused_status: status, shared_with: [], other_sources: 0 };
    expect(deviceTokenStep(device(own), JIRA, "needs_credential", "Jira", "MacBook").summary).toContain(meaning);
  });

  test("a source that is not ready yet waits for its computer, whatever token it has", () => {
    expect(deviceTokenStep(device(site([], 0)), JIRA, "waiting", "Jira", "MacBook")).toMatchObject({
      title: "Waiting for MacBook",
      tone: "idle",
      settled: false,
    });
    expect(deviceTokenStep(device(null), JIRA, "ready", "Jira", "MacBook")).toMatchObject({ title: "No token needed", settled: true });
  });
});

describe("tokenScopes", () => {
  test("offers the site's token and the source's own, or nothing to choose without a site", () => {
    expect(tokenScopes("https://jira.example.com:8443", "Jira")).toEqual([
      { scope: "site", label: "Every Jira source at jira.example.com:8443" },
      { scope: "source", label: "This source only" },
    ]);
    expect(tokenScopes(null, "Notion")).toEqual([]);
  });
});

describe("tokenEntryLine", () => {
  test("says where the token is kept and what storing it changes for other sources", () => {
    const line = (token: SourceExecutionDevice["token"], scope: "site" | "source", at: string | null = JIRA) =>
      tokenEntryLine(reportedTokenPlace(device(token), at), scope, "MacBook", "Jira");
    expect(line(null, "site")).toBe("Kept on MacBook. Other Jira sources at jira.example.com:8443 on MacBook use it too.");
    expect(line(site(["Bugs"], 0), "site")).toBe(
      "Replaces the token MacBook keeps for jira.example.com:8443, which 1 other source uses. MacBook then checks it again with that source.",
    );
    expect(line(site([], 0), "site")).toBe("Replaces the token MacBook keeps for jira.example.com:8443, which no other source uses.");
    expect(line(site(["Bugs"], 0), "source")).toBe("Kept on MacBook for this source only.");
    expect(line(site([], 0, "refused"), "source")).toBe(
      "Kept on MacBook for this source only. MacBook then deletes its token for jira.example.com:8443, which no other source uses.",
    );
    expect(line(null, "source", null)).toBe("Kept on MacBook for this source only.");
  });

  test("for a source on its own token, storing it for the site replaces the token the other sources there use", () => {
    const own = { scope: "source" as const, check: null, shared_with: [{ id: "s0", name: "Bugs" }], other_sources: 1 };
    expect(tokenEntryLine(reportedTokenPlace(device(own), JIRA), "site", "MacBook", "Jira")).toBe(
      "Replaces the token MacBook keeps for jira.example.com:8443, which 2 other sources use. MacBook then checks it again with those sources.",
    );
    expect(tokenEntryLine(reportedTokenPlace(device(own), JIRA), "source", "MacBook", "Jira")).toBe("Kept on MacBook for this source only.");
  });
});

describe("chosenTokenPlace and chosenTokenStep", () => {
  const SITE = "https://jira.example.com:8443";
  function computer(siteTokens: ChooserDevice["siteTokens"]): ChooserDevice {
    return { id: "dev-1", name: "MacBook", version: "0.2.0", state: "online", siteTokens };
  }

  test("a computer that keeps the site's token: the source uses it once saved, with the fields closed", () => {
    const place = chosenTokenPlace(computer([{ origin: SITE, sources: 3 }]), SITE, true);

    expect(place).toEqual({ site: SITE, siteToCome: false, usesSiteToken: false, othersOnSiteToken: 3 });
    expect(chosenTokenStep(place, "Jira", "MacBook")).toEqual({
      title: "Uses MacBook's token",
      tone: "ok",
      settled: true,
      summary:
        "MacBook keeps one Jira token for jira.example.com:8443, which 3 sources use. This source uses it too once saved, and MacBook checks it then.",
      entry: null,
      change: { label: "Replace token", scope: "site" },
    });
    expect(tokenEntryLine(place, "site", "MacBook", "Jira")).toBe(
      "Replaces the token MacBook keeps for jira.example.com:8443, which 3 other sources use. MacBook then checks it again with those sources.",
    );
    expect(tokenEntryLine(place, "source", "MacBook", "Jira")).toBe("Kept on MacBook for this source only.");
  });

  test("finds the kept token by the origin the server names, as it names it", () => {
    expect(chosenTokenPlace(computer([{ origin: SITE, sources: 1 }]), SITE, true).othersOnSiteToken).toBe(1);
    expect(chosenTokenPlace(computer([{ origin: "https://jira.example.com", sources: 1 }]), SITE, true).othersOnSiteToken).toBe(0);
  });

  test.each([
    ["another site", [{ origin: "https://jira.other.test", sources: 2 }]],
    ["no site token", []],
  ])("a computer with %s keeps the fields open", (_case, siteTokens) => {
    const place = chosenTokenPlace(computer(siteTokens), SITE, true);
    expect(place).toEqual({ site: SITE, siteToCome: false, usesSiteToken: false, othersOnSiteToken: 0 });
    expect(chosenTokenStep(place, "Jira", "MacBook")).toBeNull();
    expect(tokenEntryLine(place, "site", "MacBook", "Jira")).toBe("Kept on MacBook. Other Jira sources at jira.example.com:8443 on MacBook use it too.");
  });

  test("names no site without one", () => {
    const place = chosenTokenPlace(computer([{ origin: SITE, sources: 1 }]), null, false);
    expect(place).toEqual({ site: null, siteToCome: false, usesSiteToken: false, othersOnSiteToken: 0 });
    expect(chosenTokenStep(place, "Notion", "MacBook")).toBeNull();
    expect(tokenEntryLine(place, "source", "MacBook", "Notion")).toBe("Kept on MacBook for this source only.");
  });

  test("a type that keeps tokens per site, before the configuration names its site, says Use it for comes with it", () => {
    const place = chosenTokenPlace(computer([{ origin: SITE, sources: 1 }]), null, true);
    expect(place).toEqual({ site: null, siteToCome: true, usesSiteToken: false, othersOnSiteToken: 0 });
    expect(chosenTokenStep(place, "GitHub Repository", "MacBook")).toBeNull();
    expect(tokenScopes(place.site, "GitHub Repository")).toEqual([]);
    expect(tokenEntryLine(place, "source", "MacBook", "GitHub Repository")).toBe(
      "Kept on MacBook. Once this source's settings name its site, you can choose which sources use it.",
    );
  });
});
