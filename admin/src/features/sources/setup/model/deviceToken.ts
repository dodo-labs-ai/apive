import type { Tone } from "@/patterns";
import { credentialSite } from "../../model/credentialSite";
import type { Source, SourceExecutionDevice } from "../../model/types";

/** Where a token entered for a device Source is kept: the site's token, or the Source's own. */
export type TokenScope = "site" | "source";

/** What opens the token fields, and the scope they start with; the owner may pick the other one there. */
export interface TokenChange {
  label: string;
  scope: TokenScope;
}

/** How the Source stands on its device, from its connection status: ready, needing a credential, or neither yet. */
export type DeviceSourceState = "ready" | "needs_credential" | "waiting";

/**
 * The token step of a device Source that signs in with a token, as its
 * execution owner sees it (design §10.7): one status, saying how the token
 * stands and which other Sources use it, and what opens the fields.
 *
 * - `title` and `summary`: the step's one status. `settled` says it needs
 *   nothing from the owner; otherwise `tone` is a warning while the owner
 *   must act.
 * - `entry`: the scope of fields opened at once, for a Source that needs a
 *   token; null when the fields open only through `change`.
 * - `change`: the one action that opens the fields, or null.
 *
 * The fields offer both scopes when the Source has a site (`tokenScopes`),
 * starting with the one `entry` or `change` names.
 */
export interface TokenStep {
  title: string;
  tone: Tone;
  settled: boolean;
  summary: string;
  entry: TokenScope | null;
  change: TokenChange | null;
}

/**
 * A token entered with Save changes while a Source moved to a device, which the device step shows once the Source runs
 * there, as Save token's own result: stored for `scope`, or, with `refusal` saying why, not stored.
 */
export interface EnteredToken {
  scope: TokenScope;
  refusal: string | null;
}

/**
 * What the token fields say about the token they keep: the site's origin a token can be kept for (`site`, null for a
 * type or a configuration without one), and the site's token on the computer as the Source finds it there: whether the
 * Source uses it (`usesSiteToken`) and how many other Sources do (`othersOnSiteToken`).
 */
export interface TokenPlace {
  site: string | null;
  usesSiteToken: boolean;
  othersOnSiteToken: number;
}

/** The token place of a Source that runs on its device, from the device's report. */
export function reportedTokenPlace(device: SourceExecutionDevice): TokenPlace {
  const token = device.token ?? null;
  const usesSiteToken = token?.scope === "site";
  return {
    site: device.credential_site ?? null,
    usesSiteToken,
    othersOnSiteToken: usesSiteToken ? token.shared_with.length + token.other_sources : 0,
  };
}

/**
 * The token place of a Source before it runs on computer `deviceId`, at `site` (the `credentialSite` of its
 * configuration): it uses no token there yet. The site's token there is used by another Source of `sourceType` at that
 * site, the site the server reports read in the same form, whose report shows it, with the Sources that report names;
 * `sourceId` is the Source itself, absent while it is created.
 */
export function chosenTokenPlace(
  sources: readonly Source[],
  sourceType: string,
  deviceId: string,
  sourceId: string | undefined,
  site: string | null,
): TokenPlace {
  const place = { site, usesSiteToken: false, othersOnSiteToken: 0 };
  if (site === null) return place;
  for (const other of sources) {
    const device = other.execution?.device;
    const token = device?.token;
    if (other.id === sourceId || other.type !== sourceType || device?.id !== deviceId || credentialSite(device.credential_site) !== site) continue;
    if (token?.scope === "site") return { ...place, othersOnSiteToken: 1 + token.shared_with.length + token.other_sources };
  }
  return place;
}

/** A scope the token fields offer, labelled with the Sources it covers. */
export interface TokenScopeOption {
  scope: TokenScope;
  label: string;
}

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

/**
 * The step from the device's latest report, or, once this page saved a
 * token (`saved`, the scope it saved for), the saved token: the page's own
 * result stands until the device reports a change to the token or to the
 * Source's readiness, so the step never says a token is missing beside one
 * that was just saved. It offers the reported change only while the
 * report already shows a token of the saved scope, because a change built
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
    change: device.token?.scope === saved ? reported.change : null,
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

  const replace = (scope: TokenScope): TokenChange => ({ label: "Replace token", scope });

  if (token === null) {
    if (state === "needs_credential") {
      return {
        title: "Token required",
        tone: "warn",
        settled: false,
        summary: `${deviceName} holds no token for this source yet. Enter it below.`,
        entry: site ? "site" : "source",
        change: null,
      };
    }
    const enter: TokenChange = { label: "Enter a token", scope: site ? "site" : "source" };
    if (state === "ready") {
      const summary = `${deviceName} reads this source without a token.`;
      return { title: "No token needed", tone: "ok", settled: true, summary, entry: null, change: enter };
    }
    return { ...waiting, entry: null, change: enter };
  }
  if (token.scope === "source") {
    if (state === "needs_credential") {
      return {
        title: "Token not accepted",
        tone: "warn",
        settled: false,
        summary: `${site ?? "The provider"} did not accept the token ${deviceName} keeps for this source.`,
        entry: "source",
        change: null,
      };
    }
    return {
      ...(state === "ready" ? { ...accepted, summary: `${deviceName} keeps it for this source only.` } : waiting),
      entry: null,
      change: replace("source"),
    };
  }
  const host = site ?? "its site";
  if (token.check === "refused") {
    return {
      title: "Token not accepted",
      tone: "warn",
      settled: false,
      summary: `${site ?? "The site"} did not accept ${deviceName}'s ${typeLabel} token for this source.`,
      entry: "source",
      change: null,
    };
  }
  if (token.check === "pending") {
    return {
      title: "Checking the token",
      tone: "idle",
      settled: false,
      summary: `${deviceName} is checking its ${typeLabel} token for ${host} with this source.`,
      entry: null,
      change: replace("source"),
    };
  }
  const others = sharingSentence(
    token.shared_with.map((source) => source.name),
    token.other_sources,
  );
  return {
    ...(state === "ready" ? { ...accepted, summary: `${deviceName} keeps one ${typeLabel} token for ${host}. ${others}` } : waiting),
    entry: null,
    change: replace("site"),
  };
}

/** The scopes the token fields offer at `site`: the site's token or the Source's own, or none to choose without a site. */
export function tokenScopes(site: string | null, typeLabel: string): TokenScopeOption[] {
  if (site === null) return [];
  return [
    { scope: "site", label: `Every ${typeLabel} source at ${siteHost(site)}` },
    { scope: "source", label: "This source only" },
  ];
}

/**
 * The line under the token fields: where the token is kept and what storing it for `scope` changes for other Sources
 * (`place`). Beside a scope choice it leaves the scope to the choice's labels.
 */
export function tokenEntryLine(place: TokenPlace, scope: TokenScope, deviceName: string): string {
  if (place.site === null) return `Kept on ${deviceName} for this source only.`;
  const sharing = place.othersOnSiteToken;
  const kept = `Kept on ${deviceName}.`;
  if (scope === "site") {
    if (sharing === 0) return kept;
    return `${kept} ${deviceName} then checks it again with the other ${sharing === 1 ? "source that uses" : "sources that use"} it.`;
  }
  return place.usesSiteToken && sharing === 0
    ? `${kept} ${deviceName} then deletes its token for ${siteHost(place.site)}, which no other source uses.`
    : kept;
}
