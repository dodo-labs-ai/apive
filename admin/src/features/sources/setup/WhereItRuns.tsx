import { AlertTriangle, CheckCircle2, Info, Laptop, Loader2 } from "lucide-react";
import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { cn } from "@/lib/cn";
import { errorMessage } from "@/lib/errors";
import { ChoiceGroup, CopyableCommand, FormField, Notice, StatusBadge, toneText, type Tone } from "@/patterns";
import { Button } from "@/ui/button";
import { Input } from "@/ui/input";
import { Label } from "@/ui/label";
import { RadioGroup, RadioGroupItem } from "@/ui/radio-group";
import { browserRemedy, browserRequirement } from "../model/browserCapability";
import { DAEMON_START_COMMAND, DAEMON_STATUS_COMMAND, DEVICE_UPGRADE_COMMAND } from "../model/deviceCommands";
import type { SourceExecutor } from "../model/localAgentSources";
import { canSealTokens } from "../model/sealedEntry";
import type { Source, SourceExecutionDevice } from "../model/types";
import { credentialFailure, useCredentialCheck } from "../useCredentialCheck";
import { useTokenEntry } from "../useTokenEntry";
import { LocalSyncSetup } from "./LocalSyncSetup";
import type { ConfigField } from "./model/configForm";
import {
  deviceTokenStep,
  reportedTokenPlace,
  tokenEntryLine,
  tokenScopes,
  type EnteredToken,
  type TokenPlace,
  type TokenScope,
  type TokenScopeOption,
  type TokenStep,
} from "./model/deviceToken";
import type { ChooserDevice, DeviceChoiceStep } from "./model/sourceExecutor";
import { useRemoveDevice, type DeviceChoice } from "./useDeviceChoice";

// Each choice names what it affects: where the credential lives for a type that signs in, else whose network reads.
const EXECUTOR_CHOICES: Readonly<Record<"signsIn" | "reads", Readonly<Record<SourceExecutor, { label: string; description: string }>>>> = {
  signsIn: {
    server: { label: "Apive server", description: "The server connects with the credential you enter here." },
    device: { label: "Local sync", description: "Your computer connects with the credential stored on it." },
  },
  reads: {
    server: { label: "Apive server", description: "Use your existing Apive server to read the site." },
    device: { label: "Local sync", description: "Use your computer when only its network can reach the site." },
  },
};

const DEVICE_STATES: Readonly<Record<ChooserDevice["state"], { label: string; tone: Tone }>> = {
  online: { label: "Online", tone: "ok" },
  offline: { label: "Offline", tone: "idle" },
  update_required: { label: "Needs an update", tone: "warn" },
};

const DEVICE_STEPS: Readonly<Record<Exclude<DeviceChoiceStep, "set_up" | null>, { title: string; detail: string; command: string | null }>> = {
  choose: {
    title: "Choose the computer that runs this source",
    detail: "Only the chosen computer runs this source.",
    command: null,
  },
  start: {
    title: "Start Apive on that computer",
    detail: "Wake the chosen computer and check local sync. Start the service if it is stopped.",
    command: DAEMON_START_COMMAND,
  },
  update: {
    title: "Update Apive on that computer",
    detail: "The chosen computer needs the server's Apive version to read this source.",
    command: DEVICE_UPGRADE_COMMAND,
  },
};

/**
 * Configure's Where it runs: Server or My computer, from the executors the type declares; `disabled` while a save
 * enters a token on the chosen computer. `signsIn` says the type has a credential, which each choice says where it
 * lives; a type without one, as a documentation website, says which network reads the site.
 */
export function WhereItRunsChoice({
  executors,
  value,
  signsIn,
  disabled = false,
  onChange,
}: {
  executors: readonly SourceExecutor[];
  value: SourceExecutor;
  signsIn: boolean;
  disabled?: boolean;
  onChange: (executor: SourceExecutor) => void;
}) {
  const descriptions = EXECUTOR_CHOICES[signsIn ? "signsIn" : "reads"];
  return (
    <div className="space-y-1.5">
      <p id="source-executor-label" className="text-sm font-medium">
        Where it runs
      </p>
      <ChoiceGroup
        id="source-executor"
        aria-labelledby="source-executor-label"
        choices={executors.map((executor) => ({ value: executor, ...descriptions[executor] }))}
        value={value}
        disabled={disabled}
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
 * and the chosen device the execution device, which keeps the Source's
 * credential when its type has one. `moving` says the Source runs on another device now; for a
 * type whose configuration names a folder on the device, that computer's
 * folder becomes the Source. `onCancel` keeps the computer chosen before the
 * choice opened.
 */
export function DeviceChoicePanel({
  choice,
  moving,
  namesDeviceFolder,
  credential,
  onCancel,
}: {
  choice: DeviceChoice;
  moving: boolean;
  namesDeviceFolder: boolean;
  credential: SourceExecutionDevice["credential"] | null;
  onCancel?: () => void;
}) {
  const step = choice.step && choice.step !== "set_up" ? DEVICE_STEPS[choice.step] : null;
  return (
    <section aria-label="Your computers" className="space-y-3 rounded-lg border p-4">
      {choice.step === "set_up" ? null : <p className="text-sm text-muted-foreground">
        {namesDeviceFolder
          ? "The chosen computer runs this source, and its folder picker opens there."
          : credential
            ? "The chosen computer runs this source and keeps its credential."
            : "The chosen computer runs this source."}
      </p>}
      {moving && namesDeviceFolder ? (
        <Notice tone="warn" icon={AlertTriangle} title="The new computer's folder becomes the source">
          Files missing from the new folder are removed from the index after its first sync.
        </Notice>
      ) : null}
      {choice.step === "set_up" ? (
        <div hidden={!!choice.error}>
          <LocalSyncSetup folder={namesDeviceFolder} />
        </div>
      ) : null}
      {choice.pending ? (
        <p className="flex items-center gap-2 text-sm text-muted-foreground">
          <Loader2 aria-hidden className="size-4 animate-spin" />
          Checking your computers…
        </p>
      ) : choice.error ? (
        <div className="space-y-2">
          <p role="alert" className="text-sm text-tone-danger-foreground">Could not check your computers.</p>
          <Button type="button" size="sm" variant="outline" onClick={choice.retry}>Try again</Button>
        </div>
      ) : choice.step === "set_up" ? null : (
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
                  description: `${DEVICE_STATES[device.state].label}, runs Apive ${device.version}`,
                }))}
                value={choice.chosen?.id ?? ""}
                onValueChange={choice.choose}
              />
            </div>
          ) : null}
          {step ? (
            <div className="space-y-2 text-sm">
              <h3 className="font-medium">{step.title}</h3>
              <p>{step.detail}</p>
              {choice.step === "start" ? <code>{DAEMON_STATUS_COMMAND}</code> : null}
              {step.command ? <CopyableCommand command={step.command} /> : null}
            </div>
          ) : null}
          {choice.chosen && !step && credential === "browser_session" ? <BrowserSetupLine device={choice.chosen} /> : null}
          <AddComputer key={choice.devices.length} />
          {choice.devices
            .filter((device) => device.state === "offline")
            .map((device) => (
              <OfflineDevice key={device.id} device={device} />
            ))}
        </>
      )}
      {onCancel ? (
        <div>
          <Button type="button" size="sm" variant="ghost" onClick={onCancel}>
            Cancel
          </Button>
        </div>
      ) : null}
    </section>
  );
}

/** A new registration closes the instructions and leaves the actual device choice to the owner. */
function AddComputer() {
  const [adding, setAdding] = useState(false);
  return (
    <>
      <Button type="button" variant="ghost" size="sm" aria-expanded={adding} onClick={() => setAdding(!adding)}>
        {adding ? "Hide setup" : "Connect another computer"}
      </Button>
      {adding ? <LocalSyncSetup additional /> : null}
    </>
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
          <span>Remove {device.name}? Sources it runs show Finish setup until you choose another computer. Removing the record leaves the service installed. Use <code>apive daemon stop</code> to stop it or <code>apive daemon uninstall</code> to remove it. A running service will reconnect.</span>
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
 * The credential's one status inside the device card: the state's icon in its color and the state's words, then
 * what it means in the hint style. A card already groups the device, so its status is a line, never a nested notice.
 */
function StatusLine({ title, summary, tone }: { title: string; summary: string; tone: Tone }) {
  const Icon = tone === "ok" ? CheckCircle2 : tone === "warn" || tone === "danger" ? AlertTriangle : Info;
  return (
    <div role="status" className="space-y-1">
      <p className={cn("flex items-center gap-1.5 text-sm", tone === "warn" || tone === "danger" ? toneText[tone] : undefined)}>
        <Icon aria-hidden className={cn("size-4 shrink-0", toneText[tone])} />
        {title}
      </p>
      <p className="text-xs text-muted-foreground">{summary}</p>
    </div>
  );
}

/** The token a device reports for the Source: fields a change opened stay open until it changes. */
function tokenReport(device: SourceExecutionDevice | null | undefined): string {
  return `${device?.token?.scope ?? "none"} ${device?.token?.check ?? ""}`;
}

/** The token report with the Source's readiness: a token saved on this page shows as saved until it changes. */
function readinessReport(source: Source): string {
  return `${tokenReport(source.execution?.device)} ${source.connection_status?.state ?? ""} ${source.connection_status?.reason ?? ""}`;
}

/**
 * A computer as one card, for it is an object of its own: a tinted header naming it with its state and, for whoever
 * may change where the Source runs (`onChangeComputer`), Change computer, over a body holding what the Source needs
 * there.
 */
function DeviceCard({
  name,
  state,
  onChangeComputer,
  children,
}: {
  name: string;
  state: ChooserDevice["state"];
  onChangeComputer?: () => void;
  children: ReactNode;
}) {
  return (
    <section aria-label="Your computer" className="overflow-hidden rounded-xl border bg-card">
      <div className="flex flex-wrap items-center gap-2 border-b bg-muted/60 px-4 py-2.5">
        <Laptop aria-hidden className="size-4 text-muted-foreground" />
        <span className="text-sm font-medium">{name}</span>
        <StatusBadge tone={DEVICE_STATES[state].tone}>{DEVICE_STATES[state].label}</StatusBadge>
        {onChangeComputer ? (
          <Button type="button" size="sm" variant="ghost" className="ml-auto" onClick={onChangeComputer}>
            Change computer
          </Button>
        ) : null}
      </div>
      <div className="space-y-3 px-4 py-4">{children}</div>
    </section>
  );
}

/**
 * A Source that runs on its execution device, as Configure shows it after
 * the type's own fields, where a server Source shows its credential: one
 * card for the device. Its header names the device and its state and, for
 * whoever may change where the Source runs (`onChangeComputer`), offers
 * Change computer, which opens the device choice in its place. Its body holds
 * the credential: one status line, then one action or the token fields. A
 * missing folder is Finish setup, naming the folder; a credential is stored
 * on the device, a token entered here and sealed to the device
 * (`tokenFields`, the type's secret fields the configuration shows) or a
 * browser session the Sign in action captures there with a
 * `credential_check` job. For a token, the owner sees which token the device
 * uses and which other Sources share it (`deviceTokenStep`), and the fields
 * ask what it is used for. Once a token is saved, focus moves to the status,
 * since the fields it was typed in close. `entered` is a token Save changes
 * entered as the Source moved to this device, shown as Save token's own
 * result: Token saved, or its refusal over open fields; `onEnteredShown` hands
 * it back once shown, so a later mount shows what the device reports.
 * `typeLabel` is the type's display name.
 */
export function DeviceSetupStep({
  source,
  typeLabel,
  credential: method,
  tokenFields,
  entered = null,
  onEnteredShown,
  onChangeComputer,
}: {
  source: Source;
  typeLabel: string;
  credential: SourceExecutionDevice["credential"] | null;
  tokenFields: readonly ConfigField[];
  entered?: EnteredToken | null;
  onEnteredShown?: () => void;
  onChangeComputer?: () => void;
}) {
  const status = useRef<HTMLDivElement>(null);
  // The fields a change opened, for the token in use then: a report of another token, or another check, closes them.
  const [changing, setChanging] = useState<{ scope: TokenScope; token: string } | null>(() =>
    entered?.refusal ? { scope: entered.scope, token: tokenReport(source.execution?.device) } : null,
  );
  // The scope of a token this page saved, for the report then: the step shows it until the token or the readiness changes.
  const [savedFor, setSavedFor] = useState<{ scope: TokenScope; report: string } | null>(() =>
    entered && !entered.refusal ? { scope: entered.scope, report: readinessReport(source) } : null,
  );
  // Why the token Save changes entered was not stored, for the token in use then: shown at the fields until the owner
  // closes them, opens them anew or saves again, or a report of another token or another check arrives.
  const [refusalFor, setRefusal] = useState<{ message: string; token: string } | null>(() =>
    entered?.refusal ? { message: entered.refusal, token: tokenReport(source.execution?.device) } : null,
  );
  useEffect(() => {
    if (entered) onEnteredShown?.();
  }, [entered, onEnteredShown]);
  const device = source.execution?.device;
  if (!device) return null;
  const site = source.execution?.credential_site ?? null;
  const owner = source.ownership.viewer_is_execution_owner;
  const ready = source.connection_status?.state === "ready";
  const needsCredential = source.connection_status?.reason === "authentication";
  const entersToken = owner && device.credential === "secret";
  const folders = owner ? missingFolders(device) : [];
  const deviceName = owner && device.name ? device.name : "its owner's computer";
  const reported = tokenReport(device);
  const report = readinessReport(source);
  const saved = savedFor?.report === report ? savedFor.scope : null;
  const token = entersToken
    ? deviceTokenStep(device, site, ready ? "ready" : needsCredential ? "needs_credential" : "waiting", typeLabel, deviceName, saved)
    : null;
  const open = changing?.token === reported ? changing.scope : null;
  const refusal = refusalFor?.token === reported ? refusalFor.message : null;
  const change = (scope: TokenScope) => {
    setSavedFor(null);
    setRefusal(null);
    setChanging({ scope, token: reported });
  };
  const close = () => {
    setChanging(null);
    setRefusal(null);
  };
  const closeSaved = (scope: TokenScope) => {
    setChanging(null);
    setRefusal(null);
    setSavedFor({ scope, report });
    requestAnimationFrame(() => status.current?.focus());
  };
  const fieldsScope = open ?? token?.entry ?? null;
  const tokenLabel = tokenFields[0]?.label ?? "Token";
  // Another member sees what a token Source lacks in the token's own words, as its row names it.
  const credentialTitle = device.credential === "secret" ? "Token required" : "Sign-in required";
  const credentialNoun = device.credential === "secret" ? "token" : "credential";
  // The body's label names what it is about: the folder a missing one blocks, else the credential.
  const bodyLabel = folders.length > 0 ? "Folder" : method === "secret" ? tokenLabel : "Sign-in";
  // Open token fields carry the credential's label themselves.
  const showsFields = folders.length === 0 && token !== null && fieldsScope !== null && canSealTokens();

  const credential = (): ReactNode => {
    if (folders.length > 0) {
      return (
        <StatusLine
          title="Finish setup"
          summary={folders
            .map((folder) => `The folder ${folder} is missing on ${deviceName}. Create it there, or choose another folder.`)
            .join(" ")}
          tone="warn"
        />
      );
    }
    if (owner && method === "browser_session") {
      return (
        <DeviceBrowserSession
          key={JSON.stringify([device.id, source.connection_status?.state, source.connection_status?.reason])}
          source={source}
          device={device}
          focusStatus={() => status.current?.focus()}
        />
      );
    }
    if (owner && method === "secret" && device.credential === "browser_session") {
      return <StatusLine tone="idle" title="Save the sign-in method" summary="Save changes before entering a token on this computer." />;
    }
    if (token !== null) {
      const fields =
        fieldsScope !== null ? (
          <DeviceTokenForm
            key={fieldsScope}
            source={source}
            device={device}
            site={site}
            deviceName={deviceName}
            typeLabel={typeLabel}
            fields={tokenFields}
            scope={fieldsScope}
            refusal={refusal}
            onSaved={closeSaved}
            onCancel={open !== null && token.entry === null ? close : undefined}
          />
        ) : null;
      return (
        <>
          {/* Changing a settled token opens the fields in its status's place. */}
          {token.settled && showsFields ? null : <StatusLine title={token.title} summary={token.summary} tone={token.tone} />}
          {fields ??
            (token.change && !canSealTokens() ? (
              <HttpsHint />
            ) : token.change ? (
              <div>
                <Button type="button" size="sm" variant="outline" onClick={() => change(token.change!.scope)}>
                  {token.change.label}
                </Button>
              </div>
            ) : null)}
        </>
      );
    }
    if (ready) return <StatusLine title="Ready to sync" summary="Its credential is stored on that computer." tone="ok" />;
    return (
      <StatusLine
        title={needsCredential ? credentialTitle : `Waiting for ${deviceName}`}
        summary={needsCredential
          ? `Only the person whose computer runs this source can store its ${credentialNoun}.`
          : "This source syncs once that computer reports it is ready."}
        tone={needsCredential ? "warn" : "idle"}
      />
    );
  };

  return (
    <DeviceCard name={deviceName} state={device.state} onChangeComputer={onChangeComputer}>
      {showsFields ? null : <p className="text-sm leading-none font-medium">{bodyLabel}</p>}
      <div ref={status} tabIndex={-1} className="space-y-3 outline-none">
        {credential()}
      </div>
    </DeviceCard>
  );
}

function BrowserSetupLine({ device }: { device: Pick<ChooserDevice, "browser"> }) {
  const requirement = browserRequirement(device.browser, "jira");
  return requirement ? (
    <StatusLine tone="warn" title="Browser sign-in unavailable" summary={browserRemedy(requirement, device.browser?.chrome)} />
  ) : (
    <StatusLine tone="idle" title="Browser session" summary="Save the source to check the session on this computer." />
  );
}

function DeviceBrowserSession({ source, device, focusStatus }: {
  source: Source;
  device: SourceExecutionDevice;
  focusStatus: () => void;
}) {
  const signIn = useCredentialCheck();
  const requirement = browserRequirement(device.browser, "jira");
  const active = source.connection_status?.state === "ready";
  const needsSignIn = source.connection_status?.reason === "authentication" || source.connection_status?.reason === "identity_conflict";

  if (device.state !== "online") {
    const step = DEVICE_STEPS[device.state === "offline" ? "start" : "update"];
    return <StatusLine tone="warn" title={step.title} summary={`${step.detail} Run ${step.command}.`} />;
  }
  if (device.credential !== "browser_session") return <BrowserSetupLine device={device} />;

  function line() {
    if (signIn.isPending) return <StatusLine tone="idle" title="Waiting for sign-in…" summary="Finish signing in to Jira on this computer." />;
    if (active || signIn.isSuccess) {
      return requirement ? (
        <StatusLine tone="warn" title="Jira session active" summary={`This computer cannot renew the session. ${browserRemedy(requirement, device.browser?.chrome)}`} />
      ) : (
        <StatusLine tone="ok" title="Ready to sync" summary="The Jira session is stored on this computer." />
      );
    }
    if (source.connection_status?.reason === "configuration") {
      return <StatusLine tone="warn" title="Finish setup" summary="Complete the required settings for this source." />;
    }
    if (source.connection_status?.reason === "identity_conflict") {
      return <StatusLine tone="warn" title="Signed in with a different account"
        summary={requirement ? browserRemedy(requirement, device.browser?.chrome) : "Sign in with the account used to set up this source."} />;
    }
    if (requirement) return <BrowserSetupLine device={device} />;
    if (signIn.isError) return <StatusLine tone="danger" title="Could not sign in to Jira" summary={credentialFailure(signIn.error)} />;
    if (needsSignIn) {
      return <StatusLine tone="warn" title="Sign-in required" summary="Sign in with the Jira account for this source on this computer." />;
    }
    return <StatusLine tone="idle" title="Checking the Jira session…" summary="Waiting for this computer to report its session." />;
  }

  return (
    <>
      {line()}
      {needsSignIn && !signIn.isSuccess ? (
        <Button type="button" size="sm" variant="outline" disabled={!!requirement || signIn.isPending} onClick={() => {
          focusStatus();
          signIn.mutate({ id: source.id, type: source.type, deviceId: device.id });
        }}>
          {signIn.isPending ? "Waiting for sign-in…" : "Sign in"}
        </Button>
      ) : null}
    </>
  );
}

/**
 * The computer chosen in Where it runs for a Source not saved on it yet, in the place a saved device Source shows its
 * device and a server Source its token: one card, as a saved device Source's, with the computer's state and Change
 * computer while the person has another computer (`onChangeComputer`). Its body holds the type's token fields
 * (`tokenFields`), whose `values` are the form's own, so a token typed for the server stays when Where it runs changes.
 * For a configuration with a site (`place`, the site the server names for it), they ask Use it for, as a saved Source's
 * do, with `scope` chosen, the Source's own without a site; the line under them says what storing it changes for the
 * Sources there, or, while the site is still to be named, that the choice comes with it. When the computer keeps the
 * site's token (`kept`, from `chosenTokenStep`), the Source uses it once saved: the card says so with the fields
 * closed, as a saved Source on its site's token shows, and Replace token opens them (`open`, through `onReplace`), with
 * Cancel closing them again (`onCancelReplace`); fields that hold a typed token when an edit names that site stay open
 * to replace it, as they do while it is entered. Save changes saves the Source on the computer, then enters a token
 * typed in open fields there through sealed token entry with the chosen scope; empty or closed fields only move the
 * Source. While the computer is offline or needs an update, the page's submit (`submitLabel`, Save changes or Create
 * source) waits, and the card says why and how to fix it above the fields, which keep what was typed. `entering` holds
 * the fields while the entry runs.
 */
export function ChosenDeviceStep({
  device,
  typeLabel,
  credential: method,
  tokenFields,
  values,
  place,
  scope,
  kept,
  open,
  submitLabel,
  entering,
  onChange,
  onScopeChange,
  onReplace,
  onCancelReplace,
  onChangeComputer,
}: {
  device: ChooserDevice;
  typeLabel: string;
  credential: SourceExecutionDevice["credential"] | null;
  tokenFields: readonly ConfigField[];
  values: Readonly<Record<string, unknown>>;
  place: TokenPlace;
  scope: TokenScope;
  kept: TokenStep | null;
  open: boolean;
  submitLabel: string;
  entering: boolean;
  onChange: (key: string, value: string) => void;
  onScopeChange: (scope: TokenScope) => void;
  onReplace: () => void;
  onCancelReplace: () => void;
  onChangeComputer?: () => void;
}) {
  const status = useRef<HTMLDivElement>(null);
  const waiting = device.state === "online" ? null : DEVICE_STEPS[device.state === "offline" ? "start" : "update"];
  const cancelReplace = () => {
    onCancelReplace();
    requestAnimationFrame(() => status.current?.focus());
  };
  const body = (): ReactNode => {
    if (method === "browser_session") return waiting ? null : <BrowserSetupLine device={device} />;
    if (tokenFields.length === 0) {
      return <p className="text-xs text-muted-foreground">After you save, this card shows what {device.name} needs to sync this source.</p>;
    }
    if (kept !== null && !open) {
      return (
        <>
          <p className="text-sm leading-none font-medium">{tokenFields[0]!.label}</p>
          <div ref={status} tabIndex={-1} className="space-y-3 outline-none">
            <StatusLine title={kept.title} summary={kept.summary} tone={kept.tone} />
            {!canSealTokens() ? (
              <HttpsHint />
            ) : kept.change ? (
              <div>
                <Button type="button" size="sm" variant="outline" onClick={onReplace}>
                  {kept.change.label}
                </Button>
              </div>
            ) : null}
          </div>
        </>
      );
    }
    if (!canSealTokens()) {
      return (
        <>
          <p className="text-sm leading-none font-medium">{tokenFields[0]!.label}</p>
          <HttpsHint />
        </>
      );
    }
    return (
      <div role="group" aria-label="Token" className="space-y-3">
        <TokenFields
          fields={tokenFields}
          values={values}
          disabled={entering}
          onChange={onChange}
          scopes={tokenScopes(place.site, typeLabel)}
          scope={scope}
          onScopeChange={onScopeChange}
          line={tokenEntryLine(place, scope, device.name, typeLabel)}
        />
        {kept !== null && !entering ? (
          <div>
            <Button type="button" size="sm" variant="ghost" onClick={cancelReplace}>
              Cancel
            </Button>
          </div>
        ) : null}
      </div>
    );
  };
  return (
    <DeviceCard name={device.name} state={device.state} onChangeComputer={entering ? undefined : onChangeComputer}>
      {waiting ? (
        <div className="space-y-2">
          <StatusLine
            title={waiting.title}
            summary={
              device.state === "offline"
                ? `${submitLabel} waits until ${device.name} is online. Check local sync with ${DAEMON_STATUS_COMMAND}. Start it if stopped.`
                : `${submitLabel} waits until ${device.name} runs this server's Apive version. Run this on that computer to update it.`
            }
            tone="warn"
          />
          {waiting.command ? <CopyableCommand command={waiting.command} /> : null}
        </div>
      ) : null}
      {body()}
    </DeviceCard>
  );
}

/**
 * What stands for the token fields and their opening action on a page that cannot seal a token: a hint, not a notice,
 * since the step's status already says how the token stands.
 */
function HttpsHint() {
  return (
    <p className="text-xs text-muted-foreground">
      Entering a token needs HTTPS. Open Apive over HTTPS, or on this computer's loopback address, to enter it.
    </p>
  );
}

/** The line under the token fields that says where the token is kept, which describes each field. */
const SCOPE_LINE_ID = "device-token-scope";
/** The label of the scope choice above that line. */
const SCOPE_LABEL_ID = "device-token-scope-label";

/**
 * A device token's fields, then, for a token that can be kept for a site (`scopes`), Use it for, starting with `scope`,
 * and the line that says where the token is kept and what storing it changes (`line`), under the choice or, without
 * one, under the last field. Changing the scope keeps what was typed. `missing` names the fields that show their
 * required error; `disabled` holds the fields and the choice while a token is entered. The token fields of a Source on
 * its device and of the computer chosen before it runs there both draw them.
 */
function TokenFields({
  fields,
  values,
  missing = new Set(),
  disabled,
  onChange,
  onKeyDown,
  scopes,
  scope,
  onScopeChange,
  line,
}: {
  fields: readonly ConfigField[];
  values: Readonly<Record<string, unknown>>;
  missing?: ReadonlySet<string>;
  disabled: boolean;
  onChange: (key: string, value: string) => void;
  onKeyDown?: (event: KeyboardEvent<HTMLInputElement>) => void;
  scopes: readonly TokenScopeOption[];
  scope: TokenScope;
  onScopeChange: (scope: TokenScope) => void;
  line: string;
}) {
  return (
    <>
      {fields.map((field, index) => {
        const id = `device-token-${field.key}`;
        const error = missing.has(field.key) ? `${field.label} is required.` : undefined;
        const last = index === fields.length - 1;
        const value = values[field.key];
        return (
          <FormField
            key={field.key}
            label={field.label}
            htmlFor={id}
            error={error}
            errorId={`${id}-error`}
            hint={last && scopes.length === 0 ? line : null}
            hintId={last && scopes.length === 0 ? SCOPE_LINE_ID : undefined}
          >
            <Input
              id={id}
              type="password"
              autoComplete="new-password"
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? `${id}-error ${SCOPE_LINE_ID}` : SCOPE_LINE_ID}
              disabled={disabled}
              value={typeof value === "string" ? value : ""}
              onChange={(event) => onChange(field.key, event.target.value)}
              onKeyDown={onKeyDown}
            />
          </FormField>
        );
      })}
      {scopes.length > 0 ? (
        <div className="space-y-2">
          <p id={SCOPE_LABEL_ID} className="text-sm leading-none font-medium">
            Use it for
          </p>
          <RadioGroup
            aria-labelledby={SCOPE_LABEL_ID}
            aria-describedby={SCOPE_LINE_ID}
            value={scope}
            onValueChange={(value) => onScopeChange(value as TokenScope)}
            disabled={disabled}
          >
            {scopes.map((option) => (
              <Label key={option.scope} className="font-normal">
                <RadioGroupItem value={option.scope} />
                {option.label}
              </Label>
            ))}
          </RadioGroup>
          <p id={SCOPE_LINE_ID} className="text-xs text-muted-foreground">
            {line}
          </p>
        </div>
      ) : null}
    </>
  );
}

/**
 * The fields of a token for a device Source. With a site they offer its
 * scope, the site's token or the Source's own, starting with `scope`; the
 * line under them says what storing it changes for other Sources. Save
 * token seals the token in this page to a one-time key of that computer,
 * which signs in to the provider with it and stores it only when the
 * provider accepts it; a token the provider refuses leaves the stored one as
 * it was, and its refusal shows above the buttons. Save token stays enabled
 * with an empty field and then asks for the value at the field; it is
 * disabled only while the entry runs or the computer cannot take it, which
 * the row then says. Entering a token needs a secure page, which is what
 * WebCrypto requires. `refusal` says why a token entered before was not
 * stored, until Save token runs again. `onSaved` runs with the stored scope
 * once the computer stores the token, and `onCancel` closes fields a change
 * opened.
 */
function DeviceTokenForm({
  source,
  device,
  site,
  deviceName,
  typeLabel,
  fields,
  scope: initialScope,
  refusal,
  onSaved,
  onCancel,
}: {
  source: Source;
  device: SourceExecutionDevice;
  /** The Source's site, its `execution.credential_site`. */
  site: string | null;
  deviceName: string;
  typeLabel: string;
  fields: readonly ConfigField[];
  scope: TokenScope;
  refusal: string | null;
  onSaved: (scope: TokenScope) => void;
  onCancel?: () => void;
}) {
  const [scope, setScope] = useState<TokenScope>(initialScope);
  const place = reportedTokenPlace(device, site);
  const scopes = tokenScopes(place.site, typeLabel);
  const line = tokenEntryLine(place, scope, deviceName, typeLabel);
  const entry = useTokenEntry();
  const [values, setValues] = useState<Record<string, string>>({});
  const [tried, setTried] = useState(false);
  const missing = new Set(fields.filter((field) => field.required && !(values[field.key] ?? "").trim()).map((field) => field.key));
  const reachable = device.state === "online";
  const failure = entry.error ? errorMessage(entry.error) : entry.isIdle ? refusal : null;

  if (!canSealTokens()) return <HttpsHint />;

  function save() {
    if (entry.isPending || !reachable) return;
    if (missing.size > 0) {
      setTried(true);
      return;
    }
    const secrets = Object.fromEntries(Object.entries(values).filter(([, value]) => value.trim()));
    setValues({});
    setTried(false);
    entry.save({ sourceId: source.id, sourceType: source.type, deviceId: device.id, site: place.site, scope }, secrets, { onSaved: () => onSaved(scope) });
  }

  /** Enter saves the token, and never submits the Source's form around the step. */
  function saveOnEnter(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key !== "Enter") return;
    event.preventDefault();
    save();
  }

  return (
    // A group, not a form: the step sits inside the Source's form, and a nested form's submit would also submit that one.
    <div role="group" aria-label="Token" className="space-y-3">
      <TokenFields
        fields={fields}
        values={values}
        missing={tried ? missing : undefined}
        disabled={entry.isPending}
        onChange={(key, value) => setValues((current) => ({ ...current, [key]: value }))}
        onKeyDown={saveOnEnter}
        scopes={scopes}
        scope={scope}
        onScopeChange={setScope}
        line={line}
      />
      {failure ? (
        <p role="alert" className="text-xs text-tone-danger-foreground">
          {failure}
        </p>
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" size="sm" variant="outline" disabled={entry.isPending || !reachable} onClick={save}>
          {entry.isPending ? <Loader2 aria-hidden className="animate-spin" /> : null}
          {entry.isPending ? (entry.stage === "key" ? `Waiting for ${deviceName}…` : "Checking the token…") : "Save token"}
        </Button>
        {onCancel && !entry.isPending ? (
          <Button type="button" size="sm" variant="ghost" onClick={onCancel}>
            Cancel
          </Button>
        ) : null}
        {!reachable ? <span className="text-xs text-muted-foreground">{deviceName} must be online and up to date.</span> : null}
      </div>
    </div>
  );
}
