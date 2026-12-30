import createClient, { type Client } from "openapi-fetch";
import { ApiError, NoWorkspaceError, describeErrorBody, errorCodeOf, errorDetailOf } from "./errors";
import type { AdminPaths } from "./paths";
import { RESOURCE_PREFIX, type WorkspaceController, type WorkspaceTarget } from "./workspace";

export type ApiClient = Client<AdminPaths>;

const WORKSPACE_QUERY_PARAM = "workspace_id";

/** Routes a same-origin resource link exactly as the API client routes a request. */
export function workspaceResourceUrl(href: string, target: WorkspaceTarget | null, origin = window.location.origin): string {
  const url = new URL(href, origin);
  if (url.origin !== new URL(origin).origin || !(url.pathname === RESOURCE_PREFIX || url.pathname.startsWith(`${RESOURCE_PREFIX}/`))) {
    return href;
  }
  if (target === null) throw new NoWorkspaceError();
  url.pathname = target.resourceBaseUrl + url.pathname.slice(RESOURCE_PREFIX.length);
  if (target.workspaceId) url.searchParams.set(WORKSPACE_QUERY_PARAM, target.workspaceId);
  return url.href;
}

/** Creates the typed Admin API client bound to the current workspace target. */
export function createApiClient(workspace: WorkspaceController, origin = window.location.origin): ApiClient {
  // Route the final URL before constructing the request. Rebuilding a Request chains
  // its abort signal through a temporary request that the runtime can collect.
  class WorkspaceRequest extends Request {
    constructor(input: RequestInfo | URL, init?: RequestInit) {
      super(input instanceof Request ? input : workspaceResourceUrl(String(input), workspace.current(), origin), init);
    }
  }

  return createClient<AdminPaths>({ baseUrl: origin, Request: WorkspaceRequest });
}

interface FetchResult<T> {
  data?: T;
  error?: unknown;
  response: Response;
}

/**
 * Returns the response data, or throws an `ApiError` carrying the server's
 * message and, for a coded refusal, its code and the rest of its detail.
 */
export async function unwrap<T>(call: Promise<FetchResult<T>>): Promise<T> {
  const { data, error, response } = await call;
  if (!response.ok) {
    throw new ApiError(response.status, describeErrorBody(error, response.status), errorCodeOf(error), errorDetailOf(error));
  }
  return data as T;
}
