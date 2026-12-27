import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { OSS_EDITION_ROUTE } from "@/test/fakeApi";
import type { Source, SourceExecutionDevice } from "../model/types";
import { renderWithApi } from "@/test/renderWithApi";
import { makeSource } from "@/test/sourceFixtures";
import { sourceTypeSchema } from "@/test/sourceTypeForms";
import { LocalSyncSetup } from "./LocalSyncSetup";
import { DeviceSetupStep } from "./WhereItRuns";

const WIKI = "https://wiki.example.com";
const TOKEN_FIELDS = sourceTypeSchema("confluence").fields.filter((field) => field.field_type === "secret");
const REFUSED = { scope: "site" as const, refusal: "401 Unauthorized for token [redacted]" };

/** A Confluence Source on Alex's MacBook, its owner viewing, with `token` and `connection_status` as reported. */
function onComputer(token: SourceExecutionDevice["token"], connection_status: Source["connection_status"]): Source {
  return makeSource({
    config: { base_url: WIKI, sync_mode: "space", spaces: ["PAY"] },
    connection_status,
    ownership: { ...makeSource().ownership, execution_owner_user_id: "local", viewer_is_execution_owner: true },
    execution: {
      kind: "local_agent",
      operation: "document_acquisition",
      credential_site: WIKI,
      device: {
        id: "dev-1",
        name: "Alex's MacBook",
        state: "online",
        not_ready: [],
        installed_version: "0.2.0b7",
        required_version: "0.2.0b7",
        credential: "secret",
        token,
      },
    },
  });
}

function step(source: Source) {
  return <DeviceSetupStep source={source} credential="secret" typeLabel="Confluence" tokenFields={TOKEN_FIELDS} entered={REFUSED} />;
}

test("a refusal handed over by Save changes leaves once the computer reports another token", () => {
  const { rerender } = renderWithApi(step(onComputer(null, { state: "action_required", reason: "authentication" })), {});
  expect(screen.getByRole("alert")).toHaveTextContent("401 Unauthorized for token [redacted]");

  // The site's token, stored from another Source, is accepted, then refused: the fields reopen without the old refusal.
  rerender(step(onComputer({ scope: "site", check: "accepted", shared_with: [], other_sources: 1 }, { state: "ready", reason: null })));
  expect(screen.queryByLabelText("Personal Access Token")).not.toBeInTheDocument();
  rerender(
    step(onComputer({ scope: "site", check: "refused", shared_with: [], other_sources: 1 }, { state: "action_required", reason: "authentication" })),
  );
  expect(screen.getByLabelText("Personal Access Token")).toHaveValue("");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

test("a refusal handed over by Save changes leaves when Enter a token opens the fields anew", async () => {
  renderWithApi(step(onComputer(null, null)), {});
  const card = screen.getByRole("region", { name: "Your computer" });
  expect(within(card).getByRole("alert")).toHaveTextContent("401 Unauthorized for token [redacted]");

  await userEvent.click(within(card).getByRole("button", { name: "Cancel" }));
  await userEvent.click(within(card).getByRole("button", { name: "Enter a token" }));
  expect(within(card).getByLabelText("Personal Access Token")).toBeInTheDocument();
  expect(within(card).queryByRole("alert")).not.toBeInTheDocument();
});

test.each([
  { oss: false, server: "Apive Cloud server", pkg: "apive-collector", instruction: "Run this on the computer with access to the source." },
  { oss: true, server: "Local Apive server", pkg: "apive", instruction: "Run this on this computer." },
])("an additional computer gets one copyable install command for $server", async ({ oss, server, pkg, instruction }) => {
  renderWithApi(<LocalSyncSetup additional />, oss ? OSS_EDITION_ROUTE : {});
  if (!oss) {
    await userEvent.type(screen.getByLabelText("Apive API address"), "https://apive.example.com");
    await userEvent.click(screen.getByRole("button", { name: "Review address" }));
  }
  expect(await screen.findByText(server)).toBeVisible();
  expect(screen.queryByText(/uv tool install|pipx install/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Use this server" }));
  expect(screen.getByText(`${instruction} Requires uv.`)).toBeVisible();
  expect(screen.getByRole("button", { name: `Copy uv tool install --python 3.12 ${pkg}` })).toBeVisible();
  expect(screen.queryByText(/Google Chrome|\[browser\]/)).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Copy pipx/ })).not.toBeInTheDocument();
  await userEvent.click(screen.getByText("Which computers are supported?"));
  expect(screen.getByText(`pipx install --python python3.12 ${pkg}`)).toBeVisible();
});
