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
    [["Bugs"], 0, "Bugs uses it too.", ["Replace the token for both sources", "Use a separate token for this source"]],
    [[], 1, "1 other source uses it too.", ["Replace the token for both sources", "Use a separate token for this source"]],
    [["Bugs", "Epics"], 0, "Bugs and Epics use it too.", ["Replace the token for all 3 sources", "Use a separate token for this source"]],
    [["Bugs", "Epics"], 2, "Bugs, Epics and 2 other sources use it too.", ["Replace the token for all 5 sources", "Use a separate token for this source"]],
  ])("a site's token shared with %j and %i more names them and labels each change", (names, others, sentence, labels) => {
    const step = deviceTokenStep(device(site(names, others)), "ready", "Jira", "MacBook");

    expect(step.summary).toBe(`MacBook signs in to jira.example.com:8443 with the Jira token it holds for that site. ${sentence}`);
    expect(step.changes.map((change) => change.label)).toEqual(labels);
    expect(step.entry).toBeNull();
  });

  test("a source that needs a token opens the fields for the site's token, with a token of its own beside them", () => {
    expect(deviceTokenStep(device(null), "needs_credential", "Jira", "MacBook")).toMatchObject({
      title: "Sign in required",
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
