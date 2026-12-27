import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Loader2, RefreshCw } from "lucide-react";
import { unwrap, useApi, useHasMemory, useWorkspaceTarget } from "@/api";
import { errorMessage } from "@/lib/errors";
import { CopyableCommand, StatusBadge, type Tone } from "@/patterns";
import { Button } from "@/ui/button";
import { useCredentialCheck } from "../../useCredentialCheck";
import { installCommands } from "../../model/deviceCommands";
import { ApiAddressField, LOCAL_API_ORIGIN } from "../ApiAddressField";
import { cliOrigin } from "../model/cliOrigin";
import type { ConfigPanelProps } from "../panels";

const STATUS: Readonly<Record<string, { label: string; tone: Tone }>> = {
  active: { label: "Active", tone: "ok" },
  expired: { label: "Expired", tone: "warn" },
  failed: { label: "Failed", tone: "danger" },
};
const MISSING = { label: "Not signed in", tone: "idle" as Tone };

/**
 * The Jira browser session a Source reads through: whether one is stored for
 * the site and whose it is (`GET /auth/jira-session`). An existing Source can
 * renew it in place through local sync (a `credential_check` job); either way the copyable
 * `apive adapter auth jira refresh` command captures it from the
 * computer where the person is signed in to Jira.
 */
export default function JiraSessionPanel({ sourceType, sourceId, config }: ConfigPanelProps) {
  const api = useApi();
  const baseUrl = typeof config.base_url === "string" ? config.base_url.trim() : "";
  const workspace = useWorkspaceTarget()?.workspaceId;
  const origin = baseUrl.startsWith("https://") ? cliOrigin(baseUrl) : null;
  const session = useQuery({
    queryKey: ["jira-session", baseUrl] as const,
    queryFn: () => unwrap(api.GET("/api/v1/auth/jira-session", { params: { query: { base_url: baseUrl } } })),
    enabled: baseUrl.startsWith("https://"),
    retry: false,
  });
  const signIn = useCredentialCheck();

  const status = (session.data && STATUS[session.data.status]) ?? MISSING;
  const principal = session.data?.principal_name || session.data?.principal_email || session.data?.principal_id;

  function renew() {
    if (!sourceId) return;
    signIn.mutate({ id: sourceId, type: sourceType }, { onSettled: () => void session.refetch() });
  }

  const error = signIn.error ?? session.error ?? (session.data?.last_error ? new Error(session.data.last_error) : null);

  return (
    <section aria-label="Jira browser session" className="space-y-3 rounded-lg border p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <h3 className="text-sm font-medium">Browser session</h3>
          {baseUrl.startsWith("https://") ? <StatusBadge tone={status.tone}>{session.isPending ? "Checking…" : status.label}</StatusBadge> : null}
        </div>
        <div className="flex gap-2">
          {sourceId ? (
            <Button type="button" size="sm" variant="outline" disabled={!baseUrl || signIn.isPending} onClick={renew}>
              {signIn.isPending ? <Loader2 aria-hidden className="animate-spin" /> : null}
              {signIn.isPending ? "Waiting for sign-in…" : "Sign in again"}
            </Button>
          ) : null}
          <Button type="button" size="sm" variant="ghost" disabled={!baseUrl.startsWith("https://") || session.isFetching} onClick={() => void session.refetch()}>
            <RefreshCw aria-hidden />
            Check again
          </Button>
        </div>
      </div>
      <p className="text-sm text-muted-foreground">
        {session.data?.status === "active"
          ? `Signed in as ${principal || "an unknown user"}${session.data.browser ? ` through ${session.data.browser}` : ""}.`
          : "Share your browser session once from the computer where you signed in to Jira. Repeat when it expires. No background service is required."}
      </p>
      <p className="text-xs text-muted-foreground">Your Apive server stores this session for Jira sources on this site in this workspace.</p>
      {!session.isPending && session.data?.status !== "active" ? (
        origin && workspace && /^[a-zA-Z0-9._-]+$/.test(workspace) ? (
          <JiraSessionCommands key={origin} origin={origin} workspace={workspace} />
        ) : (
          <p className="text-xs text-muted-foreground">Enter the Jira site's HTTPS address without a path to see the sign-in commands.</p>
        )
      ) : null}
      {error ? (
        <p role="alert" className="text-sm text-tone-danger-foreground">
          {errorMessage(error)}
        </p>
      ) : null}
    </section>
  );
}

/** Sharing a server-side session does not install a service on the computer. */
function JiraSessionCommands({ origin, workspace }: { origin: string; workspace: string }) {
  const oss = useHasMemory() === false;
  const [address, setAddress] = useState<string>();
  const [confirmed, setConfirmed] = useState(false);
  const value = address ?? (oss ? LOCAL_API_ORIGIN : "");
  const target = cliOrigin(value);
  return (
    <div className="space-y-3">
      <ApiAddressField
        oss={oss}
        value={value}
        invalid={confirmed && !target}
        onChange={(next) => {
          setAddress(next);
          setConfirmed(false);
        }}
        onConfirm={() => setConfirmed(true)}
      />
      {confirmed && target ? (
        <div role="status" className="space-y-3">
          <p className="text-sm font-medium">Install the CLI</p>
          <p className="text-xs text-muted-foreground">Requires uv and Google Chrome. Skip this step only if you installed Apive with [browser].</p>
          <CopyableCommand command={installCommands({ oss, browser: true }).uv} />
          <p className="text-sm font-medium">Share the Jira session</p>
          <CopyableCommand command={`${oss ? "env -u APIVE_API_TOKEN -u APIVE_EDITION " : ""}APIVE_API_URL='${target}' apive adapter auth jira refresh --base-url '${origin}' --workspace-id '${workspace}'`} />
          <p className="text-xs text-muted-foreground">Run this where you signed in to Jira, then choose Check again.</p>
        </div>
      ) : (
        <Button type="button" variant="outline" size="sm" onClick={() => setConfirmed(true)}>
          Confirm address
        </Button>
      )}
    </div>
  );
}
