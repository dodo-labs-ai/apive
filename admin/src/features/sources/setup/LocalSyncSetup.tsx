import { useId, useState } from "react";
import { useHasMemory } from "@/api";
import { CopyableCommand } from "@/patterns";
import { Button } from "@/ui/button";
import { Input } from "@/ui/input";
import { Label } from "@/ui/label";
import { CLI_INSTALL_COMMAND, DAEMON_STATUS_COMMAND } from "../model/deviceCommands";
import { cliOrigin } from "./model/cliOrigin";

/** The admin proxy and host CLI can use different ports. Ask the person who knows the installation. */
export function HostCommands({ jira }: { jira?: { origin: string; workspace: string } }) {
  const oss = useHasMemory() === false;
  const id = useId();
  const [address, setAddress] = useState<string>();
  const [confirmed, setConfirmed] = useState(false);
  const value = address ?? (oss ? "http://127.0.0.1:8765" : "");
  const target = cliOrigin(value);
  const error = confirmed && !target;
  return (
    <div className="space-y-3">
      <div className="space-y-1.5">
        <Label htmlFor={id}>Apive API address</Label>
        <Input
          id={id}
          value={value}
          placeholder="https://apive.example.com"
          autoComplete="off"
          aria-invalid={error || undefined}
          aria-describedby={id + "-hint"}
          onChange={(event) => {
            setAddress(event.target.value);
            setConfirmed(false);
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              setConfirmed(true);
            }
          }}
        />
        <p id={id + "-hint"} className={error ? "text-xs text-tone-danger-foreground" : "text-xs text-muted-foreground"}>
          {error
            ? "Enter the HTTPS server address or an HTTP loopback address, without a path or credentials."
            : oss
              ? "Check the API port on the computer running Docker. The default is 8765."
              : "Use the address of your trusted Apive server."}
        </p>
      </div>
      {!jira ? (
        <p className="text-sm">Setup switches the active CLI target and replaces any existing Apive background service.</p>
      ) : null}
      {confirmed && target ? (
        <div role="status" className="space-y-3">
          <p className="text-sm font-medium">Install the CLI</p>
          <p className="text-xs text-muted-foreground">Requires pipx and Python 3.12. Skip this step if the CLI is already installed.</p>
          <CopyableCommand command={CLI_INSTALL_COMMAND} />
          <p className="text-sm font-medium">{jira ? "Share the Jira session" : "Connect the computer"}</p>
          {jira ? (
            <>
              <CopyableCommand command={`${oss ? "env -u APIVE_API_TOKEN -u APIVE_EDITION " : ""}APIVE_API_URL='${target}' apive adapter auth jira refresh --base-url '${jira.origin}' --workspace-id '${jira.workspace}'`} />
              <p className="text-xs text-muted-foreground">Run this where you signed in to Jira, then choose Check again.</p>
            </>
          ) : (
            <>
              <CopyableCommand command={`apive setup --api-url '${target}'`} />
              <p className="text-xs text-muted-foreground">If the computer does not appear, check the connection with <code>{DAEMON_STATUS_COMMAND}</code>.</p>
            </>
          )}
        </div>
      ) : (
        <Button type="button" variant="outline" size="sm" onClick={() => setConfirmed(true)}>
          Confirm address
        </Button>
      )}
    </div>
  );
}

export function LocalSyncSetup() {
  return (
    <div className="space-y-3">
      <h3 className="text-sm font-medium">Set up local sync</h3>
      <p className="text-sm">
        Run the commands in a terminal on the computer that has access to the source. A background service starts at login and sends selected content to your Apive server.
      </p>
      <p className="text-xs text-muted-foreground">Supported on macOS and Linux with systemd user services.</p>
      <HostCommands />
      <p role="status" className="text-sm text-muted-foreground">Waiting for a computer to connect…</p>
    </div>
  );
}
