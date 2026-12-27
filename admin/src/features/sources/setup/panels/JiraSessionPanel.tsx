import { useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Loader2, RefreshCw } from "lucide-react";
import { unwrap, useApi, useHasMemory, useWorkspaceTarget } from "@/api";
import { useLocalSyncStatus } from "@/features/local-sync";
import { ChoiceGroup, CopyableCommand, StatusBadge, type Tone } from "@/patterns";
import { Button } from "@/ui/button";
import { credentialFailure, useCredentialCheck } from "../../useCredentialCheck";
import { preferredComputer } from "../../model/browserCapability";
import { BROWSER_ENABLE_COMMAND, installCommands } from "../../model/deviceCommands";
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
  const sync = useLocalSyncStatus(!!sourceId);
  const computer = sync.isSuccess ? preferredComputer(sync.data.devices, "jira") : undefined;

  const status = (session.data && STATUS[session.data.status]) ?? MISSING;
  const principal = session.data?.principal_name || session.data?.principal_email || session.data?.principal_id;

  function renew() {
    if (!sourceId || !computer) return;
    signIn.mutate({ id: sourceId, type: sourceType, deviceId: computer.device_id }, { onSettled: () => void session.refetch() });
  }

  const pending = signIn.isPending || session.isFetching;
  const active = session.data?.status === "active";
  const failed = !pending && (session.isError || signIn.isError);
  const shown = pending
    ? { tone: "idle" as const, label: signIn.isPending ? "Signing in…" : "Checking…" }
    : failed ? { tone: "danger" as const, label: "Check failed" } : status;

  function sessionMessage() {
    if (signIn.isPending) return "Finish signing in to Jira on your computer.";
    if (session.isFetching) return "Checking the Jira session on the server…";
    if (signIn.isError) return credentialFailure(signIn.error);
    if (session.isError) return "Could not verify the Jira session. Check the site address and try again.";
    if (active) return `Signed in as ${principal || "an unknown user"}${session.data?.browser ? ` through ${session.data.browser}` : ""}.`;
    return "Share your session from the computer where you signed in to Jira. No background service is required.";
  }

  function checkAgain() {
    signIn.reset();
    if (sourceId) void sync.refetch();
    void session.refetch();
  }

  return (
    <section aria-label="Jira browser session" className="space-y-3 rounded-lg border p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <h3 className="text-sm font-medium">Browser session</h3>
          {baseUrl.startsWith("https://") ? <StatusBadge tone={shown.tone}>{shown.label}</StatusBadge> : null}
        </div>
        <div className="flex gap-2">
          {sourceId && computer && origin ? (
            <Button type="button" size="sm" variant="outline" disabled={pending} onClick={renew}>
              {signIn.isPending ? <Loader2 aria-hidden className="animate-spin" /> : null}
              {signIn.isPending ? "Waiting for sign-in…" : "Sign in again"}
            </Button>
          ) : null}
          {origin ? (
            <Button type="button" size="sm" variant="ghost" disabled={pending} onClick={checkAgain}>
              <RefreshCw aria-hidden />
              Check again
            </Button>
          ) : null}
        </div>
      </div>
      <p role="status" className="text-sm">{sessionMessage()}</p>
      <p className="text-xs text-muted-foreground">Your Apive server stores this session for Jira sources on this site in this workspace.</p>
      {!active && !signIn.isPending && !session.isLoading ? (
        origin && workspace && /^[a-zA-Z0-9._-]+$/.test(workspace) ? (
          <JiraSessionCommands key={origin} origin={origin} workspace={workspace} canRenew={!!computer} />
        ) : (
          <p className="text-xs text-muted-foreground">Enter the Jira site's HTTPS address without a path to see the sign-in commands.</p>
        )
      ) : null}
    </section>
  );
}

/** Sharing a server-side session does not install a service on the computer. */
function JiraSessionCommands({ origin, workspace, canRenew }: { origin: string; workspace: string; canRenew: boolean }) {
  const oss = useHasMemory() === false;
  const [address, setAddress] = useState<string>();
  const [confirmed, setConfirmed] = useState(false);
  const value = address ?? (oss ? LOCAL_API_ORIGIN : "");
  const target = cliOrigin(value);
  const commands = useRef<HTMLDivElement>(null);
  const [shell, setShell] = useState("posix");
  const refresh = `apive adapter auth jira refresh --base-url ${origin} --workspace-id ${workspace}`;
  const share = shell === "powershell"
    ? `cmd.exe /d /c 'set APIVE_API_URL=${target}&&set APIVE_EDITION=&&${oss ? "set APIVE_API_TOKEN=&&" : ""}${refresh}'`
    : `APIVE_API_URL='${target}' APIVE_EDITION= ${oss ? "APIVE_API_TOKEN= " : ""}${refresh}`;

  function confirm() {
    setConfirmed(true);
    requestAnimationFrame(() => commands.current?.focus());
  }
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
        onConfirm={confirm}
      />
      {confirmed && target ? (
        <div role="status" ref={commands} tabIndex={-1} className="space-y-3 outline-none">
          <p className="text-sm font-medium">Install the CLI</p>
          <p className="text-xs text-muted-foreground">Requires uv. Skip this step if Apive is installed.</p>
          <CopyableCommand command={installCommands({ oss }).uv} />
          <p className="text-sm font-medium">Enable browser sign-in</p>
          <p className="text-xs text-muted-foreground">
            Use Google Chrome and Apive 0.8.0 or later. On 0.7.0, run <code>apive update</code> first. On 0.6.0, upgrade manually first.
          </p>
          <CopyableCommand command={BROWSER_ENABLE_COMMAND} />
          <p className="text-sm font-medium" id="jira-shell-label">Terminal for sharing the Jira session</p>
          <ChoiceGroup
            id="jira-shell"
            aria-labelledby="jira-shell-label"
            choices={[{ value: "posix", label: "macOS or Linux" }, { value: "powershell", label: "Windows PowerShell" }]}
            value={shell}
            onValueChange={setShell}
          />
          <CopyableCommand command={share} />
          <p className="text-xs text-muted-foreground">Run this where you signed in to Jira, then choose Check again.</p>
        </div>
      ) : (
        <Button type="button" variant={canRenew ? "ghost" : "outline"} size="sm" onClick={confirm}>
          Confirm address
        </Button>
      )}
    </div>
  );
}
