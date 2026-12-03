import { SOURCE_SETTINGS_STEPS, type SourceSettingsStep } from "@/lib/paths";
import { inDeclaredOrder } from "../../model/configGroups";
import {
  comparisonString,
  displayValue,
  missingRequired,
  visibleChoices,
  visibleFields,
  type ConfigField,
  type ConfigFormState,
  type ConfigGroup,
  type ConfigSchema,
} from "./configForm";

/**
 * The sections of source setup, in the order each answer depends on the one
 * before (Admin source setup §4): what the Source reads and how it signs in,
 * what it syncs, then the details that need both. Create shows them as three
 * steps; the settings page shows them as one page.
 *
 * | Section | Key | Holds |
 * |---|---|---|
 * | The type's `connection` groups | `connection` | Its namespace fields first, Where it runs, its sign-in fields and the chosen computer |
 * | The type's `content` groups, then its `options` groups | `scope` | What it syncs, settings with working defaults as a subsection, Check setup |
 * | Details | `details` | Name, Project, Access, Schedule |
 *
 * `?step=` names a section by its key.
 */

const SECTION_KEYS = SOURCE_SETTINGS_STEPS;

export type SetupSectionKey = SourceSettingsStep;

export interface SetupSection {
  key: SetupSectionKey;
  label: string;
  /** The type's groups the section draws, in order; Details holds none. */
  groups: ConfigGroup[];
}

/** The three sections of a type's setup, each labelled by its first group. */
export function setupSections(schema: ConfigSchema): SetupSection[] {
  const groups = inDeclaredOrder(schema.groups);
  const connection = groups.filter((group) => group.purpose === "connection");
  const content = [
    ...groups.filter((group) => group.purpose === "content"),
    ...groups.filter((group) => group.purpose === "options"),
  ];
  return [
    { key: "connection", label: connection[0]?.label ?? "Connection", groups: connection },
    { key: "scope", label: content[0]?.label ?? "What to sync", groups: content },
    { key: "details", label: "Details", groups: [] },
  ];
}

/** The section `?step=` names by its key; null for any other value. */
export function sectionOfStep(step: string | null): SetupSectionKey | null {
  return SECTION_KEYS.find((key) => key === step) ?? null;
}

/** The declared fields of a group, in the order a section draws them. */
export function groupFields(schema: ConfigSchema, groupKey: string): ConfigField[] {
  return inDeclaredOrder(schema.fields.filter((field) => field.group === groupKey));
}

/** The declared fields a section draws, in order. */
export function sectionFields(schema: ConfigSchema, section: SetupSection): ConfigField[] {
  return section.groups.flatMap((group) => groupFields(schema, group.key));
}

/** The section that draws a field, or null for a key the form does not declare. */
export function sectionOfField(schema: ConfigSchema, sections: readonly SetupSection[], key: string | null): SetupSectionKey | null {
  const group = key === null ? undefined : schema.fields.find((field) => field.key === key)?.group;
  if (group === undefined) return null;
  return sections.find((section) => section.groups.some((candidate) => candidate.key === group))?.key ?? null;
}

/** Whether every visible required field of the section has a value. */
export function sectionComplete(schema: ConfigSchema, section: SetupSection, state: ConfigFormState): boolean {
  const keys = new Set(sectionFields(schema, section).map((field) => field.key));
  return !missingRequired(schema, state).some((field) => keys.has(field.key));
}

/** How many field issues fall in each section. An issue for an undeclared key counts nowhere. */
export function issueCountsBySection(
  schema: ConfigSchema,
  sections: readonly SetupSection[],
  issueKeys: Iterable<string | null>,
): Partial<Record<SetupSectionKey, number>> {
  const counts: Partial<Record<SetupSectionKey, number>> = {};
  for (const key of issueKeys) {
    const section = sectionOfField(schema, sections, key);
    if (section !== null) counts[section] = (counts[section] ?? 0) + 1;
  }
  return counts;
}

function summaryPart(schema: ConfigSchema, field: ConfigField, state: ConfigFormState): string | null {
  const value = displayValue(field, state);
  if (Array.isArray(value)) return value.length > 0 ? `${field.label}: ${value.length}` : null;
  if (typeof value === "boolean" || comparisonString(value) === "") return null;
  if (field.field_type === "select") {
    return visibleChoices(schema, field, state).find((choice) => choice.value === value)?.label ?? value;
  }
  if (field.field_type === "url") {
    try {
      return new URL(value).host || value;
    } catch {
      return value;
    }
  }
  return value;
}

/**
 * One line naming what a completed section set: its visible, non-secret,
 * non-advanced values, a URL as its host, a list as its count and a choice
 * as its label. Flags are left out.
 */
export function sectionSummary(schema: ConfigSchema, section: SetupSection, state: ConfigFormState): string {
  const visible = new Set(visibleFields(schema, state).map((field) => field.key));
  return sectionFields(schema, section)
    .filter((field) => visible.has(field.key) && field.field_type !== "secret" && !field.advanced)
    .map((field) => summaryPart(schema, field, state))
    .filter((part): part is string => part !== null)
    .join("; ");
}
