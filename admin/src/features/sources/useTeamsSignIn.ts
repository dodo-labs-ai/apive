import { useMutation, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { localSyncKeys } from "@/features/local-sync";
import { sourceKeys } from "./api";
import type { LocalAgentJob } from "./model/types";
import { useLocalSetupJob, type LocalSetupJobOptions } from "./useLocalSetupJob";

/** The Teams region a configuration names, as the daemon reads it: EMEA when none is set. */
export function teamsRegion(config: Readonly<Record<string, unknown>>): string {
  return typeof config.region === "string" && config.region.trim() ? config.region.trim().toLowerCase() : "emea";
}

/** Where the Teams session is renewed: the Source whose sign-in expired, or none while one is set up. */
export interface TeamsSignInTarget {
  id?: string;
  deviceId: string;
  config: Readonly<Record<string, unknown>>;
}

/** Confirmed Teams authentication per device in the current session, superseding earlier failed syncs until Retry runs. */
export interface ConfirmedTeamsAuth {
  confirmedAt: string;
  supersededJobIds: ReadonlySet<string>;
}
export type ConfirmedTeamsAuthByDevice = Readonly<Record<string, ConfirmedTeamsAuth>>;

/** Both reads belong to the same region and computer. */
export const teamsRegionKey = (region: string) => ["teams-session", region] as const;
export const teamsSessionKey = (region: string, deviceId: string | undefined) => [...teamsRegionKey(region), deviceId] as const;
export const teamsAuthConfirmedKey = (region: string) => ["teams-auth-confirmed", region] as const;

export function recordConfirmedTeamsAuth(queryClient: QueryClient, region: string, deviceId: string) {
  const existingMap = queryClient.getQueryData<ConfirmedTeamsAuthByDevice>(teamsAuthConfirmedKey(region)) ?? {};
  const existing = existingMap[deviceId];
  const supersededJobIds = new Set(existing?.supersededJobIds ?? []);
  const cached = queryClient.getQueryData<{ data?: readonly LocalAgentJob[] } | readonly LocalAgentJob[]>(localSyncKeys.jobs);
  const jobs: readonly LocalAgentJob[] = Array.isArray(cached)
    ? cached
    : cached && "data" in cached && Array.isArray(cached.data)
      ? cached.data
      : [];
  for (const job of jobs) {
    if (job.source_type === "teams" && job.status === "failed" && job.job_id) {
      supersededJobIds.add(job.job_id);
    }
  }
  queryClient.setQueryData<ConfirmedTeamsAuthByDevice>(teamsAuthConfirmedKey(region), {
    ...existingMap,
    [deviceId]: {
      confirmedAt: new Date().toISOString(),
      supersededJobIds,
    },
  });
}

export function revokeConfirmedTeamsAuth(queryClient: QueryClient, region: string, deviceId: string) {
  const existingMap = queryClient.getQueryData<ConfirmedTeamsAuthByDevice>(teamsAuthConfirmedKey(region));
  if (!existingMap || !(deviceId in existingMap)) return;
  const next = { ...existingMap };
  delete next[deviceId];
  queryClient.setQueryData<ConfirmedTeamsAuthByDevice>(teamsAuthConfirmedKey(region), next);
}

const TEAMS_SIGN_IN: LocalSetupJobOptions = {
  messages: {
    offline: "Start local sync on your computer, then try signing in again.",
    timeout: "Still waiting for Teams sign-in. Check the browser on your computer, then try again.",
    forbidden: "You do not have permission to renew this connection. Ask a workspace admin for help.",
    busy: "A Teams sign-in is still waiting. Finish it in the browser on your computer first.",
    failed: "The Teams sign-in did not complete. Try signing in again.",
  },
};

/**
 * Renews the Teams session on the person's computer through the `teams_auth`
 * setup job, which opens a browser window there for the Microsoft sign-in
 * (ADR 0002). The session belongs to the device, so it serves every Teams
 * Source that syncs there.
 */
export function useTeamsSignIn() {
  const queryClient = useQueryClient();
  const signIn = useLocalSetupJob("teams_auth", TEAMS_SIGN_IN);
  return useMutation({
    mutationFn: (target: TeamsSignInTarget) => signIn({ sourceId: target.id, deviceId: target.deviceId, payload: { region: teamsRegion(target.config) } }),
    onSuccess: (result, target) => {
      const region = teamsRegion(target.config);
      if (result?.authenticated === false) {
        revokeConfirmedTeamsAuth(queryClient, region, target.deviceId);
      } else {
        recordConfirmedTeamsAuth(queryClient, region, target.deviceId);
      }
    },
    onSettled: (_, __, target) =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: sourceKeys.all }),
        queryClient.invalidateQueries({ queryKey: localSyncKeys.jobs }),
        queryClient.invalidateQueries({ queryKey: teamsSessionKey(teamsRegion(target.config), target.deviceId) }),
      ]),
  });
}
