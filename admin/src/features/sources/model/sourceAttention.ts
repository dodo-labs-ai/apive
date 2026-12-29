import { pluralize } from "@/lib/format";
import { browserFailureRequirement, sourceBrowserRequirement, type BrowserRequirement } from "./browserCapability";
import { sourceExecutor } from "./localAgentSources";
import { failedItemsTitle, sourceFailedItems } from "./sourceFailedItems";
import type { SourceReadiness } from "./sourceReadiness";
import { presentSourceSyncActivity, type SourceSyncActivity } from "./sourceSyncActivity";
import type { Source } from "./types";

/** A scheduled sync this late counts as overdue. */
export const OVERDUE_GRACE_MS = 15 * 60_000;

export type SourceAttentionReason =
  | BrowserRequirement
  | "local_sync_unavailable"
  | "update_local_sync"
  | "sign_in_required"
  | "account_mismatch"
  | "configuration_required"
  | "file_limit_exceeded"
  | "site_sign_in"
  | "sync_failed"
  | "missing_attachments"
  | "partially_synced"
  | "overdue";

/** What resolves the problem. The page decides how each action is carried out. */
export type SourceAttentionAction =
  | "update_device"
  | "sign_in"
  | "configure"
  | "configure_scope"
  | "use_repository"
  | "retry"
  | "view_details"
  | "sync_now";

/** What the user can do about the problem; null when it waits on someone else. */
export interface SourceAttentionFix {
  action: SourceAttentionAction;
  actionLabel: string;
  /** For Use the repository: the repository the site is read from, empty when its address names none. */
  repoUrl?: string;
}

export type SourceAttention = {
  reason: SourceAttentionReason;
  title: string;
  detail: string;
} & (SourceAttentionFix | { action: null; actionLabel: null });

const WARNING_REASONS: ReadonlySet<SourceAttentionReason> = new Set([
  "missing_attachments", "local_sync_unavailable", "update_local_sync", "browser_support_required", "chrome_required", "overdue",
]);

/** How strongly a problem is shown: a warning for what only waits, danger for what fails. */
export function sourceAttentionTone(reason: SourceAttentionReason): "warn" | "danger" {
  return WARNING_REASONS.has(reason) ? "warn" : "danger";
}

/**
 * Update local sync: the execution owner updates their device; another
 * member waits for them, without an action or the device's name. Only a
 * device Source reaches this state, and every device Source has an
 * execution owner.
 */
function updateLocalSyncAttention(source: Source): SourceAttention {
  if (source.ownership.viewer_is_execution_owner) {
    return {
      reason: "update_local_sync",
      title: "Update local sync",
      detail: "Apive on your computer needs an update to sync this source.",
      action: "update_device",
      actionLabel: "Update",
    };
  }
  return {
    reason: "update_local_sync",
    title: `Waiting for ${source.ownership.execution_owner_user_id} to update local sync`,
    detail: "This source syncs again once Apive on their computer is updated.",
    action: null,
    actionLabel: null,
  };
}

/**
 * What Finish setup asks for. A device Source names what its execution
 * device lacks, which the device reports to the execution owner alone: the
 * missing folder, or that no computer runs it yet.
 */
function finishSetupDetail(source: Source): string {
  if (sourceExecutor(source) !== "device") return "Some required settings are missing.";
  const device = source.execution?.device;
  if (!device) return "Choose the computer that runs this source.";
  if (!source.ownership.viewer_is_execution_owner) return "The source owner needs to finish setup on their computer.";
  const folder = device.not_ready.find((reason) => reason.kind === "location" && reason.path)?.path;
  if (folder && device.name) return `The folder ${folder} is missing on ${device.name}.`;
  return "Its computer is missing a folder this source reads.";
}

/**
 * The sign-in fix's label. A device Source that signs in with a token takes
 * it from its execution owner on Configure's connection step, so the owner's
 * fix reads Enter token.
 */
function signInLabel(source: Source, label: string): string {
  return source.execution?.device?.credential === "secret" && source.ownership.viewer_is_execution_owner ? "Enter token" : label;
}

/** What the owner provides: a token, or a sign-in for a browser session or a server Source. */
function credentialAttention(source: Source): Pick<SourceAttention, "title" | "detail"> {
  const device = source.execution?.device;
  const computer = (source.ownership.viewer_is_execution_owner && device?.name) || "Its computer";
  // The device reports a Source not ready for the token it keeps for that Source alone only once the provider refused it.
  if (device?.credential === "secret" && (device.token?.check === "refused" || device.token?.scope === "source")) {
    return { title: "Token not accepted", detail: `The site did not accept ${computer}'s token for this source.` };
  }
  if (device?.credential === "secret") {
    return { title: "Token required", detail: `${computer} holds no token this source can sync with.` };
  }
  if (device) {
    return { title: "Sign-in required", detail: `${computer} holds no sign-in this source can sync with.` };
  }
  return { title: "Sign-in required", detail: "The connection to this source expired. Sign in again to resume syncing." };
}

function browserAttention(reason: BrowserRequirement, active: boolean): SourceAttention {
  const prerequisite = reason === "chrome_required" ? "Google Chrome" : "Browser support";
  return {
    reason,
    title: active ? `${prerequisite} required for renewal` : `${prerequisite} required for sign-in`,
    detail: active
      ? "Open Configure to prepare for the next sign-in. Existing sessions can still sync."
      : "Open Configure to set up browser sign-in on your computer.",
    action: "configure",
    actionLabel: "Configure",
  };
}

interface SourceAttentionInput {
  source: Source;
  readiness: SourceReadiness | null;
  activity: SourceSyncActivity | undefined;
  now?: Date;
  teamsAuthenticatedAfterFailure?: boolean;
}

function isActive(activity: SourceSyncActivity | undefined): boolean {
  return activity !== undefined && ["queued", "active", "recovering"].includes(activity.state);
}

function isOverdue(source: Source, activity: SourceSyncActivity | undefined, now: Date): boolean {
  const schedule = source.sync_schedule;
  if (!schedule?.enabled || !schedule.next_run_at || isActive(activity)) return false;
  return now.getTime() - new Date(schedule.next_run_at).getTime() > OVERDUE_GRACE_MS;
}

/**
 * The one problem on a source the user should act on, most blocking first,
 * or null when the source needs nothing. Paused sources need nothing.
 */
export function sourceAttention({
  source,
  readiness,
  activity,
  now = new Date(),
  teamsAuthenticatedAfterFailure = false,
}: SourceAttentionInput): SourceAttention | null {
  if (source.status === "paused") return null;

  const renewalFailure = source.type === "teams" && source.ownership.viewer_is_execution_owner && activity?.state === "failed"
    ? browserFailureRequirement(activity.error?.code)
    : null;
  const currentRequirement = sourceBrowserRequirement(source);
  const teamsBrowser = source.type === "teams" && source.ownership.viewer_is_execution_owner
    ? source.execution?.browser ?? null
    : null;
  const teamsBrowserRepaired = teamsBrowser !== null && teamsBrowser.online > 0 && teamsBrowser.capable > 0;
  const requirement = currentRequirement ?? (teamsBrowserRepaired ? null : renewalFailure);
  switch (readiness) {
    case "local_sync_unavailable": {
      // Sleeping between syncs is normal. Only ask for help when work is blocked.
      if (!isActive(activity) && activity?.state !== "failed" && !isOverdue(source, activity, now)) break;
      if ((sourceExecutor(source) === "device" || source.type === "teams") && !source.ownership.viewer_is_execution_owner) {
        return {
          reason: "local_sync_unavailable",
          title: "Waiting for the source owner’s computer",
          detail: "The owner’s computer needs to reconnect before this source can sync.",
          action: null,
          actionLabel: null,
        };
      }
      return {
        reason: "local_sync_unavailable",
        title: "Waiting for " + (source.execution?.device?.name ?? "your computer"),
        detail: "Wake the computer and check that local sync is running.",
        action: "view_details",
        actionLabel: "Check connection",
      };
    }
    case "update_local_sync":
      return updateLocalSyncAttention(source);
    case "sign_in_required":
      if (requirement) return browserAttention(requirement, false);
      return {
        reason: "sign_in_required",
        ...credentialAttention(source),
        action: "sign_in",
        actionLabel: signInLabel(source, "Sign in"),
      };
    case "account_mismatch":
      return {
        reason: "account_mismatch",
        title: "Signed in with a different account",
        detail: "The account used to sign in does not match the one this source was set up with.",
        action: "sign_in",
        actionLabel: signInLabel(source, "Sign in again"),
      };
    case "configuration_required":
      return {
        reason: "configuration_required",
        title: "Finish setup",
        detail: finishSetupDetail(source),
        action: "configure",
        actionLabel: "Configure",
      };
    default:
      break;
  }

  if (activity?.state === "failed") {
    if (source.type === "teams" && readiness === "local_sync_ready" && !teamsAuthenticatedAfterFailure && (
      renewalFailure || activity.error?.code === "teams_auth_required"
      || (!source.connection_status && /no teams session found|teams session expired/i.test(activity.error?.message ?? ""))
    )) {
      if (requirement) return browserAttention(requirement, false);
      return { reason: "sign_in_required", ...credentialAttention(source), action: "sign_in", actionLabel: "Sign in" };
    }
    const presentation = presentSourceSyncActivity(activity, source.name, "items");
    const signIn = presentation.siteSignIn;
    if (signIn) {
      // A documentation website behind a GitHub sign-in is read as a GitHub repository; no other sign-in can be used.
      const base = { reason: "site_sign_in" as const, title: presentation.message, detail: presentation.detail };
      return signIn.kind === "github"
        ? { ...base, action: "use_repository", actionLabel: "Use the repository", repoUrl: signIn.repoUrl }
        : { ...base, action: null, actionLabel: null };
    }
    if (presentation.configureScope) {
      return {
        reason: "file_limit_exceeded",
        title: presentation.message,
        detail: presentation.detail,
        action: "configure_scope",
        actionLabel: "Configure file scope",
      };
    }
    return {
      reason: "sync_failed",
      title: "Last sync failed",
      detail: presentation.detail,
      action: "retry",
      actionLabel: "Retry",
    };
  }

  // A queued or running sync retries every failed item, so they wait for its result.
  const failedItems = isActive(activity) ? null : sourceFailedItems(source, activity);
  if (failedItems) {
    return {
      reason: "partially_synced",
      title: failedItemsTitle(failedItems.count),
      detail: `${pluralize(failedItems.count, "item")} could not be synced. Syncing this source retries every failed item.`,
      action: "view_details",
      actionLabel: "View details",
    };
  }
  if (activity?.state === "partial" && source.failed_items == null) {
    return {
      reason: "partially_synced",
      title: "Some items failed",
      detail: "The last sync finished, but some items could not be read.",
      action: "view_details",
      actionLabel: "View details",
    };
  }
  // A partial sync with nothing in the failure record names its own reason,
  // such as a conversation the source can no longer read.
  const partialReason = activity?.state === "partial" ? activity.error?.message?.trim() : undefined;
  if (partialReason) {
    return {
      reason: "partially_synced",
      title: "Last sync was partial",
      detail: partialReason,
      action: "configure",
      actionLabel: "Configure",
    };
  }

  const warnings = source.attachment_warnings;
  if (!isActive(activity) && warnings?.count) {
    return {
      reason: "missing_attachments",
      title: "Missing attachments",
      detail: warnings.count === 1
        ? "Apive synced the page text but could not find some attached files."
        : `${pluralize(warnings.count, "page")} synced with missing attachments. Check the links on those pages.`,
      action: "view_details",
      actionLabel: "View details",
    };
  }

  if (isOverdue(source, activity, now)) {
    return {
      reason: "overdue",
      title: "Scheduled sync is overdue",
      detail: "The scheduled sync did not start on time.",
      action: "sync_now",
      actionLabel: "Sync now",
    };
  }

  // Teams reports renewal capability independently of the session checked in Configure.
  return readiness === "local_sync_ready" && (source.type === "teams" || source.connection_status?.state === "ready") && requirement
    ? browserAttention(requirement, true)
    : null;
}
