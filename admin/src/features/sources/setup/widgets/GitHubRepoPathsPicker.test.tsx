import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { renderWithApi } from "@/test/renderWithApi";
import { sourceTypeSchema } from "@/test/sourceTypeForms";
import type { FieldValue } from "../model/configForm";
import { SetupSitePageContext } from "../setupSitePage";
import GitHubRepoPathsPicker from "./GitHubRepoPathsPicker";

afterEach(() => {
  vi.unstubAllGlobals();
});

const SCHEMA = sourceTypeSchema("github_repo");
const TREE = {
  source_type: "github_repo",
  ref: "main",
  count: 4,
  truncated: false,
  items: [
    { path: "docs", type: "tree" },
    { path: "docs/archive", type: "tree" },
    { path: "docs/archive/old.md", type: "blob", size: 10 },
    { path: "docs/guide.md", type: "blob", size: 10 },
    { path: "README.md", type: "blob", size: 10 },
  ],
};

function Picker({
  fieldKey,
  config,
  onChange,
  sourceId,
}: {
  fieldKey: "include_paths" | "exclude_paths";
  config: Record<string, unknown>;
  onChange: (value: FieldValue) => void;
  sourceId?: string;
}) {
  const field = SCHEMA.fields.find((candidate) => candidate.key === fieldKey)!;
  const [value, setValue] = useState<FieldValue>([]);
  return (
    <GitHubRepoPathsPicker
      field={field}
      id={`config-${fieldKey}`}
      labelId={`config-${fieldKey}-label`}
      choices={[]}
      value={value}
      onChange={(next) => {
        setValue(next);
        onChange(next);
      }}
      sourceType="github_repo"
      sourceId={sourceId}
      config={{ ...config, [fieldKey]: value }}
    />
  );
}

test("browsing lists the repository through the server and ticking a folder includes it", async () => {
  const onChange = vi.fn();
  const { calls } = renderWithApi(
    <Picker fieldKey="include_paths" sourceId="src-repo" config={{ repo_url: "https://github.com/acme/docs" }} onChange={onChange} />,
    { "POST /api/v1/genes/github_repo/browse-tree": () => TREE },
  );

  await userEvent.click(screen.getByRole("button", { name: "Browse repository" }));
  const tree = await screen.findByRole("tree", { name: "Repository paths" });
  await userEvent.click(within(tree).getByRole("checkbox", { name: "docs" }));

  expect(onChange).toHaveBeenLastCalledWith(["docs"]);
  expect(within(tree).getByRole("checkbox", { name: "docs/guide.md" })).toHaveAttribute("aria-disabled", "true");
  const browse = calls.find((request) => request.method === "POST")!;
  expect(await browse.clone().json()).toEqual({ config: { repo_url: "https://github.com/acme/docs", include_paths: [] }, limit: 2000, source_id: "src-repo" });
});

test("the exclude picker suggests outdated folders and counts the files left to sync", async () => {
  const onChange = vi.fn();
  renderWithApi(
    <Picker fieldKey="exclude_paths" config={{ repo_url: "https://github.com/acme/docs" }} onChange={onChange} />,
    { "POST /api/v1/genes/github_repo/browse-tree": () => TREE },
  );

  await userEvent.click(screen.getByRole("button", { name: "Browse repository" }));
  expect(await screen.findByText("3 files ready to sync")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "+ docs/archive" }));

  expect(onChange).toHaveBeenLastCalledWith(["docs/archive"]);
  expect(screen.getByText("2 files ready to sync")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "+ docs/archive" })).not.toBeInTheDocument();
});


const PAGE = "https://pages.github.example.com/acme/docs/latest/guide/";

test("opened for a Pages site's page, the include picker suggests the site's folder and names the page's file", async () => {
  const onChange = vi.fn();
  const { calls } = renderWithApi(
    <SetupSitePageContext.Provider value={PAGE}>
      <Picker fieldKey="include_paths" config={{ repo_url: "https://github.example.com/acme/docs", pat: "token-1" }} onChange={onChange} />
    </SetupSitePageContext.Provider>,
    { "POST /api/v1/genes/github_repo/browse-tree": () => ({ ...TREE, pages_source: { folder: "docs", page_file: "docs/guide.md" } }) },
  );

  expect(await screen.findByText("Suggested from the site")).toBeInTheDocument();
  expect(screen.getByText("docs/guide.md")).toBeInTheDocument();
  expect(onChange).not.toHaveBeenCalled();
  const browse = calls.find((request) => request.method === "POST")!;
  expect(await browse.clone().json()).toMatchObject({ page_url: PAGE, config: { pat: "token-1" } });

  await userEvent.click(screen.getByRole("button", { name: "+ docs" }));

  expect(onChange).toHaveBeenLastCalledWith(["docs"]);
  expect(screen.queryByRole("button", { name: "+ docs" })).not.toBeInTheDocument();
  expect(screen.getByText("docs/guide.md")).toBeInTheDocument();
});

test("both pickers share the tree read for the site's page, and a site without a folder suggests nothing", async () => {
  const { calls } = renderWithApi(
    <SetupSitePageContext.Provider value={PAGE}>
      <Picker fieldKey="exclude_paths" config={{ repo_url: "https://github.example.com/acme/docs" }} onChange={vi.fn()} />
      <Picker fieldKey="include_paths" config={{ repo_url: "https://github.example.com/acme/docs" }} onChange={vi.fn()} />
    </SetupSitePageContext.Provider>,
    { "POST /api/v1/genes/github_repo/browse-tree": () => ({ ...TREE, pages_source: { folder: null, page_file: null } }) },
  );

  // The include picker reads the tree for the site's page at once; the exclude picker counts from that same tree.
  expect(await screen.findByText("3 files ready to sync")).toBeInTheDocument();
  expect(await calls.find((request) => request.method === "POST")!.clone().json()).toMatchObject({ page_url: PAGE });
  expect(screen.queryByText("Suggested from the site")).not.toBeInTheDocument();
  expect(screen.queryByText(/The page you pasted/)).not.toBeInTheDocument();

  await userEvent.click(screen.getAllByRole("button", { name: "Browse repository" })[0]!);

  expect(await screen.findByRole("tree", { name: "Repository paths" })).toBeInTheDocument();
  expect(calls.filter((request) => request.method === "POST")).toHaveLength(1);
});
