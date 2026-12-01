import type { Tone } from "@/patterns";
import type { SourceExecutionDevice } from "../../model/types";

/** Where a token entered for a device Source is kept: the site's token, or the Source's own. */
export type TokenScope = "site" | "source";

/** A change the owner can make to the token a device Source uses, labelled with what it affects. */
export interface TokenChange {
  label: string;
  scope: TokenScope;
}

/** How the Source stands on its device, from its connection status: ready, needing a credential, or neither yet. */
export type DeviceSourceState = "ready" | "needs_credential" | "waiting";

/**
 * The token step of a device Source that signs in with a token, as its
 * execution owner sees it (design §10.7): one status, saying how the token
 * stands and which other Sources use it, and the changes on offer, each
 * labelled with what it affects. The page never asks for a scope.
 *
 * - `title` and `summary`: the step's one status. `settled` says it needs
 *   nothing from the owner and reads as a plain line; otherwise it is a
 *   notice in `tone`, a warning while the owner must act.
 * - `entry`: fields opened at once, for a Source that needs a token, with
 *   the scope they store for and the other scope beside them; null when the
 *   fields open only through a change.
 * - `changes`: what opens the fields, the first being the main one.
 */
export interface TokenStep {
  title: string;
  tone: Tone;
  settled: boolean;
  summary: string;
  entry: { scope: TokenScope; alternative: TokenChange | null } | null;
  changes: TokenChange[];
}

const SEPARATE: TokenChange = { label: "Use a token for this source only", scope: "source" };

function siteHost(origin: string): string {
  try {
    return new URL(origin).host;
  } catch {
    return origin;
  }
}

function plural(count: number, noun: string): string {
  return count === 1 ? noun : `${noun}s`;
}

/** "Bugs uses it too.", "Bugs and 2 other sources use it too.", or "No other source uses it." */
function sharingSentence(names: readonly string[], others: number): string {
  const items = others > 0 ? [...names, `${others} other ${plural(others, "source")}`] : [...names];
  if (items.length === 0) return "No other source uses it.";
  const listed = items.length === 1 ? items[0] : `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
  return `${listed} ${names.length + others === 1 ? "uses" : "use"} it too.`;
}

function replaceLabel(sharing: number): string {
  if (sharing === 0) return "Replace token";
  return sharing === 1 ? "Replace the token for both sources" : `Replace the token for all ${sharing + 1} sources`;
}

/**
 * The step from the device's latest report, or, once this page saved a
 * token (`saved`, the scope it saved for), the saved token: the page's own
 * result stands until the device reports a change to the token or to the
 * Source's readiness, so the step never says a token is missing beside one
 * that was just saved. It offers the reported changes only while the
 * report already shows a token of the saved scope, because changes built
 * from the other scope's token would contradict it.
 */
export function deviceTokenStep(
  device: SourceExecutionDevice,
  state: DeviceSourceState,
  typeLabel: string,
  deviceName: string,
  saved: TokenScope | null = null,
): TokenStep {
  const reported = reportedTokenStep(device, state, typeLabel, deviceName);
  if (saved === null) return reported;
  const site = device.credential_site ? siteHost(device.credential_site) : null;
  const kept = saved === "site" && site ? `for every ${typeLabel} source at ${site}` : "for this source only";
  return {
    title: "Token saved",
    tone: "ok",
    settled: true,
    summary: `${site ?? "The provider"} accepted it. ${deviceName} keeps it ${kept}.`,
    entry: null,
    changes: device.token?.scope === saved ? reported.changes : [],
  };
}

function reportedTokenStep(device: SourceExecutionDevice, state: DeviceSourceState, typeLabel: string, deviceName: string): TokenStep {
  const site = device.credential_site ? siteHost(device.credential_site) : null;
  const token = device.token ?? null;
  const accepted = { title: site ? `Token accepted by ${site}` : "Token accepted", tone: "ok" as Tone, settled: true };
  const waiting = {
    title: `Waiting for ${deviceName}`,
    tone: "idle" as Tone,
    settled: false,
    summary: "This source syncs once that computer reports it is ready.",
  };

  if (token === null) {
    if (state === "needs_credential") {
      return {
        title: "Token required",
        tone: "warn",
        settled: false,
        summary: `${deviceName} holds no token for this source yet. Enter it below.`,
        entry: { scope: site ? "site" : "source", alternative: site ? SEPARATE : null },
        changes: [],
      };
    }
    const enter: TokenChange[] = [{ label: "Enter a token", scope: site ? "site" : "source" }];
    if (state === "ready") {
      const summary = `${deviceName} reads this source without a token.`;
      return { title: "No token needed", tone: "ok", settled: true, summary, entry: null, changes: enter };
    }
    return { ...waiting, entry: null, changes: enter };
  }
  if (token.scope === "source") {
    const toSite: TokenChange[] = site
      ? [{ label: `Enter a token for every ${typeLabel} source at ${site} instead`, scope: "site" }]
      : [];
    if (state === "needs_credential") {
      return {
        title: "Token not accepted",
        tone: "warn",
        settled: false,
        summary: `${site ?? "The provider"} did not accept the token ${deviceName} keeps for this source.`,
        entry: { scope: "source", alternative: toSite[0] ?? null },
        changes: [],
      };
    }
    return {
      ...(state === "ready" ? { ...accepted, summary: `${deviceName} keeps it for this source only.` } : waiting),
      entry: null,
      changes: [{ label: "Replace token", scope: "source" }, ...toSite],
    };
  }
  const host = site ?? "its site";
  if (token.check === "refused") {
    return {
      title: "Token not accepted",
      tone: "warn",
      settled: false,
      summary: `${site ?? "The site"} did not accept ${deviceName}'s ${typeLabel} token for this source.`,
      entry: { scope: "source", alternative: { label: `Replace the token for every source at ${host} instead`, scope: "site" } },
      changes: [],
    };
  }
  if (token.check === "pending") {
    return {
      title: "Checking the token",
      tone: "idle",
      settled: false,
      summary: `${deviceName} is checking its ${typeLabel} token for ${host} with this source.`,
      entry: null,
      changes: [SEPARATE],
    };
  }
  const sharing = token.shared_with.length + token.other_sources;
  const others = sharingSentence(
    token.shared_with.map((source) => source.name),
    token.other_sources,
  );
  return {
    ...(state === "ready" ? { ...accepted, summary: `${deviceName} keeps one ${typeLabel} token for ${host}. ${others}` } : waiting),
    entry: null,
    changes: [{ label: replaceLabel(sharing), scope: "site" }, ...(sharing > 0 ? [SEPARATE] : [])],
  };
}

/** The line beside the fields that says where the token is kept, and what storing it changes for other Sources. */
export function tokenEntryLine(device: SourceExecutionDevice, scope: TokenScope, typeLabel: string, deviceName: string): string {
  const site = device.credential_site ? siteHost(device.credential_site) : null;
  const token = device.token ?? null;
  const sharing = token?.scope === "site" ? token.shared_with.length + token.other_sources : 0;
  if (scope === "site" && site) {
    const kept = `Kept on ${deviceName} for every ${typeLabel} source at ${site}.`;
    if (sharing === 0) return kept;
    return `${kept} ${deviceName} then checks it again with the other ${sharing === 1 ? "source that uses" : "sources that use"} it.`;
  }
  const kept = `Kept on ${deviceName} for this source only.`;
  return token?.scope === "site" && sharing === 0 && site
    ? `${kept} ${deviceName} then deletes its token for ${site}, which no other source uses.`
    : kept;
}
