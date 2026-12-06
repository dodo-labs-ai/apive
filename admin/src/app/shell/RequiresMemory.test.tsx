import { screen, waitFor } from "@testing-library/react";
import { useLocation } from "react-router-dom";
import { afterEach, expect, test, vi } from "vitest";
import { OSS_EDITION_ROUTE, errorResponse, type Route } from "@/test/fakeApi";
import { renderRoutes } from "@/test/renderRoutes";
import { RequiresMemory } from "./RequiresMemory";

afterEach(() => {
  vi.unstubAllGlobals();
});

function CurrentLocation() {
  return <output aria-label="Location">{useLocation().pathname}</output>;
}

function openReview(capability: Route) {
  return renderRoutes(
    [
      {
        path: "review",
        element: (
          <>
            <RequiresMemory>
              <h1>Review page</h1>
            </RequiresMemory>
            <CurrentLocation />
          </>
        ),
      },
      { path: "sources", element: <h1>Sources page</h1> },
    ],
    { path: "/review", api: { "GET /.well-known/apive": capability } },
  );
}

test("a Memory page keeps its address and shows nothing while the server's edition loads", async () => {
  let answer: ((body: Response) => void) | null = null;
  openReview(() => new Promise<Response>((resolve) => (answer = resolve)));

  await waitFor(() => expect(answer).not.toBeNull());
  expect(screen.getByRole("status", { name: "Location" })).toHaveTextContent("/review");
  expect(screen.queryByRole("heading", { name: "Review page" })).not.toBeInTheDocument();
  answer!(
    new Response(JSON.stringify({ edition: "cloud" }), { status: 200, headers: { "Content-Type": "application/json" } }),
  );
  expect(await screen.findByRole("heading", { name: "Review page" })).toBeInTheDocument();
});

test("a server whose capability document cannot be read keeps its Memory pages", async () => {
  openReview(() => errorResponse(500, "unavailable"));

  expect(await screen.findByRole("heading", { name: "Review page" })).toBeInTheDocument();
});

test("an open-source server sends a Memory page to Sources", async () => {
  const { router } = openReview(OSS_EDITION_ROUTE["GET /.well-known/apive"]!);

  expect(await screen.findByRole("heading", { name: "Sources page" })).toBeInTheDocument();
  await waitFor(() => expect(router.state.location.pathname).toBe("/sources"));
});
