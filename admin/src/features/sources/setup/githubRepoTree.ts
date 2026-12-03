import { useQuery } from "@tanstack/react-query";
import { unwrap, useApi, type components } from "@/api";
import type { RepoItem } from "./model/githubRepoPaths";
import type { ServerConfig } from "./model/configForm";

/** How many files the tree lists at most; a larger repository is narrowed by search. */
export const REPO_TREE_LIMIT = 2_000;

export type PagesSource = components["schemas"]["GitHubRepoPagesSourceResponse"];

export interface RepoTree {
  items: RepoItem[];
  /** The repository holds more files than the tree lists. */
  truncated: boolean;
  /** Where the GitHub Pages site of `pageUrl` keeps its pages, when the tree was asked for one. */
  pagesSource: PagesSource | null;
}

function text(config: ServerConfig, key: string): string {
  return typeof config[key] === "string" ? (config[key] as string).trim() : "";
}

/**
 * A GitHub repository's folders and files for the path picker, loaded when
 * `requested` is true, as the server lists them (`browse-tree`). Both pickers
 * of the form, include and exclude, share one tree for the repository, ref
 * and file types. With `pageUrl`, a page of a GitHub Pages site built from the
 * repository, the server also says where the site keeps its pages.
 */
export function useRepoTree(config: ServerConfig, sourceId: string | undefined, requested: boolean, pageUrl?: string) {
  const api = useApi();
  const repoUrl = text(config, "repo_url");
  const ref = text(config, "ref");
  const includeExtensions = config.include_extensions;
  return useQuery({
    queryKey: ["github-repo-tree", sourceId ?? null, repoUrl, ref, includeExtensions, pageUrl ?? null] as const,
    queryFn: async (): Promise<RepoTree> => {
      const tree = await unwrap(
        api.POST("/api/v1/genes/github_repo/browse-tree", {
          body: { config: { ...config }, limit: REPO_TREE_LIMIT, source_id: sourceId ?? null, ...(pageUrl ? { page_url: pageUrl } : {}) },
        }),
      );
      return { items: tree.items, truncated: tree.truncated, pagesSource: tree.pages_source ?? null };
    },
    enabled: requested && repoUrl !== "",
    retry: false,
    staleTime: Infinity,
  });
}
