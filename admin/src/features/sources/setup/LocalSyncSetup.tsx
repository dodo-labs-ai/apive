import { Laptop, Loader2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useHasMemory } from "@/api";
import { CopyableCommand } from "@/patterns";
import { Button } from "@/ui/button";
import { DAEMON_STATUS_COMMAND, installCommands } from "../model/deviceCommands";
import { ApiAddressField, LOCAL_API_ORIGIN } from "./ApiAddressField";
import { cliOrigin } from "./model/cliOrigin";

type Step =
  | { name: "intro" }
  | { name: "server"; origin?: string }
  | { name: "edit" | "install" | "connect"; origin: string };

/** Only a device report in the parent can finish setup. Changing the server discards the confirmed commands. */
export function LocalSyncSetup({ folder = false, additional = false, browser = false }: {
  folder?: boolean;
  additional?: boolean;
  browser?: boolean;
}) {
  const oss = useHasMemory() === false;
  const [step, setStep] = useState<Step>(additional ? { name: "server" } : { name: "intro" });
  const panel = useRef<HTMLDivElement>(null);
  const previous = useRef(step);
  useEffect(() => {
    if (previous.current !== step) {
      previous.current = step;
      const node = panel.current;
      (node?.querySelector("input") ?? node)?.focus();
    }
  }, [step]);

  function destination(origin: string) {
    return (
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <p className="font-medium">{oss ? "Local Apive server" : "Apive Cloud server"}</p>
          <p className="break-all">{origin}</p>
        </div>
        <Button type="button" variant="ghost" size="sm" onClick={() => setStep({ name: "edit", origin })}>
          Change
        </Button>
      </div>
    );
  }

  function content() {
    if (step.name === "intro") {
      return (
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <Laptop aria-hidden className="size-5 shrink-0" />
            <div>
              <h3 className="font-medium">Connect your computer</h3>
              <p className="text-muted-foreground">
                {folder ? "Set up once, then choose which folders to sync." : "Set up once and use this computer for more sources."}
              </p>
            </div>
          </div>
          <Button type="button" variant="outline" size="sm" onClick={() => setStep({ name: "server" })}>
            Start setup
          </Button>
        </div>
      );
    }

    if (step.name === "server" || step.name === "edit") {
      const origin = step.origin ?? (oss ? LOCAL_API_ORIGIN : "");
      const back = additional ? undefined : () => setStep({ name: "intro" });
      const disclosure = <p>Apive starts when you sign in and sends the content you select to this server.</p>;
      if (!origin || step.name === "edit") {
        return (
          <>
            {disclosure}
            <ServerInput
              initial={origin}
              onBeginEdit={step.name === "server" ? () => setStep({ name: "edit", origin }) : undefined}
              oss={oss}
              onSave={(next) => setStep({ name: "server", origin: next })}
              onCancel={origin ? () => setStep({ name: "server", origin }) : back}
            />
          </>
        );
      }
      return (
        <>
          {destination(origin)}
          {disclosure}
          <div className="flex gap-2">
            <Button type="button" variant="outline" size="sm" onClick={() => setStep({ name: "install", origin })}>
              Use this server
            </Button>
            {back ? <Button type="button" variant="ghost" size="sm" onClick={back}>Back</Button> : null}
          </div>
        </>
      );
    }

    const { origin } = step;
    return (
      <>
        {step.name === "install" ? (
          <InstallStep oss={oss} browser={browser} onContinue={() => setStep({ name: "connect", origin })} />
        ) : (
          <ConnectStep origin={origin} onBack={() => setStep({ name: "install", origin })} />
        )}
        <div className="border-t pt-3">{destination(origin)}</div>
      </>
    );
  }

  return (
    <div ref={panel} tabIndex={-1} className="space-y-3 text-sm outline-none">
      {content()}
    </div>
  );
}

function InstallStep({ oss, browser, onContinue }: { oss: boolean; browser: boolean; onContinue: () => void }) {
  const commands = installCommands({ oss, browser });
  return (
    <>
      <h3 className="font-medium">Install Apive in Terminal</h3>
      <p>
        {oss ? "Run this on this computer." : "Run this on the computer with access to the source."}{" "}
        {browser ? "Requires uv and Google Chrome." : "Requires uv."}
      </p>
      <CopyableCommand command={commands.uv} />
      <details className="text-xs text-muted-foreground">
        <summary className="cursor-pointer">Which computers are supported?</summary>
        <p className="mt-1">Use macOS or Linux with systemd user services. Prefer pipx? Run <code>{commands.pipx}</code> (requires Python 3.12).</p>
      </details>
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant="outline" size="sm" onClick={onContinue}>Continue</Button>
        <p className="text-xs text-muted-foreground">
          {browser
            ? "Skip this step only if you installed Apive with [browser]."
            : "Skip this step if Apive is installed. Browser sign-in also requires [browser]."}
        </p>
      </div>
    </>
  );
}

function ConnectStep({ origin, onBack }: { origin: string; onBack: () => void }) {
  return (
    <>
      <h3 className="font-medium">Run this in Terminal to connect</h3>
      <p>If you already use Apive, this replaces your current connection for local sync and terminal commands.</p>
      <CopyableCommand command={`apive setup --api-url '${origin}'`} />
      <p role="status" className="flex items-center gap-2 text-muted-foreground">
        <Loader2 aria-hidden className="size-4 animate-spin" />
        Waiting for this computer…
      </p>
      <details className="text-xs text-muted-foreground">
        <summary className="cursor-pointer">Still waiting?</summary>
        <p className="mt-1">Run <code>{DAEMON_STATUS_COMMAND}</code> in Terminal. Check that the server address matches and the service is running.</p>
      </details>
      <Button type="button" variant="ghost" size="sm" onClick={onBack}>Back to installation</Button>
    </>
  );
}

function ServerInput({ initial, oss, onSave, onCancel, onBeginEdit }: {
  onBeginEdit?: () => void;
  initial: string;
  oss: boolean;
  onSave: (origin: string) => void;
  onCancel?: () => void;
}) {
  const [value, setValue] = useState(initial);
  const [invalid, setInvalid] = useState(false);
  function save() {
    const origin = cliOrigin(value);
    if (origin) onSave(origin);
    else setInvalid(true);
  }
  return (
    <>
      <ApiAddressField
        value={value}
        oss={oss}
        invalid={invalid}
        onChange={(next) => {
          // Once typing begins, a late edition response must not replace the draft.
          onBeginEdit?.();
          setValue(next);
          setInvalid(false);
        }}
        onConfirm={save}
      />
      <div className="flex gap-2">
        <Button type="button" variant="outline" size="sm" onClick={save}>{initial ? "Save" : "Review address"}</Button>
        {onCancel ? <Button type="button" variant="ghost" size="sm" onClick={onCancel}>{initial ? "Cancel edit" : "Back"}</Button> : null}
      </div>
    </>
  );
}
