import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useLocation } from "react-router-dom";
import { afterEach, expect, test, vi } from "vitest";
import { OSS_EDITION_ROUTE, type Route } from "@/test/fakeApi";
import { renderRoutes } from "@/test/renderRoutes";
import { SOURCE_TYPE_FORMS } from "@/test/sourceTypeForms";
import { AddSourcePage } from "./AddSourcePage";

afterEach(() => {
  vi.unstubAllGlobals();
});

function CurrentLocation() {
  const location = useLocation();
  return <output aria-label="Location">{location.pathname}</output>;
}

function renderPicker(localSync: "online" | "offline" = "online", routes: Record<string, Route> = {}) {
  return renderRoutes(
    [
      { path: "/sources/new", element: <AddSourcePage /> },
      { path: "*", element: <CurrentLocation /> },
    ],
    {
      path: "/sources/new",
      api: {
        "GET /api/v1/genes": () => SOURCE_TYPE_FORMS.genes,
        "GET /api/cloud/local-agent/status": () => ({ status: localSync, last_seen_at: null, checked_at: "", stale_after_seconds: 60 }),
        ...routes,
      },
    },
  );
}

test("lists every registered type", async () => {
  renderPicker();

  const types = await screen.findByRole("list", { name: "Source types" });
  const names = within(types)
    .getAllByRole("link")
    .map((link) => link.textContent);
  expect(names.some((name) => name?.includes("Confluence"))).toBe(true);
  expect(names.some((name) => name?.includes("Microsoft Teams"))).toBe(true);

  await userEvent.click(within(types).getByRole("link", { name: /Documentation website/ }));
  expect(await screen.findByRole("status", { name: "Location" })).toHaveTextContent("/sources/new/documentation_website");
});

test("each type names where its syncs can run", async () => {
  renderPicker("offline");

  const types = await screen.findByRole("list", { name: "Source types" });
  const local = within(types).getByRole("link", { name: /Local Repository/ });
  expect(within(local).getByText("Local sync")).toBeInTheDocument();
  expect(await within(local).findByText("Local sync offline")).toBeInTheDocument();
  expect(within(within(types).getByRole("link", { name: /Microsoft Teams/ })).getByText("Local sync")).toBeInTheDocument();
  const jira = within(types).getByRole("link", { name: /Jira/ });
  expect(within(jira).getByText("Cloud or local sync")).toBeInTheDocument();
  expect(within(jira).getByText("Local sync offline")).toBeInTheDocument();
});

test("a coding agent shows the commands that install its memory-tools plugin", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
  renderPicker();

  const agents = await screen.findByRole("list", { name: "Coding agents" });
  await userEvent.click(within(agents).getByRole("button", { name: /Claude Code/ }));

  const dialog = await screen.findByRole("dialog", { name: "Set up Claude Code" });
  expect(within(dialog).getByText(/records nothing on its own/)).toBeInTheDocument();
  expect(within(dialog).queryByText(/session windows/)).not.toBeInTheDocument();
  expect(within(dialog).getByText("/plugin marketplace add dodo-labs-ai/apive")).toBeInTheDocument();
  expect(within(dialog).getByText("/plugin install memory@apive")).toBeInTheDocument();
  await userEvent.click(within(dialog).getByRole("button", { name: "Copy /plugin install memory@apive" }));
  expect(writeText).toHaveBeenCalledWith("/plugin install memory@apive");
});

test("the coding agents offer search over the sources, and Memory only on a server that has it", async () => {
  renderPicker("online", OSS_EDITION_ROUTE);

  const agents = await screen.findByRole("list", { name: "Coding agents" });
  expect(await within(agents).findByText("Install the Apive plugin so Claude Code can search your sources.")).toBeInTheDocument();
  expect(screen.getByText("Let your coding agent search your sources and cite them.")).toBeInTheDocument();
  expect(screen.queryByText(/memory tools|remember/i)).not.toBeInTheDocument();
});
