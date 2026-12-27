import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { toast } from "sonner";
import { useApi } from "@/api";
import { localSyncStatusQuery } from "@/features/local-sync";
import { errorMessage } from "@/lib/errors";
import { repositorySetupPath, sourceSettingsPath } from "@/lib/paths";
import { useSetPaused, useSetPinned, useSetUsedInSearches, useStopSync, useSyncSource } from "./api";
import { browserRequirement, preferredComputer, sourceBrowserRequirement } from "./model/browserCapability";
import { viewerUpdatesDevice, waitsForDeviceUpdate } from "./model/deviceUpdates";
import { sourceExecutor } from "./model/localAgentSources";
import type { SourceAttentionAction, SourceAttentionFix } from "./model/sourceAttention";
import {
  sourceSyncCanStop,
  sourceSyncControl,
  type SourceSyncActivity,
  type SourceSyncRetryTarget,
} from "./model/sourceSyncActivity";
import type { ProcessAgainWay, Source } from "./model/types";
import { credentialFailure, useCredentialCheck } from "./useCredentialCheck";
import { useTeamsSignIn } from "./useTeamsSignIn";

interface SourceActionHandlers {
  onViewDetails: (source: Source) => void;
  /** Opens the update dialog of the device a waiting Source runs on. */
  onUpdateDevice: (source: Source) => void;
}

/**
 * Runs row and drawer actions, reporting the outcome in a toast. A Source
 * that waits for its device to be updated queues no sync: Sync now opens the
 * update dialog for the execution owner and is unavailable to anyone else.
 */
export function useSourceActions({ onViewDetails, onUpdateDevice }: SourceActionHandlers) {
  const api = useApi();
  const client = useQueryClient();
  const sync = useSyncSource();
  const setPinned = useSetPinned();
  const setUsedInSearches = useSetUsedInSearches();
  const setPaused = useSetPaused();
  const stopSync = useStopSync();
  const credentialCheck = useCredentialCheck();
  const teamsSignIn = useTeamsSignIn();
  const navigate = useNavigate();

  function report(promise: Promise<unknown>, success: string, failure: string) {
    promise.then(
      () => toast.success(success),
      (error: unknown) => toast.error(failure, { description: errorMessage(error) }),
    );
  }

  /**
   * How a source's sign-in is renewed: in place through local sync for a
   * browser session (a credential check) or Teams, and otherwise on the
   * connection step, where a token is entered. Jira's `auth_mode` is always
   * in its configuration. A device Source's credential lives on its device:
   * its execution owner renews a browser session with a credential check on
   * that device, and its connection step takes a token, or tells anyone else
   * that only the owner can store the credential.
   */
  function signInRenewal(source: Source): typeof credentialCheck | typeof teamsSignIn | null {
    if (sourceBrowserRequirement(source)) return null;
    const device = source.execution?.device;
    if (!device && sourceExecutor(source) === "device") return null;
    if (device && device.state !== "online") return null;
    if (device) return device.credential === "browser_session" && source.ownership.viewer_is_execution_owner ? credentialCheck : null;
    if (source.type === "teams") return source.ownership.viewer_is_execution_owner ? teamsSignIn : null;
    if (source.type === "jira" && source.config.auth_mode === "browser_cookie") return credentialCheck;
    return null;
  }

  const renew = useMutation({
    mutationFn: async (source: Source) => {
      const renewal = signInRenewal(source);
      if (!renewal) return false;
      const status = await client.fetchQuery(localSyncStatusQuery(api));
      const provider = renewal === teamsSignIn ? "teams" : "jira";
      const bound = source.execution?.device;
      const target = bound
        ? status.devices.find((device) => device.device_id === bound.id && device.status === "online")
        : preferredComputer(status.devices, provider);
      if (target && browserRequirement(target.browser, provider)) return false;
      if (!target && (provider === "teams" || status.status === "online")) return false;
      const deviceId = target?.device_id ?? bound?.id;
      if (renewal === teamsSignIn) {
        if (!deviceId) return false;
        await teamsSignIn.mutateAsync({ id: source.id, config: source.config, deviceId });
      } else {
        await credentialCheck.mutateAsync({ id: source.id, type: source.type, deviceId });
      }
      return true;
    },
    onSuccess: (signedIn, source) => {
      if (!signedIn) void navigate(sourceSettingsPath(source.id, "connection"));
      else toast.success(source.type === "teams" ? `Signed in to Teams for ${source.name}` : `Signed in to ${source.name}`);
    },
    onError: (error, source) => {
      const bound = source.execution?.device;
      const teams = source.type === "teams";
      const title = bound ? `Could not sign in to ${source.name}` : teams ? "Teams sign-in failed" : "Jira sign-in failed";
      toast.error(title, { description: teams ? "Check the Teams session in Configure." : credentialFailure(error) });
      if (bound) void navigate(sourceSettingsPath(source.id, "connection"));
    },
  });

  return {
    attentionControl(action: SourceAttentionAction, source: Source, label: string) {
      if (action !== "sign_in") return { label, enabled: true };
      return {
        label: renew.isPending && renew.variables.id === source.id ? "Waiting for sign-in…" : label,
        enabled: Boolean(source.capabilities?.can_configure_connection) && !renew.isPending,
      };
    },
    /** The sync button for a source, which reads Starting while this page's request for it is on its way. */
    syncControl(source: Source, activity: SourceSyncActivity | undefined) {
      const running = activity?.state === "active" || activity?.state === "recovering";
      if (waitsForDeviceUpdate(source) && !running) return { label: "Sync now", enabled: viewerUpdatesDevice(source) };
      return sourceSyncControl(activity, sync.isPending && sync.variables?.source.id === source.id);
    },
    syncNow(source: Source, retryTarget?: SourceSyncRetryTarget) {
      if (viewerUpdatesDevice(source)) {
        onUpdateDevice(source);
        return;
      }
      report(
        sync.mutateAsync({ source, retryTarget }),
        retryTarget ? `Retry started for ${source.name}` : `Sync started for ${source.name}`,
        retryTarget ? `Could not start the retry for ${source.name}` : `Could not start a sync for ${source.name}`,
      );
    },
    /**
     * Whether Process again is offered for the source, and the ways it can run now. Processing the documents again
     * takes the right to configure the source, and reading the whole source again (a full sync) the right to force a
     * resync; either needs an active source with no sync on its way.
     */
    processAgainControl(source: Source, activity: SourceSyncActivity | undefined) {
      const capabilities = source.capabilities;
      const visible = Boolean(capabilities?.can_configure || capabilities?.can_force_resync);
      const ready = source.status === "active" && this.syncControl(source, activity).enabled;
      const ways: ProcessAgainWay[] = [];
      if (ready && capabilities?.can_configure) ways.push("stored");
      if (ready && capabilities?.can_force_resync) ways.push("full");
      return { visible, ways };
    },
    /** Whether the source's sync can be stopped from here, by someone who can sync or pause it. */
    canStopSync(source: Source, activity: SourceSyncActivity | undefined) {
      const capabilities = source.capabilities;
      return Boolean(capabilities?.can_sync || capabilities?.can_configure) && sourceSyncCanStop(activity)
        && !(stopSync.isPending && stopSync.variables === source.id);
    },
    stopSync(source: Source) {
      stopSync.mutateAsync(source.id).then(
        (stopped) =>
          toast.success(
            stopped.outcome === "stopping"
              ? `Stopping the sync of ${source.name}`
              : stopped.outcome === "stopped"
                ? `Sync of ${source.name} stopped`
                : `${source.name} was not syncing`,
          ),
        (error: unknown) => toast.error(`Could not stop the sync of ${source.name}`, { description: errorMessage(error) }),
      );
    },
    togglePinned(source: Source) {
      const pinned = !source.pinned_for_me;
      report(
        setPinned.mutateAsync({ sourceId: source.id, pinned }),
        pinned ? `${source.name} pinned` : `${source.name} unpinned`,
        "Could not change the pin",
      );
    },
    toggleUsedInSearches(source: Source) {
      const enabled = !(source.enabled_for_me ?? true);
      report(
        setUsedInSearches.mutateAsync({ sourceId: source.id, enabled }),
        enabled ? `${source.name} is used in your searches` : `${source.name} is no longer used in your searches`,
        "Could not change search use",
      );
    },
    togglePaused(source: Source) {
      const paused = source.status !== "paused";
      report(
        setPaused.mutateAsync({ sourceId: source.id, paused }),
        paused ? `${source.name} paused` : `${source.name} resumed`,
        paused ? "Could not pause the source" : "Could not resume the source",
      );
    },
    runAttention({ action, repoUrl }: SourceAttentionFix, source: Source) {
      switch (action) {
        case "sync_now":
        case "retry":
          this.syncNow(source);
          return;
        case "update_device":
          onUpdateDevice(source);
          return;
        case "view_details":
          onViewDetails(source);
          return;
        case "sign_in":
          if (!source.capabilities?.can_configure_connection || renew.isPending) return;
          if (!signInRenewal(source)) navigate(sourceSettingsPath(source.id, "connection"));
          else renew.mutate(source);
          return;
        case "configure":
          navigate(sourceSettingsPath(source.id, "connection"));
          return;
        case "configure_scope":
          navigate(sourceSettingsPath(source.id, "scope"));
          return;
        case "use_repository": {
          // A new GitHub repository Source for the site, set to run where this one runs.
          const executor = sourceExecutor(source);
          navigate(
            repositorySetupPath({
              repoUrl: repoUrl ?? "",
              pageUrl: String(source.config?.base_url ?? ""),
              executor,
              device: executor === "device" ? source.execution?.device?.id : undefined,
            }),
          );
          return;
        }
      }
    },
  };
}

export type SourceActions = ReturnType<typeof useSourceActions>;
