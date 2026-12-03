import { expect, test } from "vitest";
import {
  entityPath,
  entitySearchPath,
  memoryPath,
  newSourcePath,
  projectMemoriesPath,
  projectPath,
  repositorySetupOf,
  repositorySetupPath,
  reviewPath,
  sourceEvaluationPath,
  sourceSettingsPath,
} from "./paths";

test("links one memory, review or project by its encoded id", () => {
  expect(memoryPath("mem-1")).toBe("/memories/mem-1");
  expect(reviewPath("rev 9")).toBe("/review/rev%209");
  expect(projectPath("PAYROLL_V2")).toBe("/projects/PAYROLL_V2");
  expect(projectPath("R&D")).toBe("/projects/R%26D");
});

test("opens the Memories list filtered to a project", () => {
  expect(projectMemoriesPath("PAYROLL_V2")).toBe("/memories?project=PAYROLL_V2");
  expect(projectMemoriesPath("R&D")).toBe("/memories?project=R%26D");
});

test("opens the Evaluation page scoped to a source", () => {
  expect(sourceEvaluationPath("src-wiki")).toBe("/evaluation?source_id=src-wiki");
});

test("opens the type picker, a new Source of one type, and a Source's settings at a section", () => {
  expect(newSourcePath()).toBe("/sources/new");
  expect(newSourcePath("documentation_website")).toBe("/sources/new/documentation_website");
  expect(sourceSettingsPath("src-wiki")).toBe("/sources/src-wiki/settings");
  expect(sourceSettingsPath("src wiki", "details")).toBe("/sources/src%20wiki/settings?step=details");
});

test("opens one entity by its id, and the Entities list searched for a name", () => {
  expect(entityPath(42)).toBe("/entities/42");
  expect(entitySearchPath("Cut-off")).toBe("/entities?search=Cut-off");
  expect(entitySearchPath("R&D team")).toBe("/entities?search=R%26D+team");
});

test("opens a new GitHub repository with the site's repository, the pasted page and where it runs", () => {
  expect(
    repositorySetupPath({
      repoUrl: "https://github.example.com/acme/handbook",
      pageUrl: "https://pages.github.example.com/acme/handbook/latest/setup/",
      executor: "device",
      device: "dev-1",
    }),
  ).toBe(
    "/sources/new/github_repo?repo_url=https%3A%2F%2Fgithub.example.com%2Facme%2Fhandbook" +
      "&page_url=https%3A%2F%2Fpages.github.example.com%2Facme%2Fhandbook%2Flatest%2Fsetup%2F&executor=device&device=dev-1",
  );
  expect(repositorySetupPath({ repoUrl: "", pageUrl: "https://x.pages.github.io/", executor: "server" })).toBe(
    "/sources/new/github_repo?repo_url=&page_url=https%3A%2F%2Fx.pages.github.io%2F&executor=server",
  );
});

test("reads what a new GitHub repository was opened with, and nothing without it", () => {
  const path = repositorySetupPath({ repoUrl: "https://github.example.com/acme/handbook", pageUrl: "https://docs.example.com/a/", executor: "device", device: "dev-1" });
  expect(repositorySetupOf(new URL(path, "https://admin.example.com").searchParams)).toEqual({
    repoUrl: "https://github.example.com/acme/handbook",
    pageUrl: "https://docs.example.com/a/",
    executor: "device",
    device: "dev-1",
  });
  expect(repositorySetupOf(new URLSearchParams("step=scope"))).toBeNull();
});
