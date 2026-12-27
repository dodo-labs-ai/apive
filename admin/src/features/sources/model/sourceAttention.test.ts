import { describe, expect, test } from "vitest";
import { makeFailedItem, makeLocalAgentJob, makeSource } from "@/test/sourceFixtures";
import { OVERDUE_GRACE_MS, sourceAttention, sourceAttentionTone } from "./sourceAttention";
import { selectSourceSyncActivity, sourceSyncActivityFromStatus } from "./sourceSyncActivity";

const NOW = new Date("2026-09-29T12:00:00Z");

describe("sourceAttention", () => {
  test("a healthy source needs nothing", () => {
    const source = makeSource();
    expect(sourceAttention({ source, readiness: null, activity: sourceSyncActivityFromStatus(source.sync!), now: NOW })).toBeNull();
  });

  test("a paused source needs nothing, even when it failed", () => {
    const source = makeSource({ status: "paused" });
    expect(sourceAttention({ source, readiness: "sign_in_required", activity: { state: "failed" }, now: NOW })).toBeNull();
  });

  test("readiness problems come before sync failures", () => {
    const attention = sourceAttention({ source: makeSource(), readiness: "local_sync_unavailable", activity: { state: "failed" }, now: NOW });
    expect(attention?.reason).toBe("local_sync_unavailable");
    expect(attention?.action).toBe("view_details");
  });

  test.each([
    ["12000", "GitHub Repository discovery matched 12000 files, exceeding max_files=5000"],
    // A count read from a truncated repository tree is a lower bound.
    ["at least 5001", "GitHub Repository discovery matched at least 5001 files, exceeding max_files=5000"],
  ])("an exceeded file limit of %s files asks to narrow the scope", (count, message) => {
    const attention = sourceAttention({
      source: makeSource({ type: "github_repo" }),
      readiness: null,
      activity: { state: "failed", error: { message } },
      now: NOW,
    });
    expect(attention).toMatchObject({ reason: "file_limit_exceeded", action: "configure_scope" });
    expect(attention?.detail).toContain(`Last sync matched ${count} files, exceeding its configured limit of 5000`);
  });

  test.each([
    [true, { title: "Update local sync", action: "update_device", actionLabel: "Update" }],
    [false, { title: "Waiting for user-2 to update local sync", action: null, actionLabel: null }],
  ])("a source waiting for its device update, seen by its execution owner: %s", (viewerOwns, expected) => {
    const source = makeSource({
      ownership: { ...makeSource().ownership, execution_owner_user_id: "user-2", viewer_is_execution_owner: viewerOwns },
    });
    const attention = sourceAttention({ source, readiness: "update_local_sync", activity: { state: "failed" }, now: NOW });
    expect(attention).toMatchObject({ reason: "update_local_sync", ...expected });
    expect(sourceAttentionTone("update_local_sync")).toBe("warn");
  });

  test.each([
    ["sign_in_required", "secret", true, "Enter token"],
    ["account_mismatch", "secret", true, "Enter token"],
    ["sign_in_required", "secret", false, "Sign in"],
    ["sign_in_required", "browser_session", true, "Sign in"],
    ["account_mismatch", "browser_session", true, "Sign in again"],
  ] as const)("a device Source's %s fix, for a %s credential and an owner viewer %s, reads %s", (readiness, credential, viewerOwns, actionLabel) => {
    const device = {
      id: "dev-1",
      name: "Alex's MacBook",
      state: "online" as const,
      not_ready: [],
      installed_version: "0.2.0b7",
      required_version: "0.2.0b7",
      credential,
      token: null,
    };
    const source = makeSource({
      execution: { kind: "local_agent", operation: "document_acquisition", credential_site: null, device },
      ownership: { ...makeSource().ownership, viewer_is_execution_owner: viewerOwns },
    });
    expect(sourceAttention({ source, readiness, activity: undefined, now: NOW })).toMatchObject({ action: "sign_in", actionLabel });
  });

  const refusedToken = { scope: "site" as const, check: "refused" as const, other_sources: 0, shared_with: [] };
  const ownToken = { scope: "source" as const, check: null, other_sources: 0, shared_with: [] };

  test.each([
    ["secret", null, { title: "Token required", detail: "Alex's MacBook holds no token this source can sync with." }],
    ["secret", refusedToken, { title: "Token not accepted", detail: "The site did not accept Alex's MacBook's token for this source." }],
    ["secret", ownToken, { title: "Token not accepted", detail: "The site did not accept Alex's MacBook's token for this source." }],
    ["browser_session", null, { title: "Sign-in required", detail: "Alex's MacBook holds no sign-in this source can sync with." }],
    [null, null, { title: "Sign-in required", detail: "The connection to this source expired. Sign in again to resume syncing." }],
  ] as const)("a missing %s credential, with token %o, names what the source needs", (credential, token, expected) => {
    const device = credential && {
      id: "dev-1",
      name: "Alex's MacBook",
      state: "online" as const,
      not_ready: [],
      installed_version: "0.2.0b7",
      required_version: "0.2.0b7",
      credential,
      token,
    };
    const source = device
      ? makeSource({ ownership: { ...makeSource().ownership, viewer_is_execution_owner: true }, execution: { kind: "local_agent", operation: "document_acquisition", credential_site: null, device } })
      : makeSource();
    expect(sourceAttention({ source, readiness: "sign_in_required", activity: undefined, now: NOW })).toMatchObject({
      reason: "sign_in_required",
      ...expected,
    });
  });

  test.each([
    [
      "This site needs a sign-in. Read it from its repository at https://github.example.test/acme/handbook.",
      { title: "This site needs a sign-in", detail: "Read it from its repository.", action: "use_repository", actionLabel: "Use the repository", repoUrl: "https://github.example.test/acme/handbook" },
    ],
    [
      // A privately published site's address names no repository.
      "This site needs a sign-in. Read it from its repository.",
      { title: "This site needs a sign-in", action: "use_repository", actionLabel: "Use the repository", repoUrl: "" },
    ],
    [
      "This site needs a sign-in, which Apive cannot use for a website.",
      { title: "This site needs a sign-in", detail: "Apive cannot use a sign-in for a website.", action: null, actionLabel: null },
    ],
  ])("a documentation website run that met a sign-in says so: %s", (message, expected) => {
    const attention = sourceAttention({
      source: makeSource({ type: "documentation_website" }),
      readiness: null,
      activity: { state: "failed", error: { message } },
      now: NOW,
    });
    expect(attention).toMatchObject({ reason: "site_sign_in", ...expected });
  });

  test("other failures offer a retry", () => {
    const attention = sourceAttention({ source: makeSource(), readiness: null, activity: { state: "failed", error: { message: "boom" } }, now: NOW });
    expect(attention).toMatchObject({ reason: "sync_failed", action: "retry" });
  });

  test("failed items ask the user to look, and say that syncing retries them", () => {
    const source = makeSource({
      failed_items: { count: 3, retrying_after_upgrade: 0, items: [makeFailedItem()] },
    });
    const attention = sourceAttention({ source, readiness: null, activity: { state: "success" }, now: NOW });

    expect(attention).toMatchObject({
      reason: "partially_synced",
      title: "Some items failed (3)",
      detail: "3 items could not be synced. Syncing this source retries every failed item.",
      action: "view_details",
    });
  });

  test("failed items wait for the result of the sync that retries them", () => {
    const source = makeSource({
      failed_items: { count: 2, retrying_after_upgrade: 2, items: [makeFailedItem({ retrying_after_upgrade: true })] },
    });
    expect(sourceAttention({ source, readiness: null, activity: { state: "active" }, now: NOW })).toBeNull();
    expect(sourceAttention({ source, readiness: null, activity: { state: "queued" }, now: NOW })).toBeNull();
  });

  test("a partial sync with nothing left in the failure record needs nothing", () => {
    const source = makeSource({ failed_items: { count: 0, retrying_after_upgrade: 0, items: [] } });
    expect(sourceAttention({ source, readiness: null, activity: { state: "partial" }, now: NOW })).toBeNull();
  });

  test("a partial sync that names its own reason asks the user to configure the source", () => {
    const source = makeSource({ failed_items: { count: 0, retrying_after_upgrade: 0, items: [] } });
    const reason = "1 conversation could not be read: Release crew. Their memories are kept. "
      + "Restore access, or deselect a conversation that is no longer used.";
    const attention = sourceAttention({
      source, readiness: null, activity: { state: "partial", error: { message: reason } }, now: NOW,
    });

    expect(attention).toMatchObject({
      reason: "partially_synced", title: "Last sync was partial", detail: reason, action: "configure",
    });
  });

  test("a scheduled run later than the grace period is overdue", () => {
    const late = new Date(NOW.getTime() - OVERDUE_GRACE_MS - 1).toISOString();
    const onTime = new Date(NOW.getTime() - OVERDUE_GRACE_MS + 1).toISOString();
    const schedule = (next_run_at: string) => ({ enabled: true, interval_minutes: 60, next_run_at, updated_at: null });
    expect(sourceAttention({ source: makeSource({ sync_schedule: schedule(late) }), readiness: null, activity: undefined, now: NOW })?.reason).toBe("overdue");
    expect(sourceAttention({ source: makeSource({ sync_schedule: schedule(onTime) }), readiness: null, activity: undefined, now: NOW })).toBeNull();
    expect(
      sourceAttention({ source: makeSource({ sync_schedule: schedule(late) }), readiness: null, activity: { state: "active" }, now: NOW }),
    ).toBeNull();
  });

  test("leaving a source ungrouped needs no action", () => {
    expect(sourceAttention({ source: makeSource({ project_binding: null }), readiness: null, activity: undefined, now: NOW })).toBeNull();
  });
});

describe("browser prerequisites", () => {
  const owner = { ...makeSource().ownership, viewer_is_execution_owner: true, execution_owner_user_id: "local" };
  const browser = { online: 1, missing_chrome: 1, missing_playwright: 0, unknown: 0, capable: 0 };
  const execution = { kind: "local_agent" as const, operation: "teams_sync", credential_site: null, browser };
  const source = makeSource({ type: "teams", execution, ownership: owner, connection_status: null });

  test.each([
    ["browser_extra_missing", { online: 1, missing_chrome: 0, missing_playwright: 1, unknown: 0, capable: 0 }, "browser_support_required"],
    ["browser_extra_missing", { online: 1, missing_chrome: 0, missing_playwright: 0, unknown: 1, capable: 0 }, "browser_support_required"],
    ["chrome_not_found", browser, "chrome_required"],
    ["chrome_path_invalid", browser, "chrome_required"],
  ])("a failed Teams renewal with %s directs only its owner to Configure while prerequisite stays missing", (code, summary, reason) => {
    const current = makeSource({ type: "teams", execution: { ...execution, browser: summary }, ownership: owner, connection_status: null });
    const localJob = makeLocalAgentJob({
      status: "failed", attempt_count: 3, result: { error_type: code, error: "Repair." },
    });
    const activity = selectSourceSyncActivity({ localJob });
    const input = { source: current, readiness: "local_sync_ready" as const, activity };
    expect(sourceAttention(input)).toMatchObject({ reason, action: "configure", actionLabel: "Configure" });
    expect(sourceAttention({ ...input, readiness: "update_local_sync" })?.reason).toBe("update_local_sync");
    expect(sourceAttention({ ...input, source: { ...current, ownership: makeSource().ownership } })?.action).not.toBe("configure");
  });

  test("a repaired Teams device clears stale browser prerequisite warnings from an earlier failed sync", () => {
    const localJob = makeLocalAgentJob({
      status: "failed", attempt_count: 3, result: { error_type: "browser_extra_missing", error: "Run apive browser enable." },
    });
    const activity = selectSourceSyncActivity({ localJob });
    // After `apive browser enable`, a fresh heartbeat reports capable: 1 -> stale warning clears to sign_in_required.
    const repaired = makeSource({
      type: "teams",
      execution: { ...execution, browser: { online: 1, capable: 1, missing_playwright: 0, missing_chrome: 0, unknown: 0 } },
      ownership: owner,
      connection_status: null,
    });
    expect(sourceAttention({ source: repaired, readiness: "local_sync_ready", activity })).toMatchObject({
      reason: "sign_in_required",
      action: "sign_in",
      actionLabel: "Sign in",
    });
    // Once Teams authentication succeeds after that failure, Sign in is superseded by Retry.
    expect(
      sourceAttention({ source: repaired, readiness: "local_sync_ready", activity, teamsAuthenticatedAfterFailure: true }),
    ).toMatchObject({
      reason: "sync_failed",
      action: "retry",
      actionLabel: "Retry",
    });
    // If Playwright is now installed but Chrome is missing, show the current chrome_required remedy instead of stale browser_support_required.
    expect(sourceAttention({ source, readiness: "local_sync_ready", activity })).toMatchObject({
      reason: "chrome_required",
      action: "configure",
      actionLabel: "Configure",
    });
  });

  test.each([
    ["local_sync_unavailable", "local_sync_unavailable"],
    ["update_local_sync", "update_local_sync"],
    ["configuration_required", "configuration_required"],
    ["account_mismatch", "account_mismatch"],
    ["sign_in_required", "chrome_required"],
    ["local_sync_ready", "sync_failed"],
  ] as const)("%s against a failed sync gives %s", (readiness, reason) => {
    expect(sourceAttention({ source, readiness, activity: { state: "failed" } })?.reason).toBe(reason);
  });

  test("the owner's Teams summary warns about renewal without claiming session validity", () => {
    const input = { source, readiness: "local_sync_ready" as const, activity: { state: "success" as const } };
    expect(sourceAttention(input)).toMatchObject({ reason: "chrome_required", action: "configure", actionLabel: "Configure" });
    expect(sourceAttention({ ...input, source: { ...source, status: "paused" } })).toBeNull();
    expect(sourceAttention({ ...input, source: { ...source, ownership: makeSource().ownership } })).toBeNull();
    for (const other of [{ unknown: 1 }, { capable: 1 }]) {
      expect(sourceAttention({ ...input, source: { ...source, execution: { ...execution, browser: { ...browser, online: 2, ...other } } } })).toBeNull();
    }
    expect(sourceAttentionTone("chrome_required")).toBe("warn");
    expect(sourceAttentionTone("browser_support_required")).toBe("warn");
  });

  test("an expired Teams session needs sign-in unless no reported device can renew", () => {
    const activity = { state: "failed" as const, error: { message: "Teams session expired. Connect Teams from the source wizard." } };
    const input = { source, readiness: "local_sync_ready" as const, activity };
    expect(sourceAttention(input)).toMatchObject({ reason: "chrome_required", title: "Google Chrome required for sign-in" });
    expect(sourceAttention({ ...input, source: { ...source, execution: { ...execution, browser: null } } })).toMatchObject({ reason: "sign_in_required" });
  });

  test.each([
    [false, false, "browser_support_required"],
    [true, false, "chrome_required"],
    [false, true, "sign_in_required"],
  ] as const)("Jira Playwright %s and cookie reader %s", (playwright, cookie_reader, reason) => {
    const device = {
      id: "device", name: "Private laptop", state: "online" as const, not_ready: [], token: null,
      installed_version: "0.8.0", required_version: "0.8.0", credential: "browser_session" as const,
      browser: { playwright, cookie_reader, chrome: "not_found" as const },
    };
    const jira = makeSource({ type: "jira", ownership: owner, execution: { kind: "local_agent", operation: "document_acquisition", credential_site: null, device } });
    const input = { source: jira, readiness: "sign_in_required" as const, activity: undefined };
    expect(sourceAttention(input)?.reason).toBe(reason);
    expect(sourceAttention({ ...input, readiness: "local_sync_ready" })?.reason).toBe(cookie_reader ? undefined : reason);
    const member = sourceAttention({ ...input, source: { ...jira, ownership: makeSource().ownership } });
    expect(member?.reason).toBe("sign_in_required");
    expect(member?.detail).not.toContain(device.name);
  });
});
