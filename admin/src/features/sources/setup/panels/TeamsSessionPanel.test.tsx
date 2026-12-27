import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { renderWithApi } from "@/test/renderWithApi";
import { makeDevice, makeLocalSyncStatus } from "@/test/sourceFixtures";
import { setupJobRoutes, type FakeSetupJob } from "@/test/setupJobs";
import TeamsSessionPanel from "./TeamsSessionPanel";

afterEach(() => {
  vi.unstubAllGlobals();
});

function check(authenticated: boolean): FakeSetupJob {
  return {
    status: authenticated ? "succeeded" : "failed",
    result: {
      operation: "teams_auth_check",
      region: "amer",
      authenticated,
      expires_in_minutes: authenticated ? 50 : null,
      error: authenticated ? null : "No Teams session found: tokens missing",
    },
  };
}

test("an active session says so and can be checked again", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderWithApi(<TeamsSessionPanel sourceType="teams" config={{ region: "amer" }} />, setupJobRoutes({ teams_auth_check: check(true) }, created));

  expect(await screen.findByText("Teams session active")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Check again" })).toBeEnabled();
  expect(created).toEqual([{ device_id: "dev-1", source_id: "", source_type: "teams", operation: "teams_auth_check", payload: { region: "amer" } }]);
});

test("without a session Connect signs in on the computer, then checks again", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderWithApi(
    <TeamsSessionPanel sourceType="teams" sourceId="src-teams" config={{ region: "amer" }} />,
    setupJobRoutes(
      {
        teams_auth_check: (reads) => check(reads > 1),
        teams_auth: { status: "succeeded", result: { operation: "teams_auth", region: "amer", authenticated: true, token_count: 3, error: null } },
      },
      created,
    ),
  );

  expect(await screen.findByText("Connect Microsoft Teams")).toBeInTheDocument();
  expect(screen.getByText("No active Teams session was found. Connect to sign in on Alex's MacBook.")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Connect" }));

  expect(await screen.findByText("Teams session active")).toBeInTheDocument();
  expect(created.map((job) => job.operation)).toEqual(["teams_auth_check", "teams_auth", "teams_auth_check"]);
  expect(created[1]).toMatchObject({ device_id: "dev-1", source_id: "src-teams", payload: { region: "amer" } });
});

const blocked = { playwright: false, cookie_reader: true, chrome: "available" as const };
const capable = { ...blocked, playwright: true, cookie_reader: false };

test("the chosen computer owns its session check, including a cached session that cannot renew", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderWithApi(<TeamsSessionPanel sourceType="teams" config={{}} />, {
    ...setupJobRoutes({ teams_auth_check: (reads) => check(reads !== 2) }, created),
    "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([
      makeDevice({ device_id: "blocked", name: "Laptop", browser: blocked }),
      makeDevice({ device_id: "old", name: "Legacy" }),
      makeDevice({ device_id: "working", name: "Desktop", browser: capable }),
      makeDevice({ device_id: "offline", name: "Disconnected", status: "offline" }),
    ]),
  });
  await screen.findByText("Teams session active");
  expect(screen.getByRole("radio", { name: "Desktop" })).toBeChecked();
  expect(screen.queryByRole("radio", { name: "Disconnected" })).toBeNull();
  expect(screen.getByRole("status")).not.toHaveClass("bg-tone-ok-soft");
  await userEvent.click(screen.getByRole("radio", { name: "Legacy" }));
  await screen.findByRole("button", { name: "Connect" });
  await userEvent.click(screen.getByRole("radio", { name: "Laptop" }));
  const warning = await screen.findByText(/apive browser enable/);
  expect(warning).toHaveTextContent(/still sync.*cannot renew/);
  expect(screen.getAllByRole("status")).toHaveLength(1);
  expect(screen.getByRole("button", { name: "Check again" })).toBeEnabled();
  expect(created.map((job) => job.device_id)).toEqual(["working", "old", "blocked"]);
});

test.each([
  [blocked, /apive browser enable/],
  [{ ...capable, chrome: "not_found" as const }, /Install Google Chrome/],
  [{ ...capable, chrome: "invalid_path" as const }, /Correct APIVE_CHROME_PATH/],
] as const)("Check again refreshes the computer and session after fixing %o", async (browser, remedy) => {
  let reports = 0;
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderWithApi(<TeamsSessionPanel sourceType="teams" config={{}} />, {
    ...setupJobRoutes({ teams_auth_check: (reads) => check(reads > 1) }, created),
    "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([makeDevice({ browser: ++reports > 1 ? capable : browser })]),
  });
  await screen.findByText(remedy);
  expect(screen.queryByRole("button", { name: "Connect" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Check again" }));
  await screen.findByText("Teams session active");
  expect(screen.queryByText(remedy)).toBeNull();
  expect(reports).toBe(2);
  expect(created.map((job) => job.device_id)).toEqual(["dev-1", "dev-1"]);
});

test("an unknown device comes before a blocked one and a sign-in failure replaces the warning", async () => {
  const created: Parameters<typeof setupJobRoutes>[1] = [];
  renderWithApi(<TeamsSessionPanel sourceType="teams" config={{}} />, {
    ...setupJobRoutes({
      teams_auth_check: check(false),
      teams_auth: { status: "failed", result: { error: "sensitive provider exception" } },
    }, created),
    "GET /api/cloud/local-agent/status": () => makeLocalSyncStatus([
      makeDevice({ browser: blocked }),
      makeDevice({ device_id: "legacy", name: "Legacy", browser: null }),
    ]),
  });
  await userEvent.click(await screen.findByRole("button", { name: "Connect" }));
  await screen.findByText("Could not sign in to Teams");
  const panel = within(screen.getByRole("region", { name: "Teams session" }));
  expect(panel.getAllByRole("status")).toHaveLength(1);
  expect(panel.queryByText(/sensitive|apive browser enable/)).toBeNull();
  expect(created.map((job) => job.device_id)).toEqual(["legacy", "legacy", "legacy"]);
  await waitFor(() => expect(document.activeElement).toContainElement(panel.getByRole("status")));
});
