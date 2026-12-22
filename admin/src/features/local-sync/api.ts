import { queryOptions, useQuery } from "@tanstack/react-query";
import { unwrap, useApi, type ApiClient } from "@/api";

const STATUS_REFETCH_MS = 30_000;
const STATUS_STALE_MS = 15_000;

export const localSyncKeys = {
  status: ["local-sync", "status"] as const,
  jobs: ["local-sync", "jobs"] as const,
};

/** The local sync daemon's status, for a caller that reads it once, such as before asking the daemon for a setup step. */
export function localSyncStatusQuery(api: ApiClient) {
  return queryOptions({
    queryKey: localSyncKeys.status,
    queryFn: () => unwrap(api.GET("/api/cloud/local-agent/status")),
    staleTime: STATUS_STALE_MS,
  });
}

/** Whether the local sync daemon on the user's machine is reachable. */
export function useLocalSyncStatus(enabled = true) {
  const api = useApi();
  return useQuery({ ...localSyncStatusQuery(api), enabled, refetchInterval: STATUS_REFETCH_MS });
}
