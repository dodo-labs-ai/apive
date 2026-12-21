import { Plus } from "lucide-react";
import { lazy, Suspense, useState } from "react";
import { isReservedProjectKey, useHasMemory, useProjectListQuery } from "@/api";
import { ChoiceGroup, FormField } from "@/patterns";
import { Button } from "@/ui/button";
import { Input } from "@/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/ui/select";
import { Switch } from "@/ui/switch";
import { ACCESS_CHOICES, type AccessPolicy } from "../model/sourceAccess";
import { scheduleIntervalChoices, scheduleIntervalLabel, type SyncSchedule } from "./model/details";

// Loaded when it opens, so the Sources pages and the Projects feature do not import each other.
const CreateProjectDialog = lazy(() =>
  import("@/features/projects").then((module) => ({ default: module.CreateProjectDialog })),
);

/** The label of who can use the Source, on create and where the settings page shows it. */
export const ACCESS_LABEL = "Who can use this source?";

const NAME_HINT = "Use a name your workspace members will recognize.";
const SUGGESTED_NAME_HINT = "Suggested from what this source reads. Change it to any name your workspace members will recognize.";

/** The Source's name; `suggested` says it still shows the name config-check suggested, which follows the settings until edited. */
export function NameField({
  name,
  suggested,
  onNameChange,
  error,
}: {
  name: string;
  suggested: boolean;
  onNameChange: (name: string) => void;
  error?: string;
}) {
  return (
    <FormField
      label="Source name"
      htmlFor="source-name"
      hint={suggested ? SUGGESTED_NAME_HINT : NAME_HINT}
      hintId="source-name-hint"
      error={error}
      errorId="source-name-error"
    >
      <Input
        id="source-name"
        value={name}
        autoComplete="off"
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? "source-name-error source-name-hint" : "source-name-hint"}
        onChange={(event) => onNameChange(event.target.value)}
      />
    </FormField>
  );
}

export function AccessField({
  value,
  onChange,
  error,
}: {
  value: AccessPolicy | null;
  onChange: (value: AccessPolicy) => void;
  error?: string;
}) {
  return (
    <div className="space-y-1.5">
      <p id="source-access-label" className="text-sm font-medium">
        {ACCESS_LABEL}
      </p>
      <ChoiceGroup
        id="source-access"
        aria-labelledby="source-access-label"
        aria-describedby={error ? "source-access-error" : undefined}
        aria-invalid={Boolean(error)}
        choices={ACCESS_CHOICES.map((choice) => ({ value: choice.value, label: choice.label, description: choice.description }))}
        value={value ?? ""}
        onValueChange={(next) => onChange(next as AccessPolicy)}
      />
      {error ? (
        <p id="source-access-error" className="text-xs text-tone-danger-foreground">
          {error}
        </p>
      ) : null}
      <p className="text-xs text-muted-foreground">You can change this later with “Change who can use this source” in the source's menu.</p>
    </div>
  );
}

const NO_PROJECT = "";

/** Optional grouping, available once a project exists or when managing memories. */
export function ProjectField({
  projectKey,
  onChange,
  routedByField,
}: {
  projectKey: string | null;
  onChange: (projectKey: string | null) => void;
  /** The Source routes memories by a configuration field, which this field does not change. */
  routedByField: boolean;
}) {
  const projectList = useProjectListQuery();
  const hasMemory = useHasMemory() === true;
  const [createOpen, setCreateOpen] = useState(false);
  if (routedByField) {
    return <p className="text-sm text-muted-foreground">This source puts each item in the project its repository maps to.</p>;
  }
  const projects = (projectList.data?.data ?? []).filter((project) => !isReservedProjectKey(project.key));
  if (!hasMemory && !projectKey && projects.length === 0) return null;
  const names = new Map(projects.map((project) => [project.key, project.name]));
  const canCreate = projectList.data?.can_manage ?? false;

  return (
    <div className="space-y-3">
      <FormField label="Project" htmlFor="source-project" hint="Optional. Group this source with others on the same topic." hintId="source-project-hint">
        <Select
          value={projectKey ?? NO_PROJECT}
          onValueChange={(next) => {
            if (typeof next === "string") onChange(next === NO_PROJECT ? null : next);
          }}
        >
          <SelectTrigger id="source-project" aria-describedby="source-project-hint" className="w-full sm:w-80">
            <SelectValue>
              {(value: string) => (value === NO_PROJECT ? "No project" : (names.get(value) ?? value))}
            </SelectValue>
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={NO_PROJECT}>No project</SelectItem>
            {projects.map((project) => (
              <SelectItem key={project.key} value={project.key}>
                {project.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </FormField>
      {canCreate ? (
        <Button type="button" variant="outline" size="sm" onClick={() => setCreateOpen(true)}>
          <Plus />
          New project
        </Button>
      ) : null}
      {createOpen ? (
        <Suspense fallback={null}>
          <CreateProjectDialog open={createOpen} onOpenChange={setCreateOpen} onCreated={(project) => onChange(project.key)} />
        </Suspense>
      ) : null}
    </div>
  );
}

export function ScheduleField({ schedule, onChange }: { schedule: SyncSchedule; onChange: (schedule: SyncSchedule) => void }) {
  return (
    <div className="space-y-4">
      <div className="flex items-start gap-3">
        <Switch
          id="source-schedule-enabled"
          aria-describedby="source-schedule-hint"
          checked={schedule.enabled}
          onCheckedChange={(enabled) => onChange({ ...schedule, enabled })}
        />
        <div className="space-y-0.5">
          <label htmlFor="source-schedule-enabled" className="text-sm font-medium">
            Sync automatically
          </label>
          <p id="source-schedule-hint" className="text-xs text-muted-foreground">
            You can still sync by hand at any time.
          </p>
        </div>
      </div>
      {schedule.enabled ? (
        <FormField label="Frequency" htmlFor="source-schedule-interval">
          <Select
            value={String(schedule.interval_minutes)}
            onValueChange={(next) => {
              if (typeof next === "string") onChange({ ...schedule, interval_minutes: Number(next) });
            }}
          >
            <SelectTrigger id="source-schedule-interval" className="w-full sm:w-60">
              <SelectValue>{(value: string) => scheduleIntervalLabel(Number(value))}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              {scheduleIntervalChoices(schedule.interval_minutes).map((interval) => (
                <SelectItem key={interval.minutes} value={String(interval.minutes)}>
                  {interval.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </FormField>
      ) : null}
    </div>
  );
}
