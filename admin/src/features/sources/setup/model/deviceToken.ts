import type { Tone } from "@/patterns";
import type { SourceExecutionDevice } from "../../model/types";
import type { ChooserDevice } from "./sourceExecutor";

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
 * What the token fields say about the token they keep: the origin of the site a token can be kept for, as the server
 * names it (`site`, null for a type or a configuration without one), whether that site is still to be named
 * (`siteToCome`: the type keeps tokens per site, but the configuration names none yet), and the site's token on the
 * computer as the Source finds it there: whether the Source uses it (`usesSiteToken`) and how many other Sources do
 * (`othersOnSiteToken`).
 */
export interface TokenPlace {
  site: string | null;
  siteToCome: boolean;
  usesSiteToken: boolean;
  othersOnSiteToken: number;
}

/**
 * The token place of a Source that runs on its device, at `site`, its `execution.credential_site`, from the device's
 * report, which names the other Sources on the site's token whichever token the Source uses.
 */
export function reportedTokenPlace(device: SourceExecutionDevice, site: string | null): TokenPlace {
  const token = device.token ?? null;
  return {
    site,
    siteToCome: false,
    usesSiteToken: token?.scope === "site",
    othersOnSiteToken: token ? token.shared_with.length + token.other_sources : 0,
  };
}

/**
 * The token place of a Source before it runs on the chosen computer, at `site`, the site the server names for its
 * configuration (config-check's `credential_site`, or a saved Source's `execution.credential_site` until the form has
 * an answer), for a type that keeps tokens per site when `sharesSiteToken`: it uses no token there yet. The site's
 * token there is the one the computer keeps for the type at that origin, as the server reports it with how many Sources
 * use it in every workspace. The count is the computer's latest report, so a Source that just moved off the computer
 * counts until it reports again.
 */
export function chosenTokenPlace(device: ChooserDevice, site: string | null, sharesSiteToken: boolean): TokenPlace {
  const kept = site === null ? undefined : device.siteTokens.find((token) => token.origin === site);
  return { site, siteToCome: sharesSiteToken && site === null, usesSiteToken: false, othersOnSiteToken: kept?.sources ?? 0 };
}

/** A scope the token fields offer, labelled with the Sources it covers. */
export interface TokenScopeOption {
  scope: TokenScope;
  label: string;
}

/** The host of a site's origin, as the token fields name it: `jira.example.com:8443` for `https://jira.example.com:8443`. */
export function siteHost(origin: string): string {
  try {
    return new URL(origin).host;
  } catch {
    return origin;
  }
}

function plural(count: number, noun: string): string {
  return count === 1 ? noun : `${noun}s`;
}

/**
 * A refusal's sentence, followed by what the provider's answer (`status`) says about the token and what to do: a 404
 * is a token that cannot see what the Source reads, as GitHub answers for a private repository; a 403 one that is not
 * allowed to read it; a 401 one that is not valid. Without a status, as from a computer that did not report it, the
 * sentence stands alone. A 404 or 403 can change without a new token, once the token's account is given access, so the
 * computer (`deviceName`) checks it again by itself and the owner types nothing; a 401 needs a new token.
 */
export function withRefusal(sentence: string, status: number | null | undefined, deviceName: string): string {
  switch (status) {
    case 404:
      return `${sentence} It answered 404: the token cannot see what this source reads. Give the token's account access to it and, for an organization with single sign-on, authorize the token for it: ${deviceName} checks the token again by itself and uses it once it can. Or enter another token for this source.`;
    case 403:
      return `${sentence} It answered 403: the token is not allowed to read this source. Check the token's scopes and, for an organization with single sign-on, its authorization: ${deviceName} checks the token again by itself. Or enter another token for this source.`;
    case 401:
      return `${sentence} It answered 401: the token is not valid, or it expired. Enter a new one.`;
    default:
      return sentence;
  }
}

/** "1 source uses" or "3 sources use", after `which`; `other` counts Sources besides this one. */
function usersClause(count: number, other = false): string {
  return `${count} ${other ? "other " : ""}${count === 1 ? "source uses" : "sources use"}`;
}

/** "Bugs uses it too.", "Bugs and 2 other sources use it too.", or "No other source uses it." */
function sharingSentence(names: readonly string[], others: number): string {
  const items = others > 0 ? [...names, `${others} other ${plural(others, "source")}`] : [...names];
  if (items.length === 0) return "No other source uses it.";
  const listed = items.length === 1 ? items[0] : `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
  return `${listed} ${names.length + others === 1 ? "uses" : "use"} it too.`;
}

/**
 * The step from the device's latest report, for the Source's site at
 * `origin` (its `execution.credential_site`), or, once this page saved a
 * token (`saved`, the scope it saved for), the saved token: the page's own
 * result stands until the device reports a change to the token or to the
 * Source's readiness, so the step never says a token is missing beside one
 * that was just saved. It offers the reported change only while the
 * report already shows a token of the saved scope, because a change built
 * from the other scope's token would contradict it.
 */
export function deviceTokenStep(
  device: SourceExecutionDevice,
  origin: string | null,
  state: DeviceSourceState,
  typeLabel: string,
  deviceName: string,
  saved: TokenScope | null = null,
): TokenStep {
  const reported = reportedTokenStep(device, origin, state, typeLabel, deviceName);
  if (saved === null) return reported;
  const site = origin ? siteHost(origin) : null;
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

function reportedTokenStep(
  device: SourceExecutionDevice,
  origin: string | null,
  state: DeviceSourceState,
  typeLabel: string,
  deviceName: string,
): TokenStep {
  const site = origin ? siteHost(origin) : null;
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
        summary: withRefusal(
          `${site ?? "The provider"} did not accept the token ${deviceName} keeps for this source.`,
          token.refused_status,
          deviceName,
        ),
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
      summary: withRefusal(
        `${site ?? "The site"} did not accept ${deviceName}'s ${typeLabel} token for this source.`,
        token.refused_status,
        deviceName,
      ),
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

/**
 * The token step of a Source before it runs on the chosen computer, as `place` (`chosenTokenPlace`) finds the site's
 * token there: when the computer keeps one, the Source uses it once saved, as a saved Source on its site's token does,
 * so the step says so with the fields closed and offers Replace token, starting with the site's scope. Null while the
 * configuration names no site or the computer keeps no token for it, which leaves the fields open.
 */
export function chosenTokenStep(place: TokenPlace, typeLabel: string, deviceName: string): TokenStep | null {
  if (place.site === null || place.othersOnSiteToken === 0) return null;
  const host = siteHost(place.site);
  return {
    title: `Uses ${deviceName}'s token`,
    tone: "ok",
    settled: true,
    summary: `${deviceName} keeps one ${typeLabel} token for ${host}, which ${usersClause(place.othersOnSiteToken)}. This source uses it too once saved, and ${deviceName} checks it then.`,
    entry: null,
    change: { label: "Replace token", scope: "site" },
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
 * (`place`): for the site, the token the computer keeps there that it replaces, or else the other Sources of the type
 * (`typeLabel`) at the site that use it too; for this Source alone, the site's token deleted when no other Source uses
 * it. While the site is still to be named, it says Use it for comes with it.
 */
export function tokenEntryLine(place: TokenPlace, scope: TokenScope, deviceName: string, typeLabel: string): string {
  if (place.siteToCome) return `Kept on ${deviceName}. Once this source's settings name its site, you can choose which sources use it.`;
  const alone = `Kept on ${deviceName} for this source only.`;
  if (place.site === null) return alone;
  const host = siteHost(place.site);
  const sharing = place.othersOnSiteToken;
  if (scope === "site") {
    if (sharing > 0) {
      return `Replaces the token ${deviceName} keeps for ${host}, which ${usersClause(sharing, true)}. ${deviceName} then checks it again with ${sharing === 1 ? "that source" : "those sources"}.`;
    }
    if (place.usesSiteToken) return `Replaces the token ${deviceName} keeps for ${host}, which no other source uses.`;
    return `Kept on ${deviceName}. Other ${typeLabel} sources at ${host} on ${deviceName} use it too.`;
  }
  return place.usesSiteToken && sharing === 0
    ? `${alone} ${deviceName} then deletes its token for ${host}, which no other source uses.`
    : alone;
}
