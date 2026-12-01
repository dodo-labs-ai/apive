import { describe, expect, test } from "vitest";
import type { SourceExecutionDevice } from "../../model/types";
import { deviceTokenStep, tokenEntryLine } from "./deviceToken";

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
    [[], 0, "No other source uses it.", ["Replace token"]],
    [["Bugs"], 0, "Bugs uses it too.", ["Replace the token for both sources", "Use a token for this source only"]],
    [[], 1, "1 other source uses it too.", ["Replace the token for both sources", "Use a token for this source only"]],
    [["Bugs", "Epics"], 0, "Bugs and Epics use it too.", ["Replace the token for all 3 sources", "Use a token for this source only"]],
    [["Bugs", "Epics"], 2, "Bugs, Epics and 2 other sources use it too.", ["Replace the token for all 5 sources", "Use a token for this source only"]],
  ])("a site's token shared with %j and %i more names them and labels each change", (names, others, sentence, labels) => {
    const step = deviceTokenStep(device(site(names, others)), "ready", "Jira", "MacBook");

    expect(step).toMatchObject({ title: "Token accepted by jira.example.com:8443", settled: true });
    expect(step.summary).toBe(`MacBook keeps one Jira token for jira.example.com:8443. ${sentence}`);
    expect(step.changes.map((change) => change.label)).toEqual(labels);
    expect(step.entry).toBeNull();
  });

  test("a source that needs a token opens the fields for the site's token, with a token of its own beside them", () => {
    expect(deviceTokenStep(device(null), "needs_credential", "Jira", "MacBook")).toMatchObject({
      title: "Token required",
      tone: "warn",
      settled: false,
      entry: { scope: "site", alternative: { scope: "source" } },
    });
    expect(deviceTokenStep(device(null, null), "needs_credential", "Notion", "MacBook")).toMatchObject({
      entry: { scope: "source", alternative: null },
    });
  });

  test("a refused site token opens the fields for a token of the source's own; a pending one offers it", () => {
    expect(deviceTokenStep(device(site([], 0, "refused")), "needs_credential", "Jira", "MacBook")).toMatchObject({
      summary: "jira.example.com:8443 did not accept MacBook's Jira token for this source.",
      entry: { scope: "source", alternative: { scope: "site" } },
    });
    expect(deviceTokenStep(device(site([], 0, "pending")), "waiting", "Jira", "MacBook")).toMatchObject({
      title: "Checking the token",
      entry: null,
      changes: [{ scope: "source" }],
    });
  });
  test("a token this page saved stands until the device reports a change, with the changes of a token of its scope only", () => {
    expect(deviceTokenStep(device(null), "needs_credential", "Jira", "MacBook", "site")).toEqual({
      title: "Token saved",
      tone: "ok",
      settled: true,
      summary: "jira.example.com:8443 accepted it. MacBook keeps it for every Jira source at jira.example.com:8443.",
      entry: null,
      changes: [],
    });
    // A token of the Source's own, saved over the site's shared one: the site token's changes would contradict it.
    expect(deviceTokenStep(device(site(["Bugs"], 0)), "ready", "Jira", "MacBook", "source")).toMatchObject({
      summary: "jira.example.com:8443 accepted it. MacBook keeps it for this source only.",
      changes: [],
    });
    expect(deviceTokenStep(device(site(["Bugs"], 0)), "ready", "Jira", "MacBook", "site").changes).toEqual([
      { label: "Replace the token for both sources", scope: "site" },
      { label: "Use a token for this source only", scope: "source" },
    ]);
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
      entry: { scope: "source", alternative: { scope: "site" } },
    });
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

describe("tokenEntryLine", () => {
  test("says where the token is kept, and what storing it changes for other sources", () => {
    expect(tokenEntryLine(device(null), "site", "Jira", "MacBook")).toBe("Kept on MacBook for every Jira source at jira.example.com:8443.");
    expect(tokenEntryLine(device(site(["Bugs"], 0)), "site", "Jira", "MacBook")).toBe(
      "Kept on MacBook for every Jira source at jira.example.com:8443. MacBook then checks it again with the other source that uses it.",
    );
    expect(tokenEntryLine(device(site(["Bugs"], 0)), "source", "Jira", "MacBook")).toBe("Kept on MacBook for this source only.");
    expect(tokenEntryLine(device(site([], 0, "refused")), "source", "Jira", "MacBook")).toBe(
      "Kept on MacBook for this source only. MacBook then deletes its token for jira.example.com:8443, which no other source uses.",
    );
  });
});
