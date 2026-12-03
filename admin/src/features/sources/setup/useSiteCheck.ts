import { useCallback, useRef, useState } from "react";
import { unwrap, useApi } from "@/api";
import type { SourceExecutor } from "../model/localAgentSources";
import { useLocalSetupJob, type LocalSetupJobOptions } from "../useLocalSetupJob";
import type { SiteCheckAnswer } from "./model/documentationSite";

/** Where the check runs: the server, or the chosen computer, which the check waits for while none is chosen. */
export interface SiteCheckPlace {
  executor: SourceExecutor;
  deviceId: string | undefined;
}

/** The check of one URL from one place, as the page shows it. */
export type SiteCheckState =
  | { status: "checking"; url: string }
  | { status: "answered"; url: string; answer: SiteCheckAnswer }
  | { status: "failed"; url: string; error: unknown };

// A computer on a release without the check fails its job with this detail.
const UNSUPPORTED_OPERATION = "unsupported cloud local-agent job operation";

/**
 * Whether a check's answer refuses Site URL: a site that needs a sign-in or does not answer. A check that could not
 * run is no answer about the URL, so it leaves the field valid; its status still says so, and Next still waits.
 */
export function siteCheckRefuses(state: SiteCheckState | null): boolean {
  return state?.status === "answered" && state.answer.outcome !== "opens";
}

const ON_COMPUTER: LocalSetupJobOptions = {
  messages: {
    offline: "Start local sync on the computer that runs this source.",
    failed: "Update MemForge on that computer.",
  },
  describeFailure: (detail) => (detail.includes(UNSUPPORTED_OPERATION) ? "Update MemForge on that computer." : undefined),
};

function placeKey(url: string, { executor, deviceId }: SiteCheckPlace): string {
  return JSON.stringify([url.trim(), executor, executor === "device" ? (deviceId ?? null) : null]);
}

/**
 * A documentation site's check (Documentation website source §2), run where
 * the Source will run: through the server's route for a server Source, and
 * as the `documentation_site_check` setup job on the chosen computer for a My
 * computer Source. `state` is the latest check of `place`, so a check of
 * another URL or place never shows as this one's. `check` answers a URL
 * already answered from the same place without asking again, and keeps an
 * `opens` answer for the site's root too, which setup fills in next. A
 * `fresh` check, as Next and Check again ask, asks again for any answer but
 * `opens`, since a site that was down, or a computer whose network was not
 * connected yet, may open now.
 */
export function useSiteCheck(place: SiteCheckPlace) {
  const api = useApi();
  const runOnComputer = useLocalSetupJob("documentation_site_check", ON_COMPUTER);
  const answers = useRef(new Map<string, SiteCheckAnswer>());
  const latest = useRef(0);
  const [state, setState] = useState<(SiteCheckState & { key: string }) | null>(null);
  const { executor, deviceId } = place;

  const check = useCallback(
    async (url: string, { fresh = false }: { fresh?: boolean } = {}): Promise<SiteCheckAnswer | null> => {
      const key = placeKey(url, { executor, deviceId });
      const known = answers.current.get(key);
      if (known && (known.outcome === "opens" || !fresh)) {
        setState({ key, status: "answered", url, answer: known });
        return known;
      }
      const ticket = ++latest.current;
      setState({ key, status: "checking", url });
      try {
        let answer: SiteCheckAnswer;
        if (executor === "device") {
          const result = await runOnComputer({ deviceId, payload: { url: url.trim() } });
          answer = {
            outcome: result.outcome ?? "unreachable",
            site_url: result.site_url,
            sitemap_url: result.sitemap_url,
            repo_url: result.repo_url,
            status: result.status,
          };
        } else {
          answer = await unwrap(api.POST("/api/v1/genes/documentation_website/site-check", { body: { url: url.trim() } }));
        }
        answers.current.set(key, answer);
        if (answer.outcome === "opens" && answer.site_url) {
          answers.current.set(placeKey(answer.site_url, { executor, deviceId }), answer);
        }
        if (ticket === latest.current) setState({ key, status: "answered", url, answer });
        return answer;
      } catch (error) {
        if (ticket === latest.current) setState({ key, status: "failed", url, error });
        return null;
      }
    },
    [api, runOnComputer, executor, deviceId],
  );

  /** The latest check of `url` from this place, else its answer from here, or null when it was not checked from here. */
  const stateOf = useCallback(
    (url: string): SiteCheckState | null => {
      const key = placeKey(url, { executor, deviceId });
      if (state && state.key === key) return state;
      const known = answers.current.get(key);
      return known ? { status: "answered", url, answer: known } : null;
    },
    [state, executor, deviceId],
  );

  /** Drops the answer for `url` from this place, so the next check asks again, as when create found the site closed. */
  const forget = useCallback(
    (url: string) => {
      answers.current.delete(placeKey(url, { executor, deviceId }));
    },
    [executor, deviceId],
  );

  return { check, stateOf, forget };
}
