import { AlertTriangle, CheckCircle2, Info, Loader2 } from "lucide-react";
import { useState, type KeyboardEvent } from "react";
import { errorMessage } from "@/lib/errors";
import { ChoiceGroup, CopyableCommand, Notice, type Tone } from "@/patterns";
import { Button } from "@/ui/button";
import { Input } from "@/ui/input";
import { Label } from "@/ui/label";
import { DAEMON_START_COMMAND, DEVICE_SETUP_COMMAND, DEVICE_UPGRADE_COMMAND } from "../model/deviceCommands";
import type { SourceExecutor } from "../model/localAgentSources";
import { canSealTokens } from "../model/sealedEntry";
import type { Source, SourceExecutionDevice } from "../model/types";
import { useCredentialCheck } from "../useCredentialCheck";
import { useTokenEntry } from "../useTokenEntry";
import type { ConfigField } from "./model/configForm";
import { deviceTokenStep, tokenEntryLine, type TokenChange, type TokenScope } from "./model/deviceToken";
import type { ChooserDevice, DeviceChoiceStep } from "./model/sourceExecutor";
import { useRemoveDevice, type DeviceChoice } from "./useDeviceChoice";

const EXECUTOR_CHOICES: Readonly<Record<SourceExecutor, { label: string; description: string }>> = {
  server: { label: "Server", description: "The server connects with the credential you enter here." },
  device: { label: "My computer", description: "Your computer connects with the credential stored on it." },
};

const DEVICE_STATES: Readonly<Record<ChooserDevice["state"], { label: string; tone: Tone }>> = {
  online: { label: "Online", tone: "ok" },
  offline: { label: "Offline", tone: "idle" },
  update_required: { label: "Needs an update", tone: "warn" },
};

const DEVICE_STEPS: Readonly<Record<NonNullable<DeviceChoiceStep>, { title: string; detail: string; command: string | null }>> = {
  set_up: {
    title: "Set up MemForge on your computer",
    detail: "Install MemForge on the computer that should run this source, then set up its daemon.",
    command: DEVICE_SETUP_COMMAND,
  },
  choose: {
    title: "Choose the computer that runs this source",
    detail: "Only the chosen computer runs this source.",
    command: null,
  },
  start: {
    title: "Start MemForge on that computer",
    detail: "The chosen computer is offline. Start its daemon, or choose another computer.",
    command: DAEMON_START_COMMAND,
  },
  update: {
    title: "Update MemForge on that computer",
    detail: "The chosen computer needs the server's MemForge version to read this source.",
    command: DEVICE_UPGRADE_COMMAND,
  },
};

/** Configure's Where it runs: Server or My computer, from the executors the type declares. */
export function WhereItRunsChoice({
  executors,
  value,
  onChange,
}: {
  executors: readonly SourceExecutor[];
  value: SourceExecutor;
  onChange: (executor: SourceExecutor) => void;
}) {
  return (
    <div className="space-y-1.5">
      <p id="source-executor-label" className="text-sm font-medium">
        Where it runs
      </p>
      <ChoiceGroup
        id="source-executor"
        aria-labelledby="source-executor-label"
        choices={executors.map((executor) => ({ value: executor, ...EXECUTOR_CHOICES[executor] }))}
        value={value}
        onValueChange={(next) => onChange(next as SourceExecutor)}
      />
    </div>
  );
}

/**
 * My computer's device choice: the chooser's own devices from their
 * reports, with name, version and state, one of which runs the Source (a
 * single device is chosen already), and the step that makes the chosen one
 * ready while it is not. Save then makes the chooser the execution owner
 * and the chosen device the execution device. `moving` says the Source runs
 * on another device now; for a type whose configuration names a folder on
 * the device, that computer's folder becomes the Source.
 */
export function DeviceChoicePanel({ choice, moving, namesDeviceFolder }: { choice: DeviceChoice; moving: boolean; namesDeviceFolder: boolean }) {
  const step = choice.step ? DEVICE_STEPS[choice.step] : null;
  return (
    <section aria-label="Your computers" className="space-y-3 rounded-lg border p-4">
      <p className="text-sm text-muted-foreground">
        {namesDeviceFolder
          ? "The chosen computer runs this source, and its folder picker opens there."
          : "The chosen computer runs this source. After you save, you enter its credential here and it is stored on that computer."}
      </p>
      {moving && namesDeviceFolder ? (
        <Notice tone="warn" icon={AlertTriangle} title="The new computer's folder becomes the source">
          Files the folder on that computer lacks are removed after its first sync.
        </Notice>
      ) : null}
      {choice.pending ? (
        <p className="flex items-center gap-2 text-sm text-muted-foreground">
          <Loader2 aria-hidden className="size-4 animate-spin" />
          Checking your computers…
        </p>
      ) : choice.error ? (
        <p role="alert" className="text-sm text-tone-danger-foreground">
          Could not read your computers: {errorMessage(choice.error)}
        </p>
      ) : (
        <>
          {choice.devices.length > 0 ? (
            <div className="space-y-1.5">
              <p id="source-device-label" className="text-sm font-medium">
                Computer
              </p>
              <ChoiceGroup
                id="source-device"
                aria-labelledby="source-device-label"
                choices={choice.devices.map((device) => ({
                  value: device.id,
                  label: device.name,
                  description: `${DEVICE_STATES[device.state].label}, runs MemForge ${device.version}`,
                }))}
                value={choice.chosen?.id ?? ""}
                onValueChange={choice.choose}
              />
            </div>
          ) : null}
          {step ? (
            <Notice tone="warn" icon={AlertTriangle} title={step.title}>
              <p>{step.detail}</p>
              {step.command ? <CopyableCommand command={step.command} /> : null}
            </Notice>
          ) : null}
          {choice.devices
            .filter((device) => device.state === "offline")
            .map((device) => (
              <OfflineDevice key={device.id} device={device} />
            ))}
        </>
      )}
    </section>
  );
}

/**
 * An offline computer of the person's, which they can remove when they no
 * longer use it. Removing it asks first, because each Source it runs shows
 * Finish setup until they choose another computer.
 */
function OfflineDevice({ device }: { device: ChooserDevice }) {
  const remove = useRemoveDevice();
  const [confirming, setConfirming] = useState(false);
  return (
    <div className="space-y-1.5 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-muted-foreground">{device.name} is offline.</span>
        {confirming ? null : (
          <Button type="button" size="xs" variant="ghost" onClick={() => setConfirming(true)}>
            Remove {device.name}
          </Button>
        )}
      </div>
      {confirming ? (
        <div className="flex flex-wrap items-center gap-2">
          <span>Remove {device.name}? Sources it runs show Finish setup until you choose another computer.</span>
          <Button type="button" size="xs" variant="destructive" disabled={remove.isPending} onClick={() => remove.mutate(device.id)}>
            Remove
          </Button>
          <Button type="button" size="xs" variant="outline" onClick={() => setConfirming(false)}>
            Keep
          </Button>
        </div>
      ) : null}
      {remove.error ? (
        <p role="alert" className="text-tone-danger-foreground">
          {errorMessage(remove.error)}
        </p>
      ) : null}
    </div>
  );
}

/** What the execution device's latest report says it lacks, in Configure's words. */
function missingFolders(device: SourceExecutionDevice): string[] {
  return device.not_ready.flatMap((reason) => (reason.kind === "location" && reason.path ? [reason.path] : []));
}

/**
 * A Source that runs on its execution device, as Configure shows it: the
 * device, and what it lacks to run the Source. A missing folder is Finish
 * setup, naming the folder and the device; a credential is stored on the
 * device, a token entered here and sealed to the device (`tokenFields`, the
 * type's secret fields the configuration shows) or a browser session the
 * Sign in action captures there with a `credential_check` job. For a token,
 * the owner sees which token the device uses and which other Sources share
 * it, and each change is labelled with what it affects (`deviceTokenStep`).
 * Whoever may change where the Source runs (`onMove`) can choose another
 * computer, which opens the device choice: Move while the device is offline,
 * Change computer otherwise. `typeLabel` is the type's display name.
 */
export function DeviceSetupStep({
  source,
  typeLabel,
  tokenFields,
  onMove,
}: {
  source: Source;
  typeLabel: string;
  tokenFields: readonly ConfigField[];
  onMove?: () => void;
}) {
  const signIn = useCredentialCheck();
  // The fields a change opened, for the token in use then: a report of another token, or another check, closes them.
  const [changing, setChanging] = useState<{ scope: TokenScope; token: string } | null>(null);
  // A change's fields close once the device stores the token, and the step says so while the token in use stays.
  const [savedFor, setSavedFor] = useState<string | null>(null);
  const device = source.execution?.device;
  if (!device) return null;
  const owner = source.ownership.viewer_is_execution_owner;
  const ready = source.connection_status?.state === "ready";
  const needsCredential = source.connection_status?.reason === "authentication";
  const entersToken = owner && device.credential === "secret";
  const folders = missingFolders(device);
  const deviceName = device.name ?? "its owner's computer";
  const token = entersToken
    ? deviceTokenStep(device, ready ? "ready" : needsCredential ? "needs_credential" : "waiting", typeLabel, deviceName)
    : null;
  const reported = `${device.token?.scope ?? "none"} ${device.token?.check ?? ""}`;
  const open = changing?.token === reported ? changing.scope : null;
  const saved = savedFor === reported;
  const change = (scope: TokenScope) => {
    setSavedFor(null);
    setChanging({ scope, token: reported });
  };
  const close = () => setChanging(null);
  const closeSaved = () => {
    setChanging(null);
    setSavedFor(reported);
  };

  return (
    <section aria-label="Your computer" className="space-y-3 rounded-lg border p-4">
      {folders.length > 0 ? (
        <Notice tone="warn" icon={AlertTriangle} title="Finish setup">
          {folders.map((folder) => (
            <p key={folder}>
              The folder <span className="font-mono">{folder}</span> is missing on {deviceName}. Create it there, or choose
              another folder.
            </p>
          ))}
        </Notice>
      ) : token ? (
        <Notice tone={token.tone} icon={token.tone === "warn" ? AlertTriangle : Info} title={token.title}>
          {token.summary}
        </Notice>
      ) : (
        <Notice
          tone={ready ? "ok" : needsCredential ? "warn" : "idle"}
          icon={needsCredential ? AlertTriangle : Info}
          title={needsCredential ? "Sign in required" : `Runs on ${deviceName}`}
        >
          {ready
            ? "Its credential is stored on that computer."
            : needsCredential
              ? `${deviceName} holds no credential for this source yet.${owner ? " Sign in below." : ""}`
              : "It syncs once that computer reports it is ready."}
        </Notice>
      )}
      {token === null ? null : open !== null ? (
        <DeviceTokenForm
          key={open}
          source={source}
          device={device}
          deviceName={deviceName}
          fields={tokenFields}
          scope={open}
          line={tokenEntryLine(device, open, typeLabel, deviceName)}
          onSaved={closeSaved}
          onCancel={close}
        />
      ) : token.entry ? (
        <DeviceTokenForm
          key={token.entry.scope}
          source={source}
          device={device}
          deviceName={deviceName}
          fields={tokenFields}
          scope={token.entry.scope}
          line={tokenEntryLine(device, token.entry.scope, typeLabel, deviceName)}
          alternative={token.entry.alternative ?? undefined}
          onAlternative={change}
        />
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          {saved ? (
            <p role="status" className="flex items-center gap-1.5 text-sm text-tone-ok-foreground">
              <CheckCircle2 aria-hidden className="size-4" />
              Saved on {deviceName}. Signed in.
            </p>
          ) : null}
          {token.changes.map((option, index) => (
            <Button
              key={option.label}
              type="button"
              size="xs"
              variant={index === 0 ? "outline" : "ghost"}
              onClick={() => change(option.scope)}
            >
              {option.label}
            </Button>
          ))}
        </div>
      )}
      {needsCredential && !entersToken ? (
        !owner ? (
          <p className="text-sm text-muted-foreground">Only the person whose computer runs this source can store its credential.</p>
        ) : (
          <div className="space-y-1.5">
            <p className="text-sm text-muted-foreground">Sign in with the browser on that computer. MemForge keeps the session there.</p>
            <Button
              type="button"
              size="sm"
              disabled={signIn.isPending}
              onClick={() => signIn.mutate({ id: source.id, type: source.type, deviceId: device.id })}
            >
              {signIn.isPending ? <Loader2 aria-hidden className="animate-spin" /> : null}
              {signIn.isPending ? "Waiting for sign-in…" : "Sign in"}
            </Button>
            {signIn.error ? (
              <p role="alert" className="text-sm text-tone-danger-foreground">
                {errorMessage(signIn.error)}
              </p>
            ) : null}
          </div>
        )
      ) : null}
      {device.state === "offline" ? (
        <div className="flex flex-wrap items-center gap-2">
          <p className="text-sm text-muted-foreground">{deviceName} is offline.</p>
          {onMove ? (
            <Button type="button" size="sm" variant="outline" onClick={onMove}>
              Move
            </Button>
          ) : null}
        </div>
      ) : onMove ? (
        <Button type="button" size="xs" variant="ghost" onClick={onMove}>
          Change computer
        </Button>
      ) : null}
    </section>
  );
}

/**
 * The fields of a token for a device Source, kept for `scope`: the site's
 * token or the Source's own, as `line` says. Save to <device> seals the
 * token in this page to a one-time key of that computer, which signs in to
 * the provider with it and stores it only when the provider accepts it; a
 * token the provider refuses leaves the stored one as it was. Entering a
 * token needs a secure page, which is what WebCrypto requires.
 * `alternative` offers the other scope beside fields opened at once, through
 * `onAlternative`; `onSaved` and `onCancel` close fields a change opened.
 */
function DeviceTokenForm({
  source,
  device,
  deviceName,
  fields,
  scope,
  line,
  alternative,
  onAlternative,
  onSaved,
  onCancel,
}: {
  source: Source;
  device: SourceExecutionDevice;
  deviceName: string;
  fields: readonly ConfigField[];
  scope: TokenScope;
  line: string;
  alternative?: TokenChange;
  onAlternative?: (scope: TokenScope) => void;
  onSaved?: () => void;
  onCancel?: () => void;
}) {
  const entry = useTokenEntry();
  const [values, setValues] = useState<Record<string, string>>({});
  const site = device.credential_site ?? null;
  const missing = fields.filter((field) => field.required && !(values[field.key] ?? "").trim());
  const reachable = device.state === "online";

  if (!canSealTokens()) {
    return (
      <Notice tone="warn" icon={AlertTriangle} title="Entering a token needs HTTPS">
        Open MemForge over HTTPS, or on this computer's loopback address, to enter the token.
      </Notice>
    );
  }

  const canSave = !entry.isPending && missing.length === 0 && reachable;

  function save() {
    const secrets = Object.fromEntries(Object.entries(values).filter(([, value]) => value.trim()));
    setValues({});
    entry.save({ sourceId: source.id, sourceType: source.type, deviceId: device.id, site, scope }, secrets, onSaved);
  }

  /** Enter saves the token, and never submits the Source's form around the step. */
  function saveOnEnter(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key !== "Enter") return;
    event.preventDefault();
    if (canSave) save();
  }

  return (
    // A group, not a form: the step sits inside the Source's form, and a nested form's submit would also submit that one.
    <div role="group" aria-label="Token" className="space-y-3">
      {fields.map((field) => (
        <div key={field.key} className="space-y-1.5">
          <Label htmlFor={`device-token-${field.key}`}>{field.label}</Label>
          <Input
            id={`device-token-${field.key}`}
            type="password"
            autoComplete="new-password"
            value={values[field.key] ?? ""}
            onChange={(event) => setValues((current) => ({ ...current, [field.key]: event.target.value }))}
            onKeyDown={saveOnEnter}
          />
        </div>
      ))}
      <p className="text-sm text-muted-foreground">{line}</p>
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" size="sm" disabled={!canSave} onClick={save}>
          {entry.isPending ? <Loader2 aria-hidden className="animate-spin" /> : null}
          {entry.isPending ? (entry.stage === "key" ? `Waiting for ${deviceName}…` : "Checking the token…") : `Save to ${deviceName}`}
        </Button>
        {onCancel && !entry.isPending ? (
          <Button type="button" size="sm" variant="ghost" onClick={onCancel}>
            Cancel
          </Button>
        ) : null}
        {alternative && onAlternative && !entry.isPending ? (
          <Button type="button" size="sm" variant="ghost" onClick={() => onAlternative(alternative.scope)}>
            {alternative.label}
          </Button>
        ) : null}
        {!reachable ? <span className="text-sm text-muted-foreground">{deviceName} must be online and up to date.</span> : null}
      </div>
      {entry.isSuccess ? (
        <Notice tone="ok" icon={CheckCircle2} title={`Saved on ${deviceName}`}>
          Signed in. The token stays on that computer.
        </Notice>
      ) : null}
      {entry.error ? (
        <p role="alert" className="text-sm text-tone-danger-foreground">
          {errorMessage(entry.error)}
        </p>
      ) : null}
    </div>
  );
}
