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
 * execution owner sees it (design §10.7): a sentence saying which token the
 * device uses and which other Sources use it, and the changes on offer, each
 * labelled with what it affects. The page never asks for a scope.
 *
 * - `entry`: fields opened at once, for a Source that needs a token, with
 *   the scope they store for and the other scope beside them; null when the
 *   fields open only through a change.
 * - `changes`: what opens the fields, the first being the main one.
 */
export interface TokenStep {
  title: string;
  tone: Tone;
  summary: string;
  entry: { scope: TokenScope; alternative: TokenChange | null } | null;
  changes: TokenChange[];
}

const SEPARATE: TokenChange = { label: "Use a separate token for this source", scope: "source" };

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

export function deviceTokenStep(
  device: SourceExecutionDevice,
  state: DeviceSourceState,
  typeLabel: string,
  deviceName: string,
): TokenStep {
  const site = device.credential_site ? siteHost(device.credential_site) : null;
  const token = device.token ?? null;
  const runsOn = { title: `Runs on ${deviceName}`, tone: (state === "ready" ? "ok" : "idle") as Tone };

  if (token === null) {
    if (state === "needs_credential") {
      return {
        title: "Sign in required",
        tone: "warn",
        summary: `${deviceName} holds no token for this source yet. Enter it below.`,
        entry: { scope: site ? "site" : "source", alternative: site ? SEPARATE : null },
        changes: [],
      };
    }
    return {
      ...runsOn,
      summary: state === "ready" ? `${deviceName} reads this source without a token.` : "It syncs once that computer reports it is ready.",
      entry: null,
      changes: [{ label: "Enter a token", scope: site ? "site" : "source" }],
    };
  }
  if (token.scope === "source") {
    return {
      ...runsOn,
      summary: `${deviceName} signs in with a token kept for this source only.`,
      entry: null,
      changes: [
        { label: "Replace token", scope: "source" },
        ...(site ? [{ label: `Enter a token for every ${typeLabel} source at ${site} instead`, scope: "site" as const }] : []),
      ],
    };
  }
  const host = site ?? "its site";
  if (token.check === "refused") {
    return {
      title: "Sign in required",
      tone: "warn",
      summary: `${site ?? "The site"} did not accept ${deviceName}'s ${typeLabel} token for this source.`,
      entry: { scope: "source", alternative: { label: `Replace the token for every source at ${host} instead`, scope: "site" } },
      changes: [],
    };
  }
  if (token.check === "pending") {
    return {
      title: "Checking the token",
      tone: "idle",
      summary: `${deviceName} is checking its ${typeLabel} token for ${host} with this source.`,
      entry: null,
      changes: [SEPARATE],
    };
  }
  const sharing = token.shared_with.length + token.other_sources;
  return {
    ...runsOn,
    summary: `${deviceName} signs in to ${host} with the ${typeLabel} token it holds for that site. ${sharingSentence(
      token.shared_with.map((source) => source.name),
      token.other_sources,
    )}`,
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
