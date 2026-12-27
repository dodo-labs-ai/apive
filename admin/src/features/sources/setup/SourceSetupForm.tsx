import { AlertTriangle, Info, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, useLocation, useNavigate, useSearchParams, type Blocker } from "react-router-dom";
import { toast } from "sonner";
import { useProjects, useSharedWorkspace, type components } from "@/api";
import { errorMessage } from "@/lib/errors";
import {
  repositorySetupOf,
  repositorySetupPath,
  SOURCE_SETTINGS_STEP_PARAM,
  SOURCES_PATH,
  sourceSettingsPath,
} from "@/lib/paths";
import {
  Notice,
  PropertyList,
  ReadOnlyValue,
  SectionNav,
  StepRail,
  useUnsavedChangesGuard,
  type Property,
  type RailStep,
} from "@/patterns";
import { Button } from "@/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/ui/dialog";
import { sourceExecutor, type SourceExecutor } from "../model/localAgentSources";
import { sourceProjectBinding } from "../model/projectBinding";
import { canSealTokens } from "../model/sealedEntry";
import { accessChoiceLabel, canChangeSourceAccess, type AccessPolicy } from "../model/sourceAccess";
import { scopeChangeErrorMessage } from "../model/sourceScopeTransition";
import type { Source } from "../model/types";
import { useTokenEntry } from "../useTokenEntry";
import {
  useChangeSourceExecutor,
  useConfigCheck,
  useCreateSource,
  useCheckSetup,
  useDebouncedScopeChangePreview,
  useReadSources,
  useUpdateSource,
  type CreateSourceBody,
  type FirstSync,
  type UpdateSourceBody,
} from "./api";
import { CheckSetupPanel } from "./CheckSetupPanel";
import { ConfigGroupFields } from "./ConfigGroupFields";
import { offersCheckSetup } from "./model/checkSetup";
import {
  chosenTokenPlace,
  chosenTokenStep,
  siteHost,
  type EnteredToken,
  type TokenPlace,
  type TokenScope,
  type TokenStep,
} from "./model/deviceToken";
import {
  comparisonString,
  defaultValues,
  displayValue,
  formSchema,
  missingRequired,
  reconcileHiddenChoices,
  serializeConfig,
  visibleFields,
  type ConfigField,
  type ConfigFormState,
  type ConfigGroup,
  type ConfigSchema,
  type ConfigValues,
  type FieldValue,
  type ServerConfig,
} from "./model/configForm";
import {
  fixedProjectBinding,
  initialSchedule,
  PERSONAL_ACCESS_POLICY,
  scheduleSummary,
  type SyncSchedule,
} from "./model/details";
import { activeSyncRunOf, runningSyncOfRefusedSave } from "./model/runningSyncSave";
import { scopeChangeNotice } from "./model/scopeChangeNotice";
import { deviceFormSchema, executorChoices, type ChooserDevice } from "./model/sourceExecutor";
import { configIssuesOf, issueView, type FieldIssue } from "./model/setupIssues";
import {
  issueCountsBySection,
  sectionComplete,
  sectionFields,
  sectionOfField,
  sectionOfStep,
  sectionSummary,
  setupSections,
  type SetupSection,
  type SetupSectionKey,
} from "./model/setupSteps";
import { ACCESS_LABEL, AccessField, NameField, ProjectField, ScheduleField } from "./DetailsFields";
import { useRunningSyncSave } from "./useRunningSyncSave";
import { TeamsComputerContext } from "./teamsSession";
import { SetupDeviceContext } from "./setupDevice";
import { SetupSitePageContext } from "./setupSitePage";
import { canonicalPageUrl, DOCUMENTATION_WEBSITE, valuesFromSite } from "./model/documentationSite";
import { SiteCheckStatus } from "./SiteCheckStatus";
import { siteCheckRefuses, useSiteCheck } from "./useSiteCheck";
import { useDeviceChoice } from "./useDeviceChoice";
import { ChosenDeviceStep, DeviceChoicePanel, DeviceSetupStep, WhereItRunsChoice } from "./WhereItRuns";

type GeneMetadata = components["schemas"]["GeneMetadataResponse"];
type SavePayload = CreateSourceBody | UpdateSourceBody;

/** What a save sends, and the site the check before it named for the configuration, which a typed token is kept for. */
interface SaveRequest {
  body: SavePayload;
  site: string | null;
}

const DERIVED_NOTE = "Filled from the URL.";
const SITE_ROOT_NOTE = "Set to the site's root. The page you pasted is in Pages to sync.";
// Repository URL of a GitHub repository Source opened by a documentation site's Use the repository.
const HANDED_REPO_NOTE = "Filled from the site's check.";
const HANDED_NO_REPO_NOTE = "Enter the repository the site is published from.";
// The site check's status under Site URL, which the field names as its description.
const SITE_CHECK_STATUS_ID = `${fieldControlId("base_url")}-site-check`;
// The computer that runs the Source on My computer, which Next on a documentation website's first step waits for.
const SOURCE_COMPUTER_ID = "source-computer";
const FIXED_NOTE = "Cannot be changed after creation.";
const FIXED_HINT = "Set when the source was created.";
const OWNER_SET = "Set by the source owner";
const NAME_REQUIRED = "Name this source.";
const GITHUB_REPOSITORY = "github_repo";
const ACCESS_REQUIRED = "Choose who can use this source.";

/**
 * Where a saved Source's access changes, as the settings page states it: the
 * menu item for whoever can start a change now, the drawer while a change is
 * under way, and the owner otherwise.
 */
function accessHint(source: Source, sharedWorkspace: boolean): string {
  if (canChangeSourceAccess(source, sharedWorkspace)) {
    return "Change it with “Change who can use this source” in the source's menu.";
  }
  if (source.access_state === "changing") return "An access change is under way. Open the source on the Sources page to follow it.";
  return `${OWNER_SET}.`;
}

interface SourceSetupFormProps {
  gene: GeneMetadata;
  schema: ConfigSchema;
  /** The Source being edited; absent while one is created. */
  source?: Source;
}

/** The field issues the form itself finds before save: a visible required field without a value, a malformed number. */
function clientFieldIssues(schema: ConfigSchema, state: ConfigFormState): Record<string, string> {
  const parsed = formSchema(schema, { derived: state.derived, stored: state.stored }).safeParse(state.values);
  if (parsed.success) return {};
  const issues: Record<string, string> = {};
  for (const issue of parsed.error.issues) {
    const key = issue.path[0];
    if (typeof key === "string" && !issues[key]) issues[key] = issue.message;
  }
  return issues;
}

function sameJson(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

/** The id of a section's heading, which `?step=` moves focus to. */
function sectionHeadingId(key: SetupSectionKey): string {
  return `setup-section-${key}`;
}

/** The id of the block of the form's own notices, which takes focus when a refusal names no field to correct. */
const FORM_NOTICES_ID = "setup-form-notices";

// Where focus goes inside a control whose id is on a container, in order: a radio group's chosen radio, its first
// radio, then the first enabled control.
const FOCUS_TARGETS = [
  '[role="radio"][aria-checked="true"]',
  '[role="radio"]:not([data-disabled])',
  'button:not([disabled]), input:not([disabled]):not([type="hidden"]):not([aria-hidden="true"]), select:not([disabled]), textarea:not([disabled]), [tabindex="0"]',
];

/**
 * The element that takes focus for the one an id names: itself when it can take focus, such as an input or a heading
 * with `tabIndex`; else the control inside it, such as a radio group's chosen radio; else its form's first heading.
 */
function focusTarget(element: HTMLElement): HTMLElement | null {
  if (element.hasAttribute("tabindex") || element.tabIndex >= 0) return element;
  for (const selector of FOCUS_TARGETS) {
    const inner = element.querySelector<HTMLElement>(selector);
    if (inner) return inner;
  }
  return element.closest("form")?.querySelector<HTMLElement>("h2[tabindex]") ?? null;
}

/** The nearest ancestor of `element` that scrolls its content, such as the app's main column; none when the page itself scrolls. */
function scrollingAncestor(element: HTMLElement): HTMLElement | null {
  for (let parent = element.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
    const { overflowY } = getComputedStyle(parent);
    if (overflowY === "auto" || overflowY === "scroll") return parent;
  }
  return null;
}

/** The id of a configuration field's control (`ConfigFieldControl`). */
function fieldControlId(key: string): string {
  return `config-${key}`;
}

/** A value that cannot be changed, as the settings page shows it. */
function fixedValue(field: ConfigField, state: ConfigFormState): string {
  const value = displayValue(field, state);
  return Array.isArray(value) ? value.join(", ") : String(value);
}

/** What the page leaves for once saved, and the token result it hands a new Source's settings. */
interface SavedPage {
  to: string;
  state?: { enteredToken: EnteredToken };
  firstSync?: FirstSync;
}

const firstSyncNotices = {
  started: ["success", "Its first sync started."],
  active: ["success", "A sync is already in progress."],
  completed: ["success", "Its first sync completed."],
  partial: ["error", "The first sync finished with issues. Check Last sync for details."],
  stopped: ["error", "The first sync stopped. Choose Sync now to start again."],
  failed: ["error", "The first sync failed. Check Last sync for details."],
  refused: ["error", "The first sync was refused. Check the source and choose Sync now."],
  unconfirmed: ["error", "Could not confirm the first sync. Check Last sync before choosing Sync now."],
} as const satisfies Record<FirstSync, readonly ["success" | "error", string]>;

function showSaveNotice(name: string, editing: boolean, firstSync?: FirstSync) {
  if (!firstSync) {
    toast.success(editing ? `${name} saved` : `${name} created`);
    return;
  }
  const [tone, message] = firstSyncNotices[firstSync];
  toast[tone](`${name} created. ${message}`);
}

/** What a save sends that the page compares its fields with to tell what is unsaved. */
interface SavedSettings {
  name: string;
  values: ConfigValues;
  config: Record<string, unknown>;
  projectKey: string | null;
  schedule: SyncSchedule;
}

/** The token result a create handed to this page, which opens on the new Source's settings. */
function enteredTokenOf(state: unknown): EnteredToken | null {
  return (state as Partial<SavedPage["state"]> | null)?.enteredToken ?? null;
}

/**
 * Creates a Source of one type, or edits one, drawn from the type's form
 * description in three sections (`model/setupSteps.ts`): the type's
 * connection groups, its content, and Details.
 *
 * - Create shows the sections as steps, with `?step=` naming the open one.
 *   Next checks the configuration and stays while an issue is keyed to one
 *   of the step's visible fields; issues of later steps wait for their step.
 *   Create source is on Details only, so Access is always chosen first.
 *   Name follows config-check's `suggested_name` until the person edits it.
 * - Edit shows the sections as one settings page with a section nav, which
 *   marks the section in view and sections with issues; `?step=` scrolls to
 *   a section and focuses its heading. Namespace fields and Access are plain
 *   values there. Save changes, in a bar at the bottom, waits for a change;
 *   a refused save focuses the first field in error, above a summary of
 *   every issue.
 * - config-check runs when a field loses focus, when an edit page opens, on
 *   Next and before save. A derived value fills only a field nobody set;
 *   issues map onto fields, shown once a field was left, its step was left
 *   with Next, or a save was tried.
 * - On an edit page, changing a scope field previews what saving would do
 *   to the scope beside Check setup; a refused change blocks save, and save
 *   sends the scope change the page saw in progress.
 * - A save while a sync runs asks to stop it first or wait.
 * - Leaving with unsaved changes asks first.
 * - A type that runs on the server or a device shows Where it runs in its
 *   connection section, after the namespace fields. On My computer the
 *   configuration holds no secret, and the person chooses which of their
 *   devices runs the Source (a single device is chosen already); save waits
 *   while the chosen device is offline or needs an update. The device
 *   follows the section's fields, where a server Source shows its
 *   credential, as one card. Before the Source runs on it, the chosen
 *   computer's card shows its state, says why save waits while it is not
 *   online, and holds the type's token fields, which share their values with
 *   the server's, with Use it for once the server names the configuration's
 *   site (config-check's `credential_site`, or a saved Source's
 *   `execution.credential_site` until the form has an answer), and Change
 *   computer while the person has another. When the server reports that the
 *   computer keeps the site's token, the card says the Source uses it once
 *   saved, with the fields closed until Replace token opens them; open
 *   fields that hold a typed token when an edit names that site stay open to
 *   replace it. A token typed there is kept only in the page until save,
 *   which saves the Source on that computer and enters the token there
 *   through sealed token entry, with the scope chosen for the site the check
 *   before save names; Where it runs and the fields hold while it does. When
 *   that check names a site the card did not show while a token is typed,
 *   save opens the connection section instead, where the card shows the site
 *   to choose Use it for with. An edit that moved the Source before its other
 *   settings were refused still enters the token there.
 * - A save that puts a Source of a type that signs in on a computer, by a
 *   move or a create, ends on the Source's connection section, whose device
 *   step shows what the Source needs there: the entered token's result, or
 *   the device's report. So does a save while such a token is still entered;
 *   any other save returns to the Sources list.
 * - A Source that runs on a device shows its device and what that device
 *   lacks, and lets whoever may change where it runs choose another computer
 *   with Change computer, which opens the device choice in the device's
 *   place. The folder picker runs on the chosen device. Save changes the
 *   executor and the execution device first, then the rest of the settings.
 */
export function SourceSetupForm({ gene, schema: typeSchema, source }: SourceSetupFormProps) {
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const sharedWorkspace = useSharedWorkspace();
  const projects = useProjects();
  const creating = source === undefined;
  const sourceId = source?.id;
  const stored = (source?.config ?? {}) as ServerConfig;
  const teamsComputer = useState<string>();
  const canEditConfig = !source || (Boolean(source.capabilities?.can_configure_connection)
    && (source.type !== "teams" || source.ownership.viewer_is_execution_owner));
  const binding = source ? sourceProjectBinding(source) : null;
  const routedByField = binding?.mode === "by_field";
  const runsOnlyOnDevice = gene.executors?.length === 1 && gene.executors[0] === "device";
  const storedExecutor: SourceExecutor = source ? sourceExecutor(source) : runsOnlyOnDevice ? "device" : "server";
  const executorOptions = canEditConfig ? executorChoices(gene.executors) : [];
  // What a documentation site's check opened a new GitHub repository Source with: the site's repository, the page
  // the person pasted, and where the documentation site was to run.
  const [handedOver] = useState(() => (creating && gene.name === GITHUB_REPOSITORY ? repositorySetupOf(searchParams) : null));
  const [executor, setExecutor] = useState<SourceExecutor>(() => {
    const handedExecutor = executorOptions.find((option) => option === handedOver?.executor);
    return runsOnlyOnDevice && canEditConfig ? "device" : (handedExecutor ?? storedExecutor);
  });
  const executorChanged = executor !== storedExecutor;
  const schema = useMemo(() => (executor === "device" ? deviceFormSchema(typeSchema) : typeSchema), [executor, typeSchema]);
  const sections = useMemo(() => setupSections(schema), [schema]);
  const savedOnDevice = source !== undefined && storedExecutor === "device";
  const storedDeviceId = source?.execution?.device?.id ?? null;
  const [beforeMove, setBeforeMove] = useState<ConfigValues | null>(null);
  const moving = beforeMove !== null;
  // The computer whose card's Change computer was chosen before the Source runs on one: the choice shows in the card's
  // place until another computer is chosen.
  const [changingFrom, setChangingFrom] = useState<string | null>(null);
  // What a token typed in the chosen computer's card is used for, which save then enters it with.
  const [chosenScope, setChosenScope] = useState<TokenScope>("site");
  // Whether the chosen computer's token fields stay open to replace a token it keeps: Replace token opens them, and
  // typing in them keeps them open whatever computer or site is chosen next. Cancel closes them, and so does the end
  // of the save that moves the Source there.
  const [replacing, setReplacing] = useState(false);
  // A device-only type binds the same computer for both setup jobs and collection.
  const choosesDevice = canEditConfig && executor === "device" && (!savedOnDevice || moving || storedDeviceId === null);
  const deviceChoice = useDeviceChoice(gene.name, choosesDevice, storedDeviceId ?? handedOver?.device ?? null);
  const chosenDeviceId = choosesDevice ? deviceChoice.chosen?.id : undefined;
  const pickerDeviceId = choosesDevice ? (deviceChoice.ready ? chosenDeviceId : undefined) : storedDeviceId ?? undefined;
  const deviceChanged = choosesDevice && savedOnDevice && (chosenDeviceId ?? null) !== storedDeviceId;
  const awaitsDevice = choosesDevice && !deviceChoice.ready;
  const needsFirstComputer =
    creating && choosesDevice && runsOnlyOnDevice && gene.device_location_fields.length > 0 && deviceChoice.devices.length === 0;
  // A save that puts the Source on the chosen computer: a create there, a move from the server, or another computer.
  const putsOnComputer = choosesDevice && (!source || executorChanged || deviceChanged);

  const [initial, setInitial] = useState<SavedSettings>(() => {
    const values = defaultValues(typeSchema, source?.config ?? {});
    if (handedOver?.repoUrl) values.repo_url = handedOver.repoUrl;
    return {
      name: source?.name ?? "",
      values,
      config: serializeConfig(typeSchema, values),
      projectKey: binding?.mode === "fixed" ? (binding.project_key ?? null) : null,
      schedule: initialSchedule(source, gene),
    };
  });
  // The name the person typed; a new Source shows config-check's suggestion until they type one.
  const [typedName, setTypedName] = useState(initial.name);
  const [nameEdited, setNameEdited] = useState(!creating);
  const [values, setValues] = useState<ConfigValues>(initial.values);
  const valuesRef = useRef(values);
  const [access, setAccess] = useState<AccessPolicy | null>(null);
  const [projectKey, setProjectKey] = useState(initial.projectKey);
  const [schedule, setSchedule] = useState<SyncSchedule>(initial.schedule);
  const [touched, setTouched] = useState<ReadonlySet<string>>(() => new Set());
  const [editedSinceCheck, setEditedSinceCheck] = useState<ReadonlySet<string>>(() => new Set());
  const [submitted, setSubmitted] = useState(false);
  // The create steps left with Next, whose field issues then show.
  const [attempted, setAttempted] = useState<ReadonlySet<SetupSectionKey>>(() => new Set());
  // The furthest create step reached, which the step rail opens up to.
  const [furthest, setFurthest] = useState(0);
  // What Next waits for while it checks the step: the settings, or the site a documentation website reads.
  const [checkingStep, setCheckingStep] = useState<"settings" | "site" | null>(null);
  const [checkError, setCheckError] = useState<unknown>(null);
  const [refusalIssues, setRefusalIssues] = useState<FieldIssue[] | null>(null);
  const [saveError, setSaveError] = useState<unknown>(null);
  const [checkingBeforeSave, setCheckingBeforeSave] = useState(false);
  const [saved, setSaved] = useState<SavedPage | null>(null);
  const tokenEntry = useTokenEntry();
  const readSources = useReadSources();
  // A token typed in the chosen computer's card, from save until its entry ends: the computer it is entered on, and
  // whether the Source's settings are saved, so leaving then discards nothing.
  const [entering, setEntering] = useState<{ device: ChooserDevice; saved: boolean } | null>(null);
  // That entry, once the Source runs on the computer; a save while it runs waits for its result.
  const entry = useRef<Promise<EnteredToken> | null>(null);
  // How that entry went, which the device step shows once the Source runs there.
  const [enteredToken, setEnteredToken] = useState<EnteredToken | null>(() => enteredTokenOf(location.state));

  const configCheck = useConfigCheck(gene.name, sourceId, executor);
  // A new documentation website checks its site where it will run before step 1 moves on; an edit never does, since
  // Site URL cannot change.
  const checksSite = creating && canEditConfig && gene.name === DOCUMENTATION_WEBSITE;
  const siteCheck = useSiteCheck({ executor, deviceId: chosenDeviceId });
  // On My computer the site is checked once the chosen computer is ready; until then its card says what it needs.
  const siteAwaitsComputer = checksSite && executor === "device" && !(chosenDeviceId && deviceChoice.ready);
  // The site check replaces the pasted Site URL with the site's root once; later checks only say whether it opens.
  // Holds the root it filled in and the URL the person pasted.
  const [filledRoot, setFilledRoot] = useState<{ siteUrl: string; pasted: string } | null>(null);
  // The new GitHub repository Source the person chose to read a sign-in site from, which the page opens next.
  const [handOver, setHandOver] = useState<string | null>(null);
  // The page of the site a new GitHub repository Source was opened for, whose files the tree picker suggests while
  // the server reads the repository; a My computer Source types its paths.
  const sitePage = handedOver && executor === "server" ? handedOver.pageUrl || undefined : undefined;
  const typedSiteUrl = typeof values.base_url === "string" ? values.base_url.trim() : "";
  const typedSiteCheck = checksSite ? siteCheck.stateOf(typedSiteUrl) : null;
  // Step 1 of a new documentation website is complete only once its site opens from where the Source runs.
  const siteOpens = !checksSite || (typedSiteCheck?.status === "answered" && typedSiteCheck.answer.outcome === "opens");
  // The site check's answer refuses Site URL, which then is invalid and described by that answer.
  const siteRefused = checksSite && !siteAwaitsComputer && siteCheckRefuses(typedSiteCheck);
  const suggestedName = creating ? (configCheck.result?.suggested_name ?? null) : null;
  const name = nameEdited ? typedName : (suggestedName ?? "");
  // The site the server names for the configuration: config-check's answer, or the saved Source's until there is one.
  const site = configCheck.result ? configCheck.result.credential_site : (source?.execution?.credential_site ?? null);
  // The site the chosen computer's card last showed, which a typed token is saved for without asking again.
  const shownSite = useRef<string | null>(null);
  // A site the check before save named that the card did not show while a token is typed: the card asks the person to
  // choose Use it for with it, until they choose or save again.
  const [siteToConfirm, setSiteToConfirm] = useState<string | null>(null);
  const createSource = useCreateSource();
  const updateSource = useUpdateSource(sourceId ?? "");
  const changeExecutor = useChangeSourceExecutor(sourceId ?? "");
  const state: ConfigFormState = { values, derived: configCheck.result?.derived, stored };
  // The server reads no provider for a Source that runs on a device.
  const previewable = executor !== "device" && !runsOnlyOnDevice && offersCheckSetup(gene.name);
  const discovery = useCheckSetup(gene.name, executor, source);
  const config = serializeConfig(schema, values);
  const requestedSection = sectionOfStep(searchParams.get(SOURCE_SETTINGS_STEP_PARAM));
  const currentKey: SetupSectionKey = requestedSection ?? "connection";
  const currentIndex = sections.findIndex((section) => section.key === currentKey);
  const current = sections[currentIndex]!;
  // The section the settings page shows in view: the one `?step=` names until the person scrolls.
  const [inView, setInView] = useState<SetupSectionKey>(currentKey);
  // A control or heading to move focus to once it is drawn, such as the first field in error after a refused save.
  const [focusRequest, setFocusRequest] = useState<{ id: string; seq: number } | null>(() =>
    source && requestedSection ? { id: sectionHeadingId(requestedSection), seq: 0 } : null,
  );
  const focusedRequest = useRef(-1);
  const sectionElements = useRef<Partial<Record<SetupSectionKey, HTMLElement | null>>>({});
  // The section the person last opened, from the settings page's nav or its `?step=` link, which stays marked while
  // its heading is on screen.
  const openedSection = useRef<SetupSectionKey | null>(source ? requestedSection : null);
  // The chosen computer's card is drawn, showing the site its token fields keep a token for.
  const showsChosenCard =
    canEditConfig &&
    (!creating || currentKey === "connection") &&
    (entering !== null ||
      (executor === "device" && !savedOnDevice && deviceChoice.chosen !== null && changingFrom !== deviceChoice.chosen.id));
  useEffect(() => {
    if (showsChosenCard) shownSite.current = site;
  }, [showsChosenCard, site]);

  const { check } = configCheck;
  useEffect(() => {
    // An edit page checks the stored configuration once, so a blank mode shows its effective value.
    if (sourceId && canEditConfig) void check(initial.config).catch(() => undefined);
  }, [check, sourceId, canEditConfig, initial.config]);

  // Moves focus once the requested element is drawn, which on create may be after its step opens.
  useEffect(() => {
    if (!focusRequest || focusRequest.seq === focusedRequest.current) return;
    const element = document.getElementById(focusRequest.id);
    if (!element) return;
    focusedRequest.current = focusRequest.seq;
    element.scrollIntoView?.({ block: "start", behavior: "smooth" });
    focusTarget(element)?.focus({ preventScroll: true });
  }, [focusRequest, currentKey]);

  // The settings page marks as in view the section the person opened while its heading is on screen; else the
  // last section whose top has passed 40% of the view, or the last section once the view is scrolled to its end. The
  // view is the sections' scrolling ancestor, such as the app's main column, whose scroll events reach the document
  // only in the capture phase.
  useEffect(() => {
    if (creating) return;
    let frame = 0;
    function update() {
      frame = 0;
      const drawn = Object.entries(sectionElements.current).filter((entry): entry is [SetupSectionKey, HTMLElement] => Boolean(entry[1]));
      if (drawn.length === 0) return;
      const view = scrollingAncestor(drawn[0]![1]);
      const viewTop = view ? view.getBoundingClientRect().top : 0;
      const viewHeight = view ? view.clientHeight : window.innerHeight;
      const opened = openedSection.current ? sectionElements.current[openedSection.current] : null;
      if (opened) {
        const { top } = opened.getBoundingClientRect();
        if (top >= viewTop && top < viewTop + viewHeight) return;
        openedSection.current = null;
      }
      const scroller = view ?? document.documentElement;
      const atEnd = scroller.scrollTop > 0 && scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1;
      const passed = drawn.filter(([, element]) => element.getBoundingClientRect().top <= viewTop + viewHeight * 0.4);
      setInView((atEnd ? drawn[drawn.length - 1] : (passed[passed.length - 1] ?? drawn[0]))![0]);
    }
    function schedule() {
      if (!frame) frame = window.requestAnimationFrame(update);
    }
    document.addEventListener("scroll", schedule, { capture: true, passive: true });
    window.addEventListener("resize", schedule);
    return () => {
      document.removeEventListener("scroll", schedule, { capture: true });
      window.removeEventListener("resize", schedule);
      window.cancelAnimationFrame(frame);
    };
  }, [creating]);

  // What the person changed that a save would send.
  const settingsDirty =
    name !== initial.name ||
    !sameJson(config, initial.config) ||
    projectKey !== initial.projectKey ||
    !sameJson(schedule, initial.schedule) ||
    access !== null;
  const dirty = settingsDirty || executorChanged || deviceChanged;
  const blocker = useUnsavedChangesGuard(dirty && !saved && handOver === null && !entering?.saved);

  // Declared after the guard, so the guard has let go of the saved page before it leaves.
  useEffect(() => {
    if (!saved) return;
    showSaveNotice(name.trim(), Boolean(source), saved.firstSync);
    navigate(saved.to, { state: saved.state });
  }, [saved, source, name, navigate]);

  // Declared after the guard too: the page the person chose to continue on carries over what they entered.
  useEffect(() => {
    if (handOver !== null) navigate(handOver);
  }, [handOver, navigate]);

  // A token result handed over by a create shows once; a reload shows what the device reports.
  useEffect(() => {
    if (enteredTokenOf(location.state)) navigate({ pathname: location.pathname, search: location.search }, { replace: true, state: null });
  }, [location, navigate]);

  const secretKeys = useMemo(
    () => typeSchema.fields.filter((field) => field.field_type === "secret").map((field) => field.key),
    [typeSchema],
  );
  // A selected sign-in method takes precedence over the type's default.
  const deviceCredential = (config.auth_mode ?? gene.auth_method) === "browser_cookie"
    ? "browser_session"
    : secretKeys.length > 0 ? "secret" : null;
  const signsIn = deviceCredential !== null;
  // The type's token fields the configuration shows, which a computer's card holds on My computer.
  const tokenFields = visibleFields(typeSchema, state).filter((field) => field.field_type === "secret");

  /**
   * What the chosen computer's token fields keep a token for at `site`, the site the server names for the
   * configuration: the Sources on the computer that use its token there, as the server reports them, and the scope
   * chosen, which is the Source's own without a site. When the computer keeps that site's token, the Source uses it once
   * saved (`kept`), and the fields are `open` only to replace it there, or while save enters the token they hold.
   */
  function chosenTokenFields(
    device: ChooserDevice,
    site: string | null,
  ): { place: TokenPlace; scope: TokenScope; kept: TokenStep | null; open: boolean } {
    const place = chosenTokenPlace(device, site, gene.shares_site_token);
    const kept = chosenTokenStep(place, gene.display_name, device.name);
    const open = kept === null || replacing || entering !== null;
    return { place, scope: site === null ? "source" : chosenScope, kept, open };
  }
  const scopeChanged =
    source !== undefined && canEditConfig && schema.fields.some((field) => field.scope && !sameJson(config[field.key], initial.config[field.key]));
  const missing = missingRequired(schema, state);
  const scopePreview = useDebouncedScopeChangePreview(sourceId ?? "", scopeChanged && missing.length === 0 ? config : null, secretKeys);
  const scopeNotice = scopeChanged ? scopeChangeNotice(scopePreview) : null;
  const scopeRefused = scopeNotice?.tone === "danger";

  /**
   * The secrets the person typed, of `keys`: a move to the server sends them with the executor change, and a move to
   * a computer enters those of its card there.
   */
  function typedSecrets(keys: readonly string[] = secretKeys): Record<string, string> {
    return Object.fromEntries(
      keys.flatMap((key) => {
        const value = valuesRef.current[key];
        return typeof value === "string" && value.trim() !== "" ? [[key, value]] : [];
      }),
    );
  }

  /**
   * Saves an edited Source: a changed executor or execution device first,
   * with the secrets a move to the server needs, then the other settings,
   * whose configuration then leaves the secrets out, as the executor change
   * already holds them. `onMoved` runs once the executor change is saved.
   */
  async function saveSource(payload: UpdateSourceBody, onMoved: () => void) {
    if (!executorChanged && !deviceChanged) {
      await updateSource.mutateAsync(payload);
      return;
    }
    await changeExecutor.mutateAsync(
      executor === "server" ? { executor, secrets: typedSecrets() } : { executor, execution_device_id: chosenDeviceId ?? null },
    );
    onMoved();
    if (!settingsDirty) return;
    const config = payload.config
      ? Object.fromEntries(Object.entries(payload.config).filter(([key]) => !secretKeys.includes(key)))
      : undefined;
    await updateSource.mutateAsync({ ...payload, ...(config ? { config } : {}) });
  }

  function withoutSecrets(values: ConfigValues): ConfigValues {
    return Object.fromEntries(Object.entries(values).filter(([key]) => !secretKeys.includes(key)));
  }

  /** Empties the token fields once their token is on its way to the computer, as Save token does. */
  function clearTypedSecrets() {
    const next = withoutSecrets(valuesRef.current);
    valuesRef.current = next;
    setValues(next);
  }

  /** The settings a save sends, taken as it starts, without the secrets a computer's card holds. */
  function sentSettings(): SavedSettings {
    const values = withoutSecrets(valuesRef.current);
    return { name, values, config: serializeConfig(typeSchema, values), projectKey, schedule };
  }

  /**
   * Enters the token typed in the chosen computer's card on that computer, once the Source runs there, for `chosen`,
   * and resolves with how it went. The entry binds the site the server names for the saved Source, which the computer
   * derives again; where the server names none, the token is the Source's own, whatever the card offered.
   */
  function enterToken(savedId: string, device: ChooserDevice, token: Record<string, string>, chosen: TokenScope): Promise<EnteredToken> {
    clearTypedSecrets();
    const run = (async (): Promise<EnteredToken> => {
      let scope = chosen;
      try {
        const saved = (await readSources()).find((candidate) => candidate.id === savedId);
        const site = saved?.execution?.credential_site ?? null;
        if (site === null) scope = "source";
        return await new Promise<EnteredToken>((resolve) =>
          tokenEntry.save({ sourceId: savedId, sourceType: gene.name, deviceId: device.id, site, scope }, token, {
            onSaved: () => resolve({ scope, refusal: null }),
            onFailed: (error) => resolve({ scope, refusal: errorMessage(error) }),
          }),
        );
      } catch (error) {
        return { scope, refusal: errorMessage(error) };
      }
    })();
    entry.current = run;
    return run;
  }

  const clearEnteredToken = useCallback(() => setEnteredToken(null), []);

  /**
   * Shows how the entry went in the Source's device step, which then replaces the chosen computer's card, whose fields
   * were open to replace a kept token until now.
   */
  function showEnteredToken(result: EnteredToken) {
    entry.current = null;
    setEntering(null);
    setReplacing(false);
    setEnteredToken(result);
  }

  /**
   * Ends a save on the Source's connection section, whose device step shows what the Source needs on its computer: the
   * entered token's `result`, or, without one, the device's report. An edit stays, `sent` its new starting point, so
   * an edit made while the token was entered stays unsaved; a new Source opens on its own settings.
   */
  function finishOnComputer(savedId: string, sent: SavedSettings, result: EnteredToken | null) {
    if (!source) {
      setSaved({ to: sourceSettingsPath(savedId, "connection"), state: result ? { enteredToken: result } : undefined });
      return;
    }
    if (result) showEnteredToken(result);
    else setReplacing(false);
    setInitial(sent);
    goToSection("connection");
    toast.success(`${sent.name.trim()} saved`);
  }

  /** The computer whose card's fields a typed token is entered from once the Source runs on it, or null. */
  function tokenDevice(): ChooserDevice | null {
    return executor === "device" && !savedOnDevice && canSealTokens() ? deviceChoice.chosen : null;
  }

  async function persist({ body: payload, site }: SaveRequest) {
    setSaveError(null);
    const sent = sentSettings();
    const endsOnComputer = putsOnComputer && signsIn;
    // A token typed in the chosen computer's open fields, entered there once the Source runs on it, for the site the
    // check before save named.
    const device = tokenDevice();
    const fields = device ? chosenTokenFields(device, site) : null;
    const token = fields?.open ? typedSecrets(tokenFields.map((field) => field.key)) : {};
    const holdsToken = device !== null && Object.keys(token).length > 0;
    const scope = fields?.scope ?? "source";
    if (holdsToken) setEntering({ device, saved: false });
    const progress = { savedId: sourceId, moved: false };
    let firstSync: FirstSync | undefined;
    const moved = () => {
      progress.moved = true;
      setBeforeMove(null);
      setChangingFrom(null);
    };
    try {
      if (source) await saveSource(payload as UpdateSourceBody, moved);
      else ({ id: progress.savedId, firstSync } = await createSource.mutateAsync(payload as CreateSourceBody));
    } catch (error) {
      // A Source that moved before its other settings were refused runs on the computer, which takes the token still.
      if (holdsToken && progress.moved) void enterToken(sourceId!, device, token, scope).then(showEnteredToken);
      else if (holdsToken) setEntering(null);
      else if (progress.moved) setReplacing(false);
      if (runningSyncOfRefusedSave(error) === null) {
        const issues = configIssuesOf(error);
        if (issues && checksSite && issues.some((issue) => issue.key === "base_url")) {
          // Create checked the site again and it no longer opens: the site check's status, asked again, says why at
          // Site URL with its action, rather than a second message there.
          setRefusalIssues(issues.filter((issue) => issue.key !== "base_url"));
          siteCheck.forget(siteUrl());
          void showSiteCheck();
        } else if (issues) {
          setRefusalIssues(issues);
          showFirstIssue(issues.map((issue) => issue.key));
        } else {
          setSaveError(error);
          showNotices();
        }
      }
      throw error;
    }
    // A save waits for a token being entered, whose result shows in the connection section.
    const running = holdsToken ? enterToken(progress.savedId!, device, token, scope) : entry.current;
    if (!running && !endsOnComputer) {
      setSaved({ to: SOURCES_PATH, firstSync });
      return;
    }
    if (running) setEntering((current) => current && { ...current, saved: true });
    finishOnComputer(progress.savedId!, sent, running ? await running : null);
  }
  const runningSync = useRunningSyncSave<SaveRequest>({ sourceId, activeRunId: activeSyncRunOf(source), save: persist });

  const sectionOf = (key: string | null) => sectionOfField(schema, sections, key);
  // Issues as shown: the form's own for a step left with Next or once a save was tried, and the server's for fields
  // left since its last check.
  const serverIssues = issueView(refusalIssues ?? configCheck.result?.issues ?? []);
  const shownFieldIssues: Record<string, string> = {};
  for (const [key, message] of Object.entries(serverIssues.byField)) {
    const section = sectionOf(key);
    if ((submitted || touched.has(key) || (section !== null && attempted.has(section))) && !editedSinceCheck.has(key)) {
      shownFieldIssues[key] = message;
    }
  }
  if (canEditConfig) {
    for (const [key, message] of Object.entries(clientFieldIssues(schema, state))) {
      const section = sectionOf(key);
      if (submitted || (section !== null && attempted.has(section))) shownFieldIssues[key] = message;
    }
  }
  const generalIssues = submitted || touched.size > 0 || attempted.size > 0 ? serverIssues.general : [];
  const nameError = submitted && name.trim() === "" ? NAME_REQUIRED : undefined;
  const accessError = submitted && creating && sharedWorkspace && access === null ? ACCESS_REQUIRED : undefined;
  const issueCounts = issueCountsBySection(schema, sections, Object.keys(shownFieldIssues));
  issueCounts.details = (nameError ? 1 : 0) + (accessError ? 1 : 0);
  // A site check that refuses Site URL is that field's issue once its step was attempted, as a refused field is.
  if (siteRefused && !shownFieldIssues.base_url && (submitted || attempted.has("connection"))) {
    issueCounts.connection = (issueCounts.connection ?? 0) + 1;
  }

  // Notes under fields: a derived value once it answers what the person typed, not the stored configuration an edit
  // page opened with, and, on create, that a namespace field is fixed once the Source exists.
  const notes: Record<string, string> = {};
  for (const field of schema.fields) {
    const derived = configCheck.result?.derived[field.key];
    const filled =
      !(source && touched.size === 0) && values[field.key] === undefined && comparisonString(derived, field.field_type) !== "";
    const note = [filled ? DERIVED_NOTE : "", creating && field.namespace ? FIXED_NOTE : ""].filter(Boolean).join(" ");
    if (note) notes[field.key] = note;
  }
  // The site check filled Site URL with the site's root and Pages to sync with the pasted page, while both still hold.
  if (filledRoot && canonicalPageUrl(filledRoot.pasted) !== canonicalPageUrl(filledRoot.siteUrl)) {
    if (values.base_url === filledRoot.siteUrl) {
      notes.base_url = [SITE_ROOT_NOTE, notes.base_url].filter(Boolean).join(" ");
    }
    const pages = values.page_urls;
    if (Array.isArray(pages) && pages.length === 1 && pages[0] === filledRoot.pasted.trim()) {
      notes.page_urls = [DERIVED_NOTE, notes.page_urls].filter(Boolean).join(" ");
    }
  }
  // Use the repository filled Repository URL from the site's check, or found no repository the site names.
  if (handedOver) {
    const repoUrl = typeof values.repo_url === "string" ? values.repo_url.trim() : "";
    const handed = handedOver.repoUrl ? (repoUrl === handedOver.repoUrl ? HANDED_REPO_NOTE : "") : repoUrl === "" ? HANDED_NO_REPO_NOTE : "";
    if (handed) notes.repo_url = [handed, notes.repo_url].filter(Boolean).join(" ");
  }
  // Site URL is described by the site check's status, and invalid while it refuses the site.
  const siteStatus = checksSite
    ? { base_url: { id: SITE_CHECK_STATUS_ID, invalid: siteRefused } }
    : undefined;

  /**
   * Opens a section: on create, the step, which `?step=` names so the browser's back button returns to the one
   * before; on the settings page, a scroll to the section, whose heading takes focus.
   */
  function goToSection(key: SetupSectionKey) {
    setSearchParams(
      (params) => {
        const next = new URLSearchParams(params);
        next.set(SOURCE_SETTINGS_STEP_PARAM, key);
        return next;
      },
      { preventScrollReset: true, replace: !creating },
    );
    if (!creating) {
      openedSection.current = key;
      setInView(key);
    }
    setFocusRequest((request) => ({ id: sectionHeadingId(key), seq: (request?.seq ?? 0) + 1 }));
  }

  /**
   * Moves to the first of `keys` in the order the page draws its fields, with the name and Access after the
   * configuration's: its step on create, and its control takes focus. Without a field to show, the form's notices,
   * which list the refusal, take focus instead.
   */
  function showFirstIssue(keys: Iterable<string | null>, details: { name?: boolean; access?: boolean } = {}) {
    const issues = new Set(keys);
    for (const section of sections) {
      const field = sectionFields(schema, section).find((candidate) => issues.has(candidate.key));
      const id = field
        ? fieldControlId(field.key)
        : section.key === "details" && details.name
          ? "source-name"
          : section.key === "details" && details.access
            ? "source-access"
            : null;
      if (id === null) continue;
      if (creating && section.key !== currentKey) {
        setSearchParams(
          (params) => {
            const next = new URLSearchParams(params);
            next.set(SOURCE_SETTINGS_STEP_PARAM, section.key);
            return next;
          },
          { preventScrollReset: true },
        );
      }
      setFocusRequest((request) => ({ id, seq: (request?.seq ?? 0) + 1 }));
      return;
    }
    showNotices();
  }

  /** Moves focus to the form's notices, such as a save the server refused, which sit after the last section. */
  function showNotices() {
    setFocusRequest((request) => ({ id: FORM_NOTICES_ID, seq: (request?.seq ?? 0) + 1 }));
  }

  function changeField(key: string, value: FieldValue) {
    const next = reconcileHiddenChoices(schema, { ...state, values: { ...valuesRef.current, [key]: value } });
    valuesRef.current = next;
    setValues(next);
    setEditedSinceCheck((keys) => new Set(keys).add(key));
  }

  function cancelMove() {
    if (storedDeviceId) deviceChoice.choose(storedDeviceId);
    for (const key of gene.device_location_fields) changeField(key, beforeMove?.[key] ?? "");
    setBeforeMove(null);
  }

  function changeName(next: string) {
    setNameEdited(true);
    setTypedName(next);
  }

  function checkConfig() {
    setRefusalIssues(null);
    setEditedSinceCheck(new Set());
    return check(serializeConfig(schema, valuesRef.current));
  }

  function leaveField(key: string) {
    setTouched((keys) => new Set(keys).add(key));
    if (canEditConfig) void checkConfig().catch(() => undefined);
    if (key === "base_url") void checkSite();
  }

  /** Site URL as the person last entered it. */
  function siteUrl(): string {
    const value = valuesRef.current.base_url;
    return typeof value === "string" ? value.trim() : "";
  }

  /**
   * Checks Site URL where the Source will run, and answers whether it opens. The first site that opens fills Site
   * URL with its root and the scope from the pasted URL, then checks the configuration again for the name it suggests.
   * A URL that is not HTTPS is not checked: config-check refuses it at Site URL. A `fresh` check asks again for a
   * site that did not open before.
   */
  async function checkSite({ fresh = false }: { fresh?: boolean } = {}): Promise<boolean> {
    const url = siteUrl();
    if (!checksSite || !/^https:\/\//i.test(url) || siteAwaitsComputer) return false;
    const answer = await siteCheck.check(url, { fresh });
    if (answer?.outcome !== "opens") return false;
    if (!filledRoot && answer.site_url) {
      setFilledRoot({ siteUrl: answer.site_url, pasted: url });
      const next = reconcileHiddenChoices(schema, { ...state, values: { ...valuesRef.current, ...valuesFromSite(answer, url) } });
      valuesRef.current = next;
      setValues(next);
      void checkConfig().catch(() => undefined);
    }
    return true;
  }

  // Where it runs decides where the site is checked from, so a site already checked is checked again from there,
  // also once the chosen computer becomes ready.
  const siteCheckPlace = `${executor}:${chosenDeviceId ?? ""}:${siteAwaitsComputer}`;
  const checkedPlace = useRef(siteCheckPlace);
  useEffect(() => {
    if (checkedPlace.current === siteCheckPlace) return;
    checkedPlace.current = siteCheckPlace;
    if (touched.has("base_url")) void checkSite();
    // checkSite reads the latest values through refs; the place is what triggers it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [siteCheckPlace]);

  /**
   * Asks again whether the site opens, as step 1's Next and Create need, and answers whether it does. A site that does
   * not open shows step 1 with focus at Site URL, which the check's status describes; while the site waits for the
   * chosen computer, it is not asked, and focus moves to the computer's choice, whose card says what it needs.
   */
  async function showSiteCheck(): Promise<boolean> {
    const opens = !siteAwaitsComputer && (await checkSite({ fresh: true }));
    if (!opens) {
      if (currentKey !== "connection") goToSection("connection");
      const id = siteAwaitsComputer ? SOURCE_COMPUTER_ID : fieldControlId("base_url");
      setFocusRequest((request) => ({ id, seq: (request?.seq ?? 0) + 1 }));
    }
    return opens;
  }

  /** Opens a new GitHub repository Source for the site that needs a GitHub sign-in, where this one was to run. */
  function readFromRepository() {
    const state = siteCheck.stateOf(siteUrl());
    setHandOver(
      repositorySetupPath({
        repoUrl: state?.status === "answered" ? (state.answer.repo_url ?? "") : "",
        pageUrl: siteUrl(),
        executor,
        device: executor === "device" ? chosenDeviceId : undefined,
      }),
    );
  }

  function checkSetup() {
    discovery.mutate(config, {
      onError: (error) => {
        const issues = configIssuesOf(error);
        if (!issues) return;
        setRefusalIssues(issues);
        setTouched((keys) => new Set([...keys, ...issues.flatMap((issue) => (issue.key ? [issue.key] : []))]));
      },
    });
  }

  /**
   * Next on a create step: checks the configuration, and opens the next step unless an issue is keyed to one of this
   * step's visible fields. Issues of later steps wait for their step.
   */
  async function nextStep() {
    const step = current;
    const following = sections[currentIndex + 1];
    if (!following || (step.key === "connection" && needsFirstComputer)) return;
    setAttempted((keys) => new Set(keys).add(step.key));
    setCheckError(null);
    if (canEditConfig) {
      const own = new Set(sectionFields(schema, step).map((field) => field.key));
      setCheckingStep("settings");
      let answer;
      try {
        answer = await checkConfig();
      } catch (error) {
        setCheckError(error);
        showNotices();
        return;
      } finally {
        setCheckingStep(null);
      }
      const checked: ConfigFormState = { ...state, values: valuesRef.current, derived: answer.derived };
      const shown = new Set(visibleFields(schema, checked).map((field) => field.key).filter((key) => own.has(key)));
      const keyed = [...answer.issues.map((issue) => issue.key), ...Object.keys(clientFieldIssues(schema, checked))].filter(
        (key): key is string => key !== null && shown.has(key),
      );
      if (keyed.length > 0) {
        showFirstIssue(keyed);
        return;
      }
      if (checksSite && step.key === "connection") {
        // Without a ready computer the site is not checked: the computer's choice or card says what it needs.
        if (!siteAwaitsComputer) setCheckingStep("site");
        const opens = await showSiteCheck().finally(() => setCheckingStep(null));
        if (!opens) return;
      }
    }
    setFurthest((index) => Math.max(index, currentIndex + 1));
    goToSection(following.key);
  }

  function savePayload(): SavePayload {
    const common = {
      name: name.trim(),
      sync_schedule: schedule,
      ...(routedByField ? {} : { project_binding: fixedProjectBinding(projectKey) }),
    };
    if (!source) {
      return {
        ...common,
        type: gene.name,
        access_policy: sharedWorkspace ? access! : PERSONAL_ACCESS_POLICY,
        config,
        executor,
        ...(choosesDevice ? { execution_device_id: chosenDeviceId ?? null } : {}),
      };
    }
    return {
      ...common,
      ...(canEditConfig ? { config } : {}),
      ...(source.scope_transition ? { expected_scope_transition_id: source.scope_transition.id } : {}),
    };
  }

  async function submit() {
    if (awaitsDevice) return;
    setSubmitted(true);
    setSaveError(null);
    setCheckError(null);
    setSiteToConfirm(null);
    const fieldIssues = canEditConfig ? clientFieldIssues(schema, state) : {};
    const nameMissing = name.trim() === "";
    const accessMissing = creating && sharedWorkspace && access === null;
    if (Object.keys(fieldIssues).length > 0 || nameMissing || accessMissing) {
      showFirstIssue(Object.keys(fieldIssues), { name: nameMissing, access: accessMissing });
      return;
    }
    // Create needs the site to open from where the Source runs, as step 1's Next does, even after a later edit there.
    if (checksSite && !siteOpens) {
      setCheckingBeforeSave(true);
      const opens = await showSiteCheck().finally(() => setCheckingBeforeSave(false));
      if (!opens) return;
    }
    let checkedSite = site;
    if (canEditConfig) {
      setCheckingBeforeSave(true);
      try {
        const answer = await checkConfig();
        if (answer.issues.length > 0) {
          showFirstIssue(answer.issues.map((issue) => issue.key));
          return;
        }
        checkedSite = answer.credential_site;
      } catch (error) {
        setSaveError(error);
        showNotices();
        return;
      } finally {
        setCheckingBeforeSave(false);
      }
    }
    // A token in open fields for a site the card has not shown would be kept for every Source there, replacing any
    // token the computer keeps for it, unseen: the card shows that site first.
    const device = tokenDevice();
    const entersToken =
      device !== null &&
      chosenTokenFields(device, checkedSite).open &&
      Object.keys(typedSecrets(tokenFields.map((field) => field.key))).length > 0;
    if (entersToken && checkedSite !== null && checkedSite !== shownSite.current) {
      setSiteToConfirm(checkedSite);
      goToSection("connection");
      return;
    }
    runningSync.save({ body: savePayload(), site: checkedSite });
  }

  const projectNames = new Map((projects.data ?? []).map((project) => [project.key, project.name]));
  function detailsSummary(): string {
    const project = routedByField ? "By repository" : projectKey ? (projectNames.get(projectKey) ?? projectKey) : null;
    return [name.trim(), project, scheduleSummary(schedule)].filter(Boolean).join("; ");
  }
  const railSteps: RailStep[] = sections.map((section, index) => {
    const reached = index <= Math.max(furthest, currentIndex);
    if (section.key === "details") {
      return {
        key: section.key,
        label: section.label,
        complete: reached && name.trim() !== "" && !(sharedWorkspace && access === null),
        errorCount: issueCounts.details,
        summary: detailsSummary(),
        disabled: !reached,
      };
    }
    return {
      key: section.key,
      label: section.label,
      complete: reached && (!canEditConfig || sectionComplete(schema, section, state)) && (section.key !== "connection" || siteOpens),
      errorCount: issueCounts[section.key] ?? 0,
      summary: canEditConfig ? sectionSummary(schema, section, state) : OWNER_SET,
      disabled: !reached,
    };
  });

  const saving =
    checkingBeforeSave ||
    createSource.isPending ||
    updateSource.isPending ||
    changeExecutor.isPending ||
    runningSync.stopping ||
    entering !== null;
  // While a typed token is entered, the button says what it waits for, as Save token does.
  const saveLabel = tokenEntry.isPending
    ? tokenEntry.stage === "key"
      ? `Waiting for ${entering?.device.name ?? "the computer"}…`
      : "Checking the token…"
    : saving
      ? "Saving…"
      : source
        ? "Save changes"
        : "Create source";

  /**
   * Where it runs, in the connection section: Server or My computer for a type
   * that offers the choice, and, for a type that runs only on a device, the
   * device choice its folder picker opens on.
   */
  function executorStep(): ReactNode {
    const choosing = choosesDevice && runsOnlyOnDevice;
    if (executorOptions.length === 0 && !choosing) return null;
    return (
      <div className="space-y-3">
        {executorOptions.length > 0 ? (
          <WhereItRunsChoice
            executors={executorOptions}
            value={executor}
            signsIn={signsIn}
            disabled={entering !== null}
            onChange={setExecutor}
          />
        ) : null}
        {choosing ? (
          <DeviceChoicePanel
            choice={{
              ...deviceChoice,
              choose: (id) => {
                if (id === chosenDeviceId) return;
                for (const key of gene.device_location_fields) changeField(key, id === storedDeviceId ? (beforeMove?.[key] ?? "") : "");
                deviceChoice.choose(id);
              },
            }}
            moving={storedDeviceId !== null && chosenDeviceId !== storedDeviceId}
            onCancel={moving ? cancelMove : undefined}
            namesDeviceFolder={gene.device_location_fields.length > 0}
            credential={deviceCredential}
          />
        ) : null}
      </div>
    );
  }

  /**
   * The computer on My computer, after the connection section's fields. Before the Source runs on one, the chosen
   * computer's card with the token fields, whatever its state, or the choice while none is chosen or Change computer
   * was chosen; the card stays while save enters a typed token. A saved device Source shows its device with what it
   * lacks, or, once Change computer was chosen or while it has none, the choice of another in its place.
   */
  function deviceStep(): ReactNode {
    const namesDeviceFolder = gene.device_location_fields.length > 0;
    const chosenCard = (device: ChooserDevice, onChangeComputer?: () => void) => {
      const fields = chosenTokenFields(device, site);
      const card = (
        <ChosenDeviceStep
          device={device}
          credential={deviceCredential}
          typeLabel={gene.display_name}
          tokenFields={tokenFields}
          values={values}
          place={fields.place}
          scope={fields.scope}
          kept={fields.kept}
          open={fields.open}
          submitLabel={source ? "Save changes" : "Create source"}
          entering={entering !== null}
          onChange={(key, value) => {
            changeField(key, value);
            if (canSealTokens()) setReplacing(true);
          }}
          onScopeChange={(scope) => {
            setChosenScope(scope);
            setSiteToConfirm(null);
          }}
          onReplace={() => {
            setChosenScope("site");
            setReplacing(true);
          }}
          onCancelReplace={() => {
            setReplacing(false);
            clearTypedSecrets();
          }}
          onChangeComputer={onChangeComputer}
        />
      );
      // The check before save named this site while the card showed another: the card asks which sources use the token.
      if (entering !== null || siteToConfirm === null || siteToConfirm !== site) return card;
      return (
        <div className="space-y-3">
          <Notice tone="warn" icon={AlertTriangle} title="Choose which sources use the token">
            {`The token can be kept for every ${gene.display_name} source at ${siteHost(siteToConfirm)}. Choose in Use it for, then save again.`}
          </Notice>
          {card}
        </div>
      );
    };
    if (entering) return chosenCard(entering.device);
    if (executor !== "device" || (runsOnlyOnDevice && choosesDevice)) return null;
    if (!savedOnDevice) {
      const chosen = deviceChoice.chosen;
      const changing = chosen !== null && changingFrom === chosen.id;
      if (!chosen || changing) {
        return (
          <DeviceChoicePanel
            choice={deviceChoice}
            moving={false}
            namesDeviceFolder={namesDeviceFolder}
            credential={deviceCredential}
            onCancel={changing ? () => setChangingFrom(null) : undefined}
          />
        );
      }
      return chosenCard(chosen, deviceChoice.devices.length > 1 || chosen.state === "offline" ? () => setChangingFrom(chosen.id) : undefined);
    }
    if (choosesDevice) {
      return (
        <DeviceChoicePanel
          choice={deviceChoice}
          moving={storedDeviceId !== null}
          onCancel={moving ? cancelMove : undefined}
          namesDeviceFolder={namesDeviceFolder}
          credential={deviceCredential}
        />
      );
    }
    return (
      <DeviceSetupStep
        source={source!}
        credential={deviceCredential}
        typeLabel={gene.display_name}
        tokenFields={tokenFields}
        entered={enteredToken}
        onEnteredShown={clearEnteredToken}
        onChangeComputer={canEditConfig ? () => setBeforeMove(values) : undefined}
      />
    );
  }

  /** One of a section's groups: its label and description after the section's first, then its fields. */
  function groupBlock(group: ConfigGroup, first: boolean, include?: (field: ConfigField) => boolean): ReactNode {
    return (
      <div key={group.key} className="space-y-5">
        {first ? null : (
          <div className="space-y-1">
            <h3 className="text-sm font-medium">{group.label}</h3>
            {group.description ? <p className="text-xs text-muted-foreground">{group.description}</p> : null}
          </div>
        )}
        <ConfigGroupFields
          schema={schema}
          group={group}
          state={state}
          sourceType={gene.name}
          sourceId={sourceId}
          issues={shownFieldIssues}
          notes={notes}
          include={include}
          onChange={changeField}
          onBlur={leaveField}
        />
      </div>
    );
  }

  /**
   * The connection section: the namespace fields first, which a new Source sets once and the settings page shows as
   * plain values; Where it runs; the sign-in fields and panels; then the computer that runs the Source.
   */
  function connectionSection(section: SetupSection): ReactNode {
    if (needsFirstComputer) return executorStep();
    const visible = new Set(visibleFields(schema, state).map((field) => field.key));
    const namespaceFields = sectionFields(schema, section).filter((field) => field.namespace && visible.has(field.key));
    return (
      <div className="space-y-5">
        {creating
          ? section.groups.map((group) => (
              <ConfigGroupFields
                key={group.key}
                schema={schema}
                group={group}
                state={state}
                sourceType={gene.name}
                issues={shownFieldIssues}
                notes={notes}
                statuses={siteStatus}
                include={(field) => field.namespace}
                withPanels={false}
                onChange={changeField}
                onBlur={leaveField}
              />
            ))
          : namespaceFields.map((field) => (
              <ReadOnlyValue
                key={field.key}
                id={fieldControlId(field.key)}
                label={field.label}
                value={fixedValue(field, state)}
                hint={FIXED_HINT}
                error={shownFieldIssues[field.key]}
              />
            ))}
        {checksSite ? (
          <SiteCheckStatus
            id={SITE_CHECK_STATUS_ID}
            state={typedSiteCheck}
            onComputer={executor === "device"}
            awaitsComputer={
              siteAwaitsComputer && typedSiteUrl !== "" ? { computer: chosenDeviceId ? (deviceChoice.chosen?.name ?? null) : null } : null
            }
            onUseRepository={readFromRepository}
            onCheckAgain={() => {
              // Check again leaves with the notice it sits in, so focus moves to the status that answers it.
              setFocusRequest((request) => ({ id: SITE_CHECK_STATUS_ID, seq: (request?.seq ?? 0) + 1 }));
              void checkSite({ fresh: true });
            }}
          />
        ) : null}
        {executorStep()}
        {section.groups.map((group, index) => groupBlock(group, index === 0, (field) => !field.namespace))}
        <div id={SOURCE_COMPUTER_ID} className="empty:hidden">
          {deviceStep()}
        </div>
      </div>
    );
  }

  /**
   * The content section: what the Source syncs, an options group as a subsection, what config-check states about the
   * whole configuration, and, where the type offers it, Check setup with the scope change a save would make beside it.
   */
  function scopeSection(section: SetupSection): ReactNode {
    const facts: Property[] = (configCheck.result?.facts ?? []).map((fact) => ({ label: fact.label, value: fact.value }));
    const checksSetup = previewable && section.groups.some((group) => group.purpose === "content");
    return (
      <div className="space-y-5">
        {section.groups.map((group, index) => groupBlock(group, index === 0))}
        {facts.length > 0 ? (
          <section aria-label="Detected settings" className="rounded-lg bg-muted/40 p-3">
            <PropertyList items={facts} />
          </section>
        ) : null}
        {scopeNotice ? (
          <Notice tone={scopeNotice.tone === "danger" ? "danger" : "live"} icon={scopeNotice.tone === "danger" ? AlertTriangle : Info} title={scopeNotice.title}>
            {scopeNotice.message}
          </Notice>
        ) : null}
        {checksSetup ? (
          <CheckSetupPanel
            ready={missing.length === 0}
            pending={discovery.isPending}
            preview={discovery.data}
            error={discovery.error && !configIssuesOf(discovery.error) ? discovery.error : null}
            onCheck={checkSetup}
          />
        ) : null}
      </div>
    );
  }

  /** Details: the name, the project, who can use the Source, and its schedule. */
  function detailsSection(): ReactNode {
    return (
      <div className="space-y-6">
        <NameField name={name} suggested={!nameEdited && suggestedName !== null} onNameChange={changeName} error={nameError} />
        <ProjectField projectKey={projectKey} onChange={setProjectKey} routedByField={routedByField} />
        {sharedWorkspace ? (
          source ? (
            <ReadOnlyValue
              id="source-access"
              label={ACCESS_LABEL}
              value={accessChoiceLabel(source.access_policy)}
              hint={accessHint(source, sharedWorkspace)}
              copyable={false}
            />
          ) : (
            <AccessField value={access} onChange={setAccess} error={accessError} />
          )
        ) : null}
        {creating && executor === "device" && deviceChoice.chosen ? (
          <div className="space-y-2">
            <PropertyList items={[
              { label: "Computer", value: deviceChoice.chosen.name },
              ...gene.device_location_fields.map((key) => ({ label: typeSchema.fields.find((field) => field.key === key)?.label ?? key, value: String(values[key] ?? "") })),
            ]} />
            <p className="text-xs text-muted-foreground">
              Local sync sends the selected content to your Apive server. When the source is ready, choose Sync now on the Sources page.
            </p>
          </div>
        ) : null}
        <ScheduleField schedule={schedule} onChange={setSchedule} />
      </div>
    );
  }

  function sectionBody(section: SetupSection): ReactNode {
    if (section.key === "details") return detailsSection();
    if (!canEditConfig) {
      return (
        <p className="text-sm text-muted-foreground">
          {section.key === "connection"
            ? "Only the source owner can change its connection and content. You can still change its name, project and schedule."
            : `${OWNER_SET}.`}
        </p>
      );
    }
    return section.key === "connection" ? connectionSection(section) : scopeSection(section);
  }

  function sectionHeading(section: SetupSection): ReactNode {
    const description = section.groups[0]?.description;
    return (
      <div className="space-y-1">
        <h2 id={sectionHeadingId(section.key)} tabIndex={-1} className="scroll-mt-4 text-base font-semibold outline-none">
          {section.label}
        </h2>
        {description ? <p className="text-sm text-muted-foreground">{description}</p> : null}
      </div>
    );
  }

  const issueList = [
    ...sections.flatMap((section) =>
      section.key === "details"
        ? [
            ...(nameError ? [{ key: "name", label: "Source name", message: nameError }] : []),
            ...(accessError ? [{ key: "access", label: ACCESS_LABEL, message: accessError }] : []),
          ]
        : sectionFields(schema, section).flatMap((field) =>
            shownFieldIssues[field.key] ? [{ key: field.key, label: field.label, message: shownFieldIssues[field.key]! }] : [],
          ),
    ),
  ];

  // The form's own save errors, just above its buttons: one notice at a time.
  const formNotices = (
    <>
      {!creating && submitted && (issueList.length > 0 || generalIssues.length > 0) ? (
        <Notice tone="danger" icon={AlertTriangle} title="Correct these settings to save">
          <ul className="list-disc space-y-0.5 pl-4">
            {issueList.map((issue) => (
              <li key={issue.key}>{`${issue.label}: ${issue.message}`}</li>
            ))}
            {generalIssues.map((message) => (
              <li key={message}>{message}</li>
            ))}
          </ul>
        </Notice>
      ) : (
        generalIssues.map((message) => (
          <Notice key={message} tone="danger" icon={AlertTriangle} title="This configuration cannot be saved">
            {message}
          </Notice>
        ))
      )}
      {checkError ? (
        <Notice tone="danger" icon={AlertTriangle} title="Could not check these settings">
          {errorMessage(checkError)}
        </Notice>
      ) : null}
      {saveError ? (
        <Notice tone="danger" icon={AlertTriangle} title={source ? "Could not save the source" : "Could not create the source"}>
          {scopeChangeErrorMessage(saveError)}
        </Notice>
      ) : null}
      {runningSync.running && !runningSync.confirming ? (
        <Notice tone="warn" icon={RefreshCw} title="A sync of this source is running">
          Saving stops the sync first. What it already saved stays.
        </Notice>
      ) : null}
    </>
  );

  // Focusable, so a refusal with no field to correct moves focus here; hidden while it holds no notice.
  const noticesBlock = (
    <div id={FORM_NOTICES_ID} tabIndex={-1} className="space-y-3 outline-none empty:hidden">
      {formNotices}
    </div>
  );

  const dialogs = (
    <>
      <RunningSyncDialog
        open={runningSync.confirming}
        sourceName={source?.name ?? ""}
        stopping={runningSync.stopping}
        error={runningSync.error}
        onStop={runningSync.stopAndSave}
        onWait={runningSync.wait}
      />
      <LeaveDialog blocker={blocker} />
    </>
  );

  const cancel = (
    <Button type="button" variant="ghost" nativeButton={false} render={<Link to={SOURCES_PATH} />}>
      Cancel
    </Button>
  );

  if (creating) {
    const previous = sections[currentIndex - 1];
    const last = currentIndex === sections.length - 1;
    return (
      <div className="grid gap-6 lg:grid-cols-[15rem_minmax(0,1fr)]">
        <StepRail aria-label="Setup steps" steps={railSteps} current={currentKey} onSelect={(key) => goToSection(key as SetupSectionKey)} />
        <form
          noValidate
          aria-labelledby={sectionHeadingId(current.key)}
          className="min-w-0 space-y-5"
          onSubmit={(event) => {
            event.preventDefault();
            // A dialog's form, such as New project, submits through the React tree too; only this form moves on.
            if (event.target !== event.currentTarget) return;
            if (last) void submit();
            else void nextStep();
          }}
        >
          {sectionHeading(current)}
          {runsOnlyOnDevice && gene.device_location_fields.length > 0 ? (
            <span className="sr-only" role="status">
              {current.key === "connection" && deviceChoice.ready ? "Computer connected. Choose a folder to sync." : null}
            </span>
          ) : null}
          <SetupDeviceContext.Provider value={pickerDeviceId}>
            <TeamsComputerContext.Provider value={teamsComputer}>
              <SetupSitePageContext.Provider value={sitePage}>{sectionBody(current)}</SetupSitePageContext.Provider>
            </TeamsComputerContext.Provider>
          </SetupDeviceContext.Provider>
          {noticesBlock}
          {/* Pressing a button here keeps focus in the field: leaving a field shows its check's status above, which
              would move these buttons before the press ends and lose the click. Next and Create check what the
              field holds themselves. */}
          <div
            className="flex flex-wrap items-center justify-between gap-2 border-t pt-4"
            onMouseDown={(event) => {
              if ((event.target as HTMLElement).closest("button")) event.preventDefault();
            }}
          >
            <div>
              {previous ? (
                <Button type="button" variant="outline" onClick={() => goToSection(previous.key)}>
                  Back
                </Button>
              ) : null}
            </div>
            <div className="flex flex-wrap items-center justify-end gap-2">
              {last && awaitsDevice ? (
                <p className="text-xs text-muted-foreground">{`Create source waits for the computer that runs this source. Its status is in the ${sections[0]!.label} step.`}</p>
              ) : null}
              {!last && current.key === "connection" && siteAwaitsComputer && attempted.has("connection") ? (
                <p className="text-xs text-muted-foreground">Next waits for the computer that checks the site. Its status is above.</p>
              ) : null}
              {cancel}
              {current.key === "connection" && needsFirstComputer ? null : last ? (
                <Button type="submit" disabled={saving || awaitsDevice}>
                  {saveLabel}
                </Button>
              ) : (
                <Button type="submit" disabled={checkingStep !== null}>
                  {checkingStep === "site" ? "Checking the site…" : checkingStep === "settings" ? "Checking the settings…" : "Next"}
                </Button>
              )}
            </div>
          </div>
        </form>
        {dialogs}
      </div>
    );
  }

  // Why Save changes cannot run while the form has changes, beside it, since the status that says so may be scrolled away.
  const saveWaits = awaitsDevice
    ? `Save changes waits for the computer that runs this source. Its status is in the ${sections.find((section) => section.key === "connection")!.label} section.`
    : scopeRefused
      ? `Save changes waits until the scope change can be made. The reason is in the ${sections.find((section) => section.key === "scope")!.label} section.`
      : null;
  return (
    <div className="grid gap-6 lg:grid-cols-[12rem_minmax(0,1fr)]">
      <SectionNav
        aria-label="Settings sections"
        className="lg:sticky lg:top-4 lg:self-start"
        sections={sections.map((section) => ({ key: section.key, label: section.label, errorCount: issueCounts[section.key] ?? 0 }))}
        current={inView}
        onSelect={(key) => goToSection(key as SetupSectionKey)}
      />
      <form
        noValidate
        aria-label="Source settings"
        // A control that takes focus scrolls into view above the sticky bar, not under it.
        className="min-w-0 space-y-10 [&_:is(a,button,input,select,summary,textarea,[tabindex])]:scroll-mb-24"
        onSubmit={(event) => {
          event.preventDefault();
          // A dialog's form, such as New project, submits through the React tree too; only this form saves.
          if (event.target === event.currentTarget) void submit();
        }}
      >
        <SetupDeviceContext.Provider value={pickerDeviceId}>
          {sections.map((section) => (
            <section
              key={section.key}
              ref={(element) => {
                sectionElements.current[section.key] = element;
              }}
              data-section={section.key}
              aria-labelledby={sectionHeadingId(section.key)}
              className="space-y-5"
            >
              {sectionHeading(section)}
              <TeamsComputerContext.Provider value={teamsComputer}>{sectionBody(section)}</TeamsComputerContext.Provider>
            </section>
          ))}
        </SetupDeviceContext.Provider>
        {noticesBlock}
        <div className="sticky bottom-0 z-10 flex items-center justify-end gap-2 border-t bg-canvas py-3">
          {saveWaits ? <p className="min-w-0 flex-1 text-xs text-muted-foreground">{saveWaits}</p> : null}
          {cancel}
          <Button type="submit" disabled={saving || scopeRefused || awaitsDevice || !dirty}>
            {saveLabel}
          </Button>
        </div>
      </form>
      {dialogs}
    </div>
  );
}

function RunningSyncDialog({
  open,
  sourceName,
  stopping,
  error,
  onStop,
  onWait,
}: {
  open: boolean;
  sourceName: string;
  stopping: boolean;
  error: unknown;
  onStop: () => void;
  onWait: () => void;
}) {
  return (
    <Dialog open={open} onOpenChange={(nextOpen) => (nextOpen ? undefined : onWait())}>
      <DialogContent showCloseButton={false}>
        <DialogHeader>
          <DialogTitle>Stop the sync and save?</DialogTitle>
          <DialogDescription>
            A sync of {sourceName} is running, and these settings can be saved only once it has ended. Stopping keeps what the
            sync already saved. To keep the sync, wait for it to finish, then save again.
          </DialogDescription>
        </DialogHeader>
        {error ? (
          <p role="alert" className="text-sm text-tone-danger-foreground">
            {errorMessage(error)}
          </p>
        ) : null}
        <DialogFooter>
          <Button variant="outline" onClick={onWait}>
            Wait
          </Button>
          <Button onClick={onStop} disabled={stopping}>
            {stopping ? "Stopping the sync…" : "Stop the sync and save"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** Asks before an in-app link leaves the page with unsaved changes. */
function LeaveDialog({ blocker }: { blocker: Blocker }) {
  function stay() {
    if (blocker.state === "blocked") blocker.reset();
  }
  function leave() {
    if (blocker.state === "blocked") blocker.proceed();
  }
  return (
    <Dialog open={blocker.state === "blocked"} onOpenChange={(open) => (open ? undefined : stay())}>
      <DialogContent showCloseButton={false}>
        <DialogHeader>
          <DialogTitle>Leave without saving?</DialogTitle>
          <DialogDescription>Your changes to this source are not saved. They are lost if you leave this page.</DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" onClick={stay}>
            Keep editing
          </Button>
          <Button variant="destructive" onClick={leave}>
            Leave without saving
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
