import { vi } from "vitest";

export type Route = (request: Request) => unknown;

/** The capability document of a server with the Memory module, which every fake server answers unless a test routes its own. */
export const CLOUD_CAPABILITY = {
  protocol: "apive",
  protocol_version: 1,
  edition: "cloud",
  api_base: "/api/v1",
  health_path: "/healthz",
  authentication: { required: true, scheme: "bearer" },
};

/** The capability document of an open-source server, which has no Memory. */
export const OSS_CAPABILITY = {
  ...CLOUD_CAPABILITY,
  edition: "oss",
  health_path: "/api/v1/health",
  authentication: { required: false, scheme: "none" },
};

/** The route of the capability document, to pass for a test that needs the open-source edition. */
export const OSS_EDITION_ROUTE: Record<string, Route> = { "GET /.well-known/apive": () => OSS_CAPABILITY };

/**
 * Replaces `fetch` with a router keyed by "METHOD /path". A route returns the
 * JSON body of a 200 response, or a `Response` to answer with another status.
 * Unmatched requests fail the test, so a page cannot silently depend on an
 * endpoint. The capability document answers the Cloud edition unless the test
 * routes its own.
 */
export function fakeFetch(testRoutes: Record<string, Route>) {
  const routes: Record<string, Route> = { "GET /.well-known/apive": () => CLOUD_CAPABILITY, ...testRoutes };
  const calls: Request[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = input instanceof Request ? input : new Request(input, init);
    calls.push(request);
    const key = `${request.method} ${new URL(request.url).pathname}`;
    const route = routes[key];
    if (!route) throw new Error(`Unexpected request: ${key}`);
    const body = await route(request);
    if (body instanceof Response) return body;
    return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
  });
  vi.stubGlobal("fetch", fetchMock);
  return { calls, fetchMock };
}

/** A JSON error response with FastAPI's `detail` body. */
export function errorResponse(status: number, detail: unknown): Response {
  return new Response(JSON.stringify({ detail }), { status, headers: { "Content-Type": "application/json" } });
}
