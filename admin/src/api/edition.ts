import { useQuery, type QueryClient } from "@tanstack/react-query";
import { useApi } from "./ApiProvider";
import { unwrap } from "./client";

/**
 * Query keys of the server's capability document, which names its edition.
 * Apive Cloud has the Memory module; the open-source edition has not.
 */
export const editionQueryKeys = {
  capability: ["capability"] as const,
};

/**
 * Forgets what was cached for one workspace, keeping the capability document:
 * it describes the origin, not a workspace, so switching workspaces does not
 * hide and show the Memory pages again.
 */
export function clearWorkspaceData(queryClient: QueryClient): void {
  queryClient.getMutationCache().clear();
  queryClient.removeQueries({ predicate: (query) => query.queryKey[0] !== editionQueryKeys.capability[0] });
}

/** The edition a capability document names, or null when it names none. */
export function editionOf(document: unknown): string | null {
  if (typeof document !== "object" || document === null) return null;
  const edition = (document as { edition?: unknown }).edition;
  return typeof edition === "string" ? edition : null;
}

/** The confirmed edition, undefined while loading and null when unavailable. */
export function useServerEdition(): string | null | undefined {
  const api = useApi();
  const query = useQuery({
    queryKey: editionQueryKeys.capability,
    queryFn: () => unwrap(api.GET("/.well-known/apive")),
    select: editionOf,
    staleTime: Infinity,
  });
  return query.isError ? null : query.data;
}

/**
 * Whether the server has the Memory module, which the open-source edition
 * has not: `undefined` while its capability document loads. A server whose
 * document cannot be read is taken to have it, so its Memory pages report
 * their own failures instead of vanishing.
 */
export function useHasMemory(): boolean | undefined {
  const edition = useServerEdition();
  return edition === undefined ? undefined : edition !== "oss";
}
