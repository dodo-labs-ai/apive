import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useEffect, useState } from "react";
import { useLocalSyncStatus } from "@/features/local-sync";
import { preferredComputer } from "../model/browserCapability";
import { recordConfirmedTeamsAuth, revokeConfirmedTeamsAuth, teamsSessionKey } from "../useTeamsSignIn";
import { LocalSetupJobError, useLocalSetupJob } from "../useLocalSetupJob";

/** The form keeps the choice across steps. It is not part of the saved Source configuration. */
export const TeamsComputerContext = createContext<readonly [string | undefined, (id: string) => void] | null>(null);

export function useTeamsComputer() {
  const local = useState<string>();
  const [selection, choose] = useContext(TeamsComputerContext) ?? local;
  const sync = useLocalSyncStatus();
  const online = sync.data?.devices?.filter((device) => device.status === "online") ?? [];
  const computer = online.find((device) => device.device_id === selection) ?? preferredComputer(online, "teams");
  const deviceId = computer?.device_id;
  // A heartbeat can reorder equally eligible computers between setup steps.
  useEffect(() => {
    if (deviceId && deviceId !== selection) choose(deviceId);
  }, [choose, deviceId, selection]);
  return { sync, online, computer, choose };
}

/** The check can read a cached session even on a computer that cannot renew it. */
export function useTeamsSessionCheck(region: string, deviceId: string | undefined) {
  const queryClient = useQueryClient();
  const check = useLocalSetupJob("teams_auth_check");
  return useQuery({
    queryKey: [...teamsSessionKey(region, deviceId), "check"],
    enabled: !!deviceId,
    queryFn: async () => {
      try {
        const result = await check({ deviceId, payload: { region } });
        if (deviceId) {
          if (result.authenticated) recordConfirmedTeamsAuth(queryClient, region, deviceId);
          else revokeConfirmedTeamsAuth(queryClient, region, deviceId);
        }
        return result.authenticated;
      } catch (error) {
        if (error instanceof LocalSetupJobError && error.result.authenticated === false) {
          if (deviceId) revokeConfirmedTeamsAuth(queryClient, region, deviceId);
          return false;
        }
        throw error;
      }
    },
    retry: false,
    staleTime: Infinity,
  });
}

export function useTeamsConversations(region: string, deviceId: string | undefined, authenticated: boolean) {
  const browse = useLocalSetupJob("teams_browse");
  return useQuery({
    queryKey: [...teamsSessionKey(region, deviceId), "conversations"],
    queryFn: () => browse({ deviceId, payload: { region } }),
    enabled: !!deviceId && authenticated,
    retry: false,
    staleTime: 60_000,
  });
}
