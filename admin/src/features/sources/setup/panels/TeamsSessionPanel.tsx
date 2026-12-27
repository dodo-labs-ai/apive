import { useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, CheckCircle2, Loader2 } from "lucide-react";
import { useRef } from "react";
import { localSyncKeys } from "@/features/local-sync";
import { cn } from "@/lib/cn";
import { ChoiceGroup, Notice } from "@/patterns";
import { Button } from "@/ui/button";
import { browserRemedy, browserRequirement } from "../../model/browserCapability";
import { DAEMON_START_COMMAND, DAEMON_STATUS_COMMAND } from "../../model/deviceCommands";
import { teamsRegion, teamsRegionKey, useTeamsSignIn } from "../../useTeamsSignIn";
import { LocalSyncSetup } from "../LocalSyncSetup";
import type { ConfigPanelProps } from "../panels";
import { useTeamsComputer, useTeamsSessionCheck } from "../teamsSession";

function Spinner({ className }: { className?: string }) {
  return <Loader2 className={cn(className, "animate-spin")} />;
}

type Computer = NonNullable<ReturnType<typeof useTeamsComputer>["computer"]>;

export default function TeamsSessionPanel({ sourceId, config }: ConfigPanelProps) {
  const { sync, online, computer, choose } = useTeamsComputer();
  const region = teamsRegion(config);
  const client = useQueryClient();
  const status = useRef<HTMLDivElement>(null);

  async function checkAgain() {
    status.current?.focus();
    await client.invalidateQueries({ queryKey: localSyncKeys.status });
    await client.invalidateQueries({ queryKey: teamsRegionKey(region) });
  }

  return (
    <section aria-label="Teams session" className="space-y-3">
      {computer && online.length > 1 ? (
        <div className="space-y-1.5">
          <p id="teams-computer-label" className="text-sm font-medium">Computer for Teams</p>
          <ChoiceGroup
            id="teams-computer"
            aria-labelledby="teams-computer-label"
            value={computer.device_id}
            choices={online.map((device) => ({ value: device.device_id, label: device.name }))}
            onValueChange={choose}
          />
        </div>
      ) : null}
      <div ref={status} tabIndex={-1} className="outline-none">
        {sync.isPending ? (
          <Notice tone="idle" icon={Spinner}>Checking local sync…</Notice>
        ) : sync.isError || (!computer && sync.data.devices.length > 0) ? (
          <Notice
            tone={sync.isError ? "danger" : "warn"}
            icon={AlertTriangle}
            title={sync.isError ? "Could not check local sync" : "Your computer is offline"}
            action={
              <Button type="button" variant="outline" size="sm" disabled={sync.isFetching} onClick={checkAgain}>
                {sync.isFetching ? "Checking…" : sync.isError ? "Try again" : "Check again"}
              </Button>
            }
          >
            {sync.isError ? "Check your connection and try again." : (
              <>Wake the computer with your Teams session. Check <code>{DAEMON_STATUS_COMMAND}</code> and run <code>{DAEMON_START_COMMAND}</code> if stopped.</>
            )}
          </Notice>
        ) : computer ? (
          <ConnectedTeamsSession
            key={JSON.stringify([region, computer.device_id])}
            computer={computer}
            sourceId={sourceId}
            region={region}
            checkAgain={checkAgain}
            focusStatus={() => status.current?.focus()}
          />
        ) : null}
        {sync.data?.devices.length === 0 ? <div hidden={sync.isError}><LocalSyncSetup /></div> : null}
      </div>
    </section>
  );
}

function ConnectedTeamsSession({ computer, sourceId, region, checkAgain, focusStatus }: {
  computer: Computer;
  sourceId?: string;
  region: string;
  checkAgain: () => void;
  focusStatus: () => void;
}) {
  const deviceId = computer.device_id;
  const session = useTeamsSessionCheck(region, deviceId);
  const signIn = useTeamsSignIn();
  const requirement = browserRequirement(computer.browser, "teams");

  if (signIn.isPending || session.isFetching) {
    return (
      <Notice tone="idle" icon={Spinner} title={signIn.isPending ? "Waiting for Teams sign-in…" : "Checking the Teams session…"}>
        {signIn.isPending ? `Finish signing in to Microsoft Teams in the browser on ${computer.name}.` : null}
      </Notice>
    );
  }

  const retry = (
    <Button type="button" size="sm" variant="outline" onClick={() => {
      signIn.reset();
      checkAgain();
    }}>
      Check again
    </Button>
  );
  if (session.isError) {
    return (
      <Notice tone="danger" icon={AlertTriangle} title="Could not check the Teams session" action={retry}>
        Check local sync on {computer.name} and try again.
      </Notice>
    );
  }
  if (requirement) {
    return (
      <Notice tone="warn" icon={AlertTriangle} title={session.data ? "Teams session active" : "Teams sign-in unavailable"} action={retry}>
        {session.data ? "You can still sync, but this computer cannot renew the session." : "This computer cannot sign in to Teams."}{" "}
        {browserRemedy(requirement, computer.browser?.chrome)}
      </Notice>
    );
  }
  if (session.data) {
    return (
      <div role="status" className="flex flex-wrap items-center gap-2 text-sm">
        <CheckCircle2 aria-hidden className="size-4 text-tone-ok-foreground" />
        Teams session active
        {retry}
      </div>
    );
  }
  return (
    <Notice
      tone={signIn.isError ? "danger" : "warn"}
      icon={AlertTriangle}
      title={signIn.isError ? "Could not sign in to Teams" : "Connect Microsoft Teams"}
      action={
        <Button type="button" size="sm" variant="outline" onClick={() => {
          focusStatus();
          signIn.mutate({ id: sourceId, deviceId, config: { region } });
        }}>
          Connect
        </Button>
      }
    >
      {signIn.isError
        ? `Check Chrome on ${computer.name} and try connecting again.`
        : `No active Teams session was found. Connect to sign in on ${computer.name}.`}
    </Notice>
  );
}
