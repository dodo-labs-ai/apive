import { expect, test } from "vitest";
import { SOURCE_TYPE_FORMS, sourceTypeSchema } from "@/test/sourceTypeForms";
import {
  groupFields,
  issueCountsBySection,
  sectionComplete,
  sectionFields,
  sectionOfStep,
  sectionSummary,
  setupSections,
} from "./setupSteps";

test("every type has three sections: its connection groups, its content then options groups, and Details", () => {
  const teams = setupSections(sourceTypeSchema("teams"));

  expect(teams.map((section) => [section.key, section.label, section.groups.map((group) => group.key)])).toEqual([
    ["connection", "Teams session", ["connection"]],
    ["scope", "Conversations to sync", ["scope", "sync"]],
    ["details", "Details", []],
  ]);
  for (const gene of SOURCE_TYPE_FORMS.genes) {
    expect(setupSections(sourceTypeSchema(gene.name)).map((section) => section.key), gene.name).toEqual(["connection", "scope", "details"]);
  }
});

test("?step= opens a section only by its key", () => {
  for (const key of ["connection", "scope", "details"]) expect(sectionOfStep(key)).toBe(key);
  for (const other of ["sync", "basics", "project", "elsewhere"]) expect(sectionOfStep(other)).toBeNull();
  expect(sectionOfStep(null)).toBeNull();
});

test("a section draws its groups' fields in their declared order", () => {
  const jira = sourceTypeSchema("jira");

  expect(groupFields(jira, "connection").map((field) => field.key)).toEqual(["base_url", "auth_mode", "pat"]);
  expect(sectionFields(jira, setupSections(jira)[0]!).map((field) => field.key)).toEqual(["base_url", "auth_mode", "pat"]);
});

test("an options group is complete with its working defaults, and a content section needs its required fields", () => {
  const teams = sourceTypeSchema("teams");
  const scope = setupSections(teams)[1]!;

  expect(sectionComplete(teams, scope, { values: {} })).toBe(false);
  expect(sectionComplete(teams, scope, { values: { conversation_ids: ["19:a"] } })).toBe(true);
});

test("field issues count against their section", () => {
  const confluence = sourceTypeSchema("confluence");

  expect(issueCountsBySection(confluence, setupSections(confluence), ["base_url", "pat", "spaces", null, "vault_id"])).toEqual({
    connection: 2,
    scope: 1,
  });
});

test("a completed section's summary names its visible values: a URL's host, a choice's label and a list's count", () => {
  const confluence = sourceTypeSchema("confluence");
  const [connection, scope] = setupSections(confluence);
  const state = {
    values: { base_url: "https://wiki.example.com/confluence", pat: "secret", sync_mode: "space", spaces: ["ENG", "OPS"], exclude_labels: ["draft"] },
  };

  expect(sectionSummary(confluence, connection!, state)).toBe("wiki.example.com");
  expect(sectionSummary(confluence, scope!, state)).toBe("Whole space; Spaces to Sync: 2");
});
