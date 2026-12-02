import { describe, expect, test } from "vitest";
import type { Source, SourceExecutionDevice } from "../../model/types";
import { chosenTokenPlace, deviceTokenStep, reportedTokenPlace, tokenEntryLine, tokenScopes } from "./deviceToken";

function device(token: SourceExecutionDevice["token"], site: string | null = "https://jira.example.com:8443"): SourceExecutionDevice {
  return {
    id: "dev-1",
    name: "MacBook",
    state: "online",
    installed_version: "0.2.0",
    required_version: "0.2.0",
    credential: "secret",
    credential_site: site,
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
    const step = deviceTokenStep(device(site(names, others)), "ready", "Jira", "MacBook");

    expect(step).toMatchObject({ title: "Token accepted by jira.example.com:8443", settled: true });
    expect(step.summary).toBe(`MacBook keeps one Jira token for jira.example.com:8443. ${sentence}`);
    expect(step.change).toEqual({ label: "Replace token", scope: "site" });
    expect(step.entry).toBeNull();
  });

  test("a source that needs a token opens the fields for the site's token, or its own without a site", () => {
    expect(deviceTokenStep(device(null), "needs_credential", "Jira", "MacBook")).toMatchObject({
      title: "Token required",
      tone: "warn",
      settled: false,
      entry: "site",
      change: null,
    });
    expect(deviceTokenStep(device(null, null), "needs_credential", "Notion", "MacBook")).toMatchObject({ entry: "source" });
  });

  test("a refused site token opens the fields for a token of the source's own; a pending one offers to replace it", () => {
    expect(deviceTokenStep(device(site([], 0, "refused")), "needs_credential", "Jira", "MacBook")).toMatchObject({
      summary: "jira.example.com:8443 did not accept MacBook's Jira token for this source.",
      entry: "source",
    });
    expect(deviceTokenStep(device(site([], 0, "pending")), "waiting", "Jira", "MacBook")).toMatchObject({
      title: "Checking the token",
      entry: null,
      change: { label: "Replace token", scope: "source" },
    });
  });

  test("a token this page saved stands until the device reports a change, with the change of a token of its scope only", () => {
    expect(deviceTokenStep(device(null), "needs_credential", "Jira", "MacBook", "site")).toEqual({
      title: "Token saved",
      tone: "ok",
      settled: true,
      summary: "jira.example.com:8443 accepted it. MacBook keeps it for every Jira source at jira.example.com:8443.",
      entry: null,
      change: null,
    });
    // A token of the Source's own, saved over the site's shared one: the site token's change would contradict it.
    expect(deviceTokenStep(device(site(["Bugs"], 0)), "ready", "Jira", "MacBook", "source")).toMatchObject({
      summary: "jira.example.com:8443 accepted it. MacBook keeps it for this source only.",
      change: null,
    });
    expect(deviceTokenStep(device(site(["Bugs"], 0)), "ready", "Jira", "MacBook", "site").change).toEqual({
      label: "Replace token",
      scope: "site",
    });
    expect(deviceTokenStep(device(null, null), "needs_credential", "Notion", "MacBook", "source").summary).toBe(
      "The provider accepted it. MacBook keeps it for this source only.",
    );
  });

  test("a source's own token the provider no longer accepts opens the fields for another", () => {
    const own = { scope: "source" as const, check: null, shared_with: [], other_sources: 0 };
    expect(deviceTokenStep(device(own), "needs_credential", "Jira", "MacBook")).toMatchObject({
      title: "Token not accepted",
      tone: "warn",
      summary: "jira.example.com:8443 did not accept the token MacBook keeps for this source.",
      entry: "source",
    });
    expect(deviceTokenStep(device(own), "ready", "Jira", "MacBook").change).toEqual({ label: "Replace token", scope: "source" });
  });

  test("a source that is not ready yet waits for its computer, whatever token it has", () => {
    expect(deviceTokenStep(device(site([], 0)), "waiting", "Jira", "MacBook")).toMatchObject({
      title: "Waiting for MacBook",
      tone: "idle",
      settled: false,
    });
    expect(deviceTokenStep(device(null), "ready", "Jira", "MacBook")).toMatchObject({ title: "No token needed", settled: true });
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
  test("says where the token is kept and what storing it changes for other sources, leaving the scope to the choice", () => {
    const line = (token: SourceExecutionDevice["token"], scope: "site" | "source", at?: string | null) =>
      tokenEntryLine(reportedTokenPlace(device(token, at)), scope, "MacBook");
    expect(line(null, "site")).toBe("Kept on MacBook.");
    expect(line(site(["Bugs"], 0), "site")).toBe("Kept on MacBook. MacBook then checks it again with the other source that uses it.");
    expect(line(site(["Bugs"], 0), "source")).toBe("Kept on MacBook.");
    expect(line(site([], 0, "refused"), "source")).toBe(
      "Kept on MacBook. MacBook then deletes its token for jira.example.com:8443, which no other source uses.",
    );
    expect(line(null, "source", null)).toBe("Kept on MacBook for this source only.");
  });
});

describe("chosenTokenPlace", () => {
  const SITE = "https://jira.example.com:8443";
  function onDevice(id: string, token: SourceExecutionDevice["token"], at: string | null = SITE, type = "jira", deviceId = "dev-1"): Source {
    return { id, type, execution: { device: { ...device(token, at), id: deviceId } } } as unknown as Source;
  }

  test("before the source runs on the computer, counts the sources there that use the site's token", () => {
    const sources = [onDevice("s-bugs", site(["Epics"], 1))];

    expect(chosenTokenPlace(sources, "jira", "dev-1", "s-new", SITE)).toEqual({ site: SITE, usesSiteToken: false, othersOnSiteToken: 3 });
    expect(tokenEntryLine(chosenTokenPlace(sources, "jira", "dev-1", undefined, SITE), "site", "MacBook")).toBe(
      "Kept on MacBook. MacBook then checks it again with the other sources that use it.",
    );
    expect(tokenEntryLine(chosenTokenPlace(sources, "jira", "dev-1", undefined, SITE), "source", "MacBook")).toBe("Kept on MacBook.");
  });

  test("reads the site the server reports in the browser's form, as an internationalized host", () => {
    const sources = [onDevice("s-books", site([], 0), "https://bücher.example")];

    expect(chosenTokenPlace(sources, "jira", "dev-1", "s-new", "https://xn--bcher-kva.example").othersOnSiteToken).toBe(1);
  });

  test.each([
    ["another site", [onDevice("s-other", site([], 0), "https://jira.other.test")]],
    ["another type", [onDevice("s-wiki", site([], 0), SITE, "confluence")]],
    ["another computer", [onDevice("s-far", site([], 0), SITE, "jira", "dev-2")]],
    ["the source's own token", [onDevice("s-own", { scope: "source", check: "accepted", shared_with: [], other_sources: 0 })]],
    ["the source itself", [onDevice("s-new", site([], 0))]],
  ])("finds no shared token on %s", (_case, sources) => {
    expect(chosenTokenPlace(sources, "jira", "dev-1", "s-new", SITE)).toEqual({ site: SITE, usesSiteToken: false, othersOnSiteToken: 0 });
  });

  test("names no site without one", () => {
    expect(chosenTokenPlace([onDevice("s-bugs", site([], 0))], "jira", "dev-1", undefined, null)).toEqual({
      site: null,
      usesSiteToken: false,
      othersOnSiteToken: 0,
    });
  });
});
