import { useQuery } from "@tanstack/react-query";
import { useApi } from "./ApiProvider";
import { unwrap } from "./client";
import { useServerEdition } from "./edition";
import type { components } from "./schema.gen";

export type UpdateStatus = components["schemas"]["UpdateStatusResponse"];

export const updateStatusQueryKeys = {
  status: ["update-status"] as const,
};

export function useUpdateStatus() {
  const api = useApi();
  const edition = useServerEdition();
  return useQuery({
    queryKey: updateStatusQueryKeys.status,
    queryFn: () => unwrap(api.GET("/api/v1/update-status")),
    enabled: edition === "oss",
    staleTime: 60 * 60 * 1000,
    retry: false,
    refetchOnWindowFocus: false,
  });
}

export function hasUpdate(status?: UpdateStatus): status is UpdateStatus & { latest_version: string; update_command: string } {
  return Boolean(status?.enabled && status.update_available && status.latest_version && status.update_command);
}
