import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useCallback, useRef, useState } from "react";
import { ApiError } from "@/api";
import { localSyncKeys } from "@/features/local-sync";
import { sourceKeys } from "./api";
import { sealToDevice } from "./model/sealedEntry";
import { LocalSetupJobError, useLocalSetupJob, type LocalSetupJobOptions } from "./useLocalSetupJob";

/** Where a device Source's token goes, as its owner chose it in Configure. */
export interface TokenEntry {
  sourceId: string;
  sourceType: string;
  deviceId: string;
  /** The origin the Source's type shares its token at, or null for a type that keeps each token per Source. */
  site: string | null;
  scope: "site" | "source";
}

/** What the page does once the entry ends: the device stored the token, or `error` says why it did not. */
export interface TokenEntryOutcome {
  onSaved?: () => void;
  onFailed?: (error: unknown) => void;
}

/** What the entry waits for: the computer's one-time key, then the computer signing in with the token. */
export type TokenEntryStage = "key" | "store";

/** The refusal of a key the computer or the server no longer accepts; the entry then runs once more with a fresh key. */
const CREDENTIAL_KEY_EXPIRED = "credential_key_expired";

const KEY: LocalSetupJobOptions = {
  messages: {
    offline: "Start local sync on that computer, then save the token again.",
    timeout: "That computer did not answer in time. Check local sync there, then save the token again.",
    forbidden: "Only the person whose computer runs this source can store its token.",
    busy: "The previous token entry is still running. Try again once it finishes.",
    failed: "That computer could not prepare the token entry. Save the token again.",
  },
};

const STORE: LocalSetupJobOptions = {
  messages: {
    ...KEY.messages,
    timeout: "That computer did not store the token in time. Save it again.",
    failed: "That computer could not store the token. Save it again.",
  },
};

function keyExpired(error: unknown): boolean {
  if (error instanceof ApiError) return error.code === CREDENTIAL_KEY_EXPIRED;
  return error instanceof LocalSetupJobError && error.result.error_type === CREDENTIAL_KEY_EXPIRED;
}

/**
 * Stores a device Source's token on its execution device, sealed in this
 * page so the server relays it without holding it in plain form (ADR 0058).
 * A `credential_key` job has the device make a one-time key, the token is
 * sealed to it here, and a `credential_store` job carries the sealed token;
 * the device signs in to the provider with it and keeps it only when the
 * provider accepts it. A key lasts ten minutes from when the device made
 * it, and a sync the device runs between the two jobs can outlast it, so an
 * expired key runs the entry once more with a fresh one.
 *
 * `save(entry, secrets, { onSaved, onFailed })` starts it, and calls
 * `onSaved` once the device has stored the token, or `onFailed` with why it
 * did not. The token is held in a ref until it is sealed, never in the
 * mutation's variables, which the query cache keeps; `stage` says which job
 * the page waits for. Every list that shows the Source's readiness reads
 * again before either is called.
 */
export function useTokenEntry() {
  const queryClient = useQueryClient();
  const makeKey = useLocalSetupJob("credential_key", KEY);
  const store = useLocalSetupJob("credential_store", STORE);
  const secrets = useRef<Record<string, string> | null>(null);
  const [stage, setStage] = useState<TokenEntryStage>("key");

  const mutation = useMutation({
    mutationFn: async (entry: TokenEntry) => {
      const token = secrets.current ?? {};
      secrets.current = null;
      const request = { sourceId: entry.sourceId, sourceType: entry.sourceType, deviceId: entry.deviceId };
      const attempt = async () => {
        setStage("key");
        const key = await makeKey({ ...request, payload: {} });
        if (!key.public_key || !key.key_job_id || !key.workspace_id) throw new Error(KEY.messages?.failed);
        const sealed = await sealToDevice(
          key.public_key,
          {
            keyJobId: key.key_job_id,
            workspaceId: key.workspace_id,
            sourceId: entry.sourceId,
            scope: entry.scope,
            site: entry.site === null ? null : `${entry.sourceType} ${entry.site}`,
          },
          token,
        );
        setStage("store");
        return store({ ...request, payload: { key_job_id: key.key_job_id, scope: entry.scope, sealed } });
      };
      try {
        return await attempt();
      } catch (error) {
        if (!keyExpired(error)) throw error;
        return attempt();
      }
    },
    onSettled: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: sourceKeys.all }),
        queryClient.invalidateQueries({ queryKey: localSyncKeys.jobs }),
      ]),
  });

  const { mutate } = mutation;
  // A second Save before the page re-renders as pending would start a second entry, which the first one's job refuses as busy.
  const saving = useRef(false);
  const save = useCallback(
    (entry: TokenEntry, token: Record<string, string>, outcome: TokenEntryOutcome = {}) => {
      if (saving.current) return;
      saving.current = true;
      secrets.current = token;
      mutate(entry, {
        onSuccess: () => outcome.onSaved?.(),
        onError: (error) => outcome.onFailed?.(error),
        onSettled: () => (saving.current = false),
      });
    },
    [mutate],
  );
  return { ...mutation, save, stage };
}
