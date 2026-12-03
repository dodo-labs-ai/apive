/**
 * Paths of the product pages, for links from one page to another. Each page
 * reads its own URL parameters with the names declared here, so a link and
 * the page it opens cannot disagree.
 */
export const MEMORIES_PATH = "/memories";
export const REVIEW_PATH = "/review";
export const EVALUATION_PATH = "/evaluation";
export const SOURCES_PATH = "/sources";
export const PROJECTS_PATH = "/projects";
export const ENTITIES_PATH = "/entities";

/** The Memories parameter that narrows the list to one project, by its key. */
export const MEMORIES_PROJECT_PARAM = "project";
/** The Evaluation parameter that scopes the page to one source, by its id. */
export const EVALUATION_SOURCE_PARAM = "source_id";
/** The Entities parameter that narrows the list to names matching a search. */
export const ENTITIES_SEARCH_PARAM = "search";
/** The Source settings parameter that opens one section, by its key: `connection`, `scope` or `details`. */
export const SOURCE_SETTINGS_STEP_PARAM = "step";

export function memoryPath(memoryId: string): string {
  return `${MEMORIES_PATH}/${encodeURIComponent(memoryId)}`;
}

export function reviewPath(reviewId: string): string {
  return `${REVIEW_PATH}/${encodeURIComponent(reviewId)}`;
}

export function projectPath(projectKey: string): string {
  return `${PROJECTS_PATH}/${encodeURIComponent(projectKey)}`;
}

export function entityPath(entityId: number): string {
  return `${ENTITIES_PATH}/${entityId}`;
}

/** The Entities list narrowed to names matching `name`, such as an entity a memory mentions. */
export function entitySearchPath(name: string): string {
  return `${ENTITIES_PATH}?${new URLSearchParams({ [ENTITIES_SEARCH_PARAM]: name })}`;
}

/** The Memories list narrowed to one project. */
export function projectMemoriesPath(projectKey: string): string {
  return `${MEMORIES_PATH}?${new URLSearchParams({ [MEMORIES_PROJECT_PARAM]: projectKey })}`;
}

/** The Evaluation page scoped to one source. */
export function sourceEvaluationPath(sourceId: string): string {
  return `${EVALUATION_PATH}?${new URLSearchParams({ [EVALUATION_SOURCE_PARAM]: sourceId })}`;
}

/** The Add source type picker, or with a type, the page that creates a Source of that type. */
export function newSourcePath(sourceType?: string): string {
  return sourceType === undefined ? `${SOURCES_PATH}/new` : `${SOURCES_PATH}/new/${encodeURIComponent(sourceType)}`;
}

/**
 * The parameters a new GitHub repository Source opens with when a documentation site's check found that the site
 * needs a GitHub sign-in: the repository the site's URL names, the page the person pasted, and where the Source runs.
 */
export const REPOSITORY_SETUP_PARAMS = { repoUrl: "repo_url", pageUrl: "page_url", executor: "executor", device: "device" } as const;

export interface RepositorySetup {
  /** The repository's URL, empty when the site's host names none, such as a privately published site. */
  repoUrl: string;
  pageUrl: string;
  executor: string;
  /** The computer chosen to run the Source, on My computer. */
  device?: string;
}

/** The page that creates a GitHub repository Source for a documentation site that needs a GitHub sign-in. */
export function repositorySetupPath({ repoUrl, pageUrl, executor, device }: RepositorySetup): string {
  const params = new URLSearchParams({
    [REPOSITORY_SETUP_PARAMS.repoUrl]: repoUrl,
    [REPOSITORY_SETUP_PARAMS.pageUrl]: pageUrl,
    [REPOSITORY_SETUP_PARAMS.executor]: executor,
    ...(device ? { [REPOSITORY_SETUP_PARAMS.device]: device } : {}),
  });
  return `${newSourcePath("github_repo")}?${params}`;
}

/** What a new GitHub repository Source's page was opened with by a documentation site's check, or null. */
export function repositorySetupOf(params: URLSearchParams): RepositorySetup | null {
  const pageUrl = params.get(REPOSITORY_SETUP_PARAMS.pageUrl);
  const repoUrl = params.get(REPOSITORY_SETUP_PARAMS.repoUrl);
  if (pageUrl === null && repoUrl === null) return null;
  return {
    repoUrl: repoUrl ?? "",
    pageUrl: pageUrl ?? "",
    executor: params.get(REPOSITORY_SETUP_PARAMS.executor) ?? "server",
    device: params.get(REPOSITORY_SETUP_PARAMS.device) ?? undefined,
  };
}

/** The sections a Source's settings link can name. */
export const SOURCE_SETTINGS_STEPS = ["connection", "scope", "details"] as const;

export type SourceSettingsStep = (typeof SOURCE_SETTINGS_STEPS)[number];

/** One Source's settings, scrolled to a section when one is named. */
export function sourceSettingsPath(sourceId: string, step?: SourceSettingsStep): string {
  const path = `${SOURCES_PATH}/${encodeURIComponent(sourceId)}/settings`;
  return step === undefined ? path : `${path}?${new URLSearchParams({ [SOURCE_SETTINGS_STEP_PARAM]: step })}`;
}
