# Quickstart

This guide starts Apive on your machine, connects Claude Code, Cursor or
Codex, adds a first source, and shows how agents search it and open the sources behind
the results.

## 1. Start Apive

Requirements:

- [uv](https://docs.astral.sh/uv/getting-started/installation/) (manages Python 3.12 automatically)
- For the Codex or Claude Code plugin, `python3` on the host `PATH`
- Optionally, an embedding endpoint for semantic search and a key if the
  provider requires one. Keyword search works without a model.

If downloads are slow or blocked, [configure a PyPI mirror or proxy](#pypi-mirrors-and-proxies-slow-or-restricted-networks)
before installing.

Install Apive in an isolated tool environment and start the local server:

```bash
uv tool install --python 3.12 apive
apive web
```

Open `http://127.0.0.1:8765` for both the admin UI and the API. Use `--port`
to choose another loopback port and `--open` to launch your browser.

To run Apive automatically at login on macOS or Linux (systemd user services),
stop the foreground server and install the user service:

```bash
apive web install
apive web status
```

Use `apive web start`, `stop`, `restart`, `logs`, and `uninstall` to manage
it. Windows supports foreground `apive web` only. Installing or stopping the
web service leaves the separate Local Sync daemon unchanged.

For a quick trial without installing a durable tool, run
`uvx --python 3.12 --from 'apive==0.8.0' apive web`. Prefer containers or
already running a Compose stack? See
[Docker Compose (alternative)](#docker-compose-alternative).

### Network scope, data, keys and capacity

- **Loopback only.** This OSS profile is single-user and authentication-free.
  `apive web` binds strictly to `127.0.0.1` so the browser, CLI, local
  collection daemon, and host-side Codex, Cursor or Claude Code plugins can
  connect while other LAN devices cannot. Do not expose this profile on a
  network.
- **Data.** Run `apive paths --json` to see every resolved path. Per-file
  overrides win, followed by `APIVE_HOME`, `APIVE_BASE_DIR`, an existing
  `~/.apive` directory, then macOS Application Support, Linux XDG directories,
  or Windows LocalAppData. Set `APIVE_HOME` before first launch for a portable
  installation. A Docker Compose volume remains separate.
- **Keys.** New `apive web` installs store the local Fernet encryption key in
  the operating-system keyring. To keep that key in a private,
  permissions-restricted (`0600`) unencrypted key file instead, start with
  `apive web --key-storage file`. Protect and back up that key file (or keyring
  entry) separately from your data.
- **Capacity.** Health reports local disk, RAM, and vector usage. Ingestion
  pauses below 512 MiB free disk or 256 MiB available RAM, or at 250,000
  vectors; reads stay available. Override thresholds with
  `APIVE_MIN_FREE_DISK_MB`, `APIVE_MIN_AVAILABLE_RAM_MB`, `APIVE_MAX_VECTORS`,
  or `APIVE_RESOURCE_GUARDS_ENABLED`.
- **Browser sign-in (optional).** If you choose Jira or Teams browser
  sign-in, [enable it on the computer where you sign in](#enable-browser-sign-in).

## 2. Optional Embedding Model

For keyword search, [install the agent plugin](#3-install-agent-plugins)
and [try the public uv docs](../README.md#2-sync-a-sample-source).

An embedding model adds semantic search by turning passages and queries into
vectors. Open `http://127.0.0.1:8765/settings` (or `http://localhost:5174/settings`
when using Docker Compose), choose a provider and fill in what it asks for:

| Provider | Use it for | You enter |
| --- | --- | --- |
| OpenAI | OpenAI models | API key, model |
| OpenRouter | Any model OpenRouter offers | API key, model |
| Ollama | Models running on your machine | Model; the address if it is not `http://localhost:11434` |
| OpenAI-compatible endpoint | A proxy or local server that speaks the OpenAI API, such as LM Studio, vLLM or a LiteLLM Proxy | Base URL, model, and an API key if the server wants one |
| Other provider (LiteLLM route) | Another provider LiteLLM reaches with an API key, such as Voyage AI for embeddings | The model as a LiteLLM route such as `voyage/voyage-3`, and an API key or the provider's own environment variables |

Providers that need extra Python packages, for example AWS Bedrock or Google
Vertex AI, are not included: Apive does not ship those packages, so their
LiteLLM routes do not work.

Fields you can leave blank are marked *(optional)*; the others are required,
except that an API key already saved can be left blank to keep it. A provider
with an address of its own uses it when the base URL is left as it is.

Where the provider can list its models, **Load models** offers its embedding
models: OpenRouter's embedding list, OpenAI's embedding models, and Ollama's
models that can embed.
An OpenAI-compatible endpoint does not say which of its models embed, so all of
them are offered. When the endpoint lists no embedding model, Settings says
so and you type the model id. Load models fills the model field only when the
endpoint lists exactly one embedding model; otherwise pick one, or type in
the field to narrow the list.

### Save and validate

**Save and validate** stores your edit without changing the model Apive is
using, then sends one small real request to the model: it must return two
vectors of the same size, twice.

When the request succeeds, your edit becomes the model in use, and the next
sync and search use it. An embedding model that changes what the vectors mean
is the one exception: it is validated and then waits for a reindex (see
[Changing the embedding model](#changing-the-embedding-model)). When the
request fails, Apive keeps using the previous model and shows why (for
example a rejected API key or an unknown model), so a typing mistake cannot
break a working setup. The failed edit stays in the form until you correct it
or choose **Discard changes**.

Each card shows the model in use above the form. **Validate again** repeats
the request for that model at any time; the model stays in use whatever the
result.

Each model shows one of three states:

| State | Meaning |
| --- | --- |
| Ready | The model passed its latest check. |
| Not validated | The model has not passed a check yet. Settings that came from `.env` or from an earlier Apive version start here and are checked in the background when the server starts. |
| Needs revalidation | The model passed a check before, but something changed since (its settings, its API key or the installed LiteLLM version), or its latest check failed. It stays in use; open Settings and choose **Validate again**. |

### Changing the embedding model

Vectors from two embedding models cannot be compared. Neither can vectors of
one model at two output sizes. So the vectors of all source passages form one index
that belongs to one embedding model, and changing that model means building
the index again.

Editing only the API key of the embedding model changes nothing about the
vectors: the edit is validated and put to use at once. An edit that changes
the provider, the base URL, the model or its dimensions is different:

1. **Save and validate** checks the new model. When it passes, Settings shows
   it as validated and waiting for a reindex. The previous model stays in use
   and search keeps working as before.
2. **Rebuild search index** runs the reindex: it embeds every source passage
   again with the new model into a new index, verifies that the new
   index holds one valid vector for each of them, and then switches: the new
   model and the new index come into use together, and the previous index is
   deleted. Settings shows the progress.

While a reindex runs, search keeps answering from the previous index, and
Sources do not sync until it ends. A reindex does not start while a source is
syncing. A reindex that fails, or is interrupted by a restart, changes
nothing: the previous model and index stay in use, Settings shows the reason,
and you can run it again. A reindex whose process was killed is ended when
the server next starts on the same machine, and otherwise within a minute;
until then it still counts as running.

The same rebuild runs from the command line:

```bash
apive maintenance reindex --check   # shows the index and what a rebuild would do
apive maintenance reindex --apply   # rebuilds the index and switches to it
```

**When a reindex is required.** If the embedding model in use is not the one
the index was built with, Apive does not mix the two: search answers
without its semantic channel until the index is rebuilt, vector updates that
were already queued wait, and the health endpoint and Settings say that a
reindex is required.
Every other page of the admin UI shows a notice that vector search is off,
with a link to Settings, also while the reindex that ends this state runs.
This happens when you change `APIVE_EMBEDDING_MODEL` or
`APIVE_EMBEDDING_BASE_URL` in `.env` for an installation that already has
vectors. Run the reindex with **Rebuild search index** on the card of the
embedding model, or put the previous values back.

**Upgrading.** An installation that already has vectors keeps them. The first
time its embedding model answers, Apive checks that the stored vectors have
the length the model returns and adopts them as the index in use, marked as
adopted because the model they came from is assumed rather than known. If the
lengths differ, a reindex is required.

### API keys

A key you enter in Settings is stored encrypted in the local database and is
never shown again; Settings displays only its last four characters. A saved
key belongs to the address it was saved for. If you point a model at a
different host, port or scheme, enter the key again: Apive does not send a
saved key to a new address.

Choose **No authentication** for a local server that needs no key.

A model that takes its credentials from the provider's own environment
variables is reached at the provider's own address. To send its requests to
another base URL, enter an API key for that address. A model from `.env` can
name a `provider/model` route with a base URL and no key; Settings shows such
a model and, before it saves a change to it, asks you to either remove the
base URL or choose **API key** (or, for a server that needs no key, the Ollama
or OpenAI-compatible provider). A base URL is stored as the address the API's
paths start from: a request path pasted at its end, such as
`/chat/completions`, `/embeddings` or `/models`, is left out. It must not
contain a user name or a password.

### Models on your own machine

With the native `uv` install, local model servers such as Ollama or LM Studio
are reached directly at `http://localhost:<port>` (for example
`http://localhost:11434`). If you run Apive in Docker Compose on macOS or
Windows, use `http://host.docker.internal:<port>` instead, because inside a
container `localhost` points back to the container itself.

### Configuring models in environment variables or `.env`

For a managed user service (`apive web install`), configure the embedding model
in **Settings** (`http://127.0.0.1:8765/settings`): the service unit does not
carry model API keys or `APIVE_EMBEDDING_*` variables.

When running `apive web` in the foreground, you can export the embedding model
in the same shell before starting it:

```bash
export APIVE_EMBEDDING_MODEL=...
export APIVE_EMBEDDING_BASE_URL=...
export APIVE_EMBEDDING_API_KEY=...
apive web
```

When using the Docker Compose alternative, put those variables in `.env` and
restart with `docker compose up -d`.

Environment values apply until you save and validate a model in Settings; from
then on the saved model is used. A plain model name is sent to the
OpenAI-compatible endpoint at the base URL, and a name that starts with a
provider LiteLLM knows (`ollama/nomic-embed-text`) is a LiteLLM route. A base
URL left unset is `https://api.openai.com/v1`.

`apive config show` prints the embedding model, its configuration source
and its state. It never prints a key.

## 3. Install Agent Plugins

Add this repository as a plugin marketplace and install the plugin. No checkout
is required; the marketplace is fetched from GitHub.

```bash
# Codex
codex plugin marketplace add dodo-labs-ai/apive
codex plugin add memory@apive
```

```text
# Claude Code (run inside an active Claude Code session)
/plugin marketplace add dodo-labs-ai/apive
/plugin install memory@apive
```

Start a new Codex or Claude Code session after installing the plugin, and keep
Apive running (`apive web` / `apive web install`, or Docker Compose) while the
agent client is open.

Optional Codex check:

```bash
codex mcp get apive --json
```

The MCP server should be named `apive`.

Each plugin does two things:

- **Usage guidance.** A `SessionStart` hook adds short Apive usage guidance
  to each new, resumed or compacted session. It makes no network call and
  stores nothing.
- **Search tools.** A plugin-local MCP proxy speaks stdio to the agent and
  calls the Apive API over HTTP(S). Search and provenance logic stay in the
  service, while `get_attachment` hands the agent an image as itself and writes any
  other file on the agent machine under `~/.apive-agent/artifacts`. The proxy does not need the
  `apive` CLI.

The plugins capture nothing on their own. Against an open-source server they
offer `search`, `read_document`, `get_attachment`, `list_sources` and `list_workspaces`; against
Apive Cloud they also offer the Memory tools. The plugin reads which one it
talks to from the server.

### Plugin routing

By default the plugins use `http://127.0.0.1:8765`. Set `APIVE_API_URL` and
optional `APIVE_API_TOKEN` only when pointing the plugin at another Apive
service:

```bash
export APIVE_API_URL=https://api.example.apive
export APIVE_API_TOKEN=...
```

For Claude Code, put these values in the top-level `env` object in
`~/.claude/settings.json`. The plugins take the URL and its token from one
place: the environment when it sets `APIVE_API_URL`, otherwise the `[apive]`
table of Codex's `config.toml`. A token set in one place never goes to the
other place's URL.

### Cursor, and Claude Code without the plugin

Cursor, and any other MCP client that starts a stdio server, uses the same
tools through [`apive-mcp`](https://pypi.org/project/apive-mcp/), the plugins'
MCP server packaged alone with no dependencies beyond Python. It runs with
[uv](https://docs.astral.sh/uv/getting-started/installation/).

In Claude Code, add it for every project from a terminal:

```bash
claude mcp add apive --scope user -- uvx apive-mcp
```

Give the server's name before any `-e NAME=value` option, which takes every
value up to `--`.

In Cursor, use the **Add to Cursor** button in the
[README](https://github.com/dodo-labs-ai/apive#3-connect-your-agent), or add
the server to `~/.cursor/mcp.json`, or to `.cursor/mcp.json` in one project.
Other clients take the same entry in their own configuration file:

```json
{
  "mcpServers": {
    "apive": {
      "command": "uvx",
      "args": ["apive-mcp"],
      "env": { "APIVE_API_URL": "http://127.0.0.1:8765" }
    }
  }
}
```

It reads `APIVE_API_URL`, `APIVE_API_TOKEN` and `APIVE_EDITION` as the plugins
do; `APIVE_API_URL` defaults to `http://127.0.0.1:8765`. It adds no usage
guidance at session start; that comes with the Codex and Claude Code plugins
only, so ask the agent to search Apive by name. Workspace
selection works as below when the client offers MCP roots.

MCP offers `list_workspaces`; every other tool accepts an optional
`workspace_id`. Installed clients resolve a user-confirmed local project
binding and send it as an explicit selector. Omission is safe only when exactly
one accessible workspace remains. Self-hosted Apive exposes the single
workspace id `local`.

## 4. Add A Source

Use the **Sources** screen in the admin UI to add a source and run a sync.

Each source can also run on its own server-side schedule. In the source's
**Schedule** step (**Configure** in its actions menu), turn on **Sync
automatically** and choose a frequency. Scheduled runs use the same backend
queue and source permissions as a manual sync; an already-running source is
skipped until the next interval.

**Apive server** uses your running Apive server. For a local
folder, choose **Add source → Local Repository**. For a site that only your
computer can reach, choose **Local sync** where the source offers a choice.
Follow the [computer setup steps](local-repo-sync.md#setup) in the form.
The computer reads the selected content and sends it to your Apive server.

**Projects are optional.** Open **Sources → Manage projects** to create
one. Choose it under **Configure → Details** for related sources. Search
the source list by project name to see, for example, the wiki, tickets and
repository for one product together. Grouping does not grant access or
automatically boost results when an agent works in a matching repository.

| Source | What is synced |
| --- | --- |
| Confluence | Pages, with their attached images and files; accepts a root, space or page URL |
| Jira | Tickets, decisions and work items |
| GitHub Repository | Repository files from GitHub or GitHub Enterprise, scoped by folders and file types |
| Documentation website | The pages of a documentation site that opens without a sign-in, GitHub Pages included, as its readers see them |
| Notion | Every page under the root pages and databases you share, database rows included, with their images and PDFs |
| Microsoft Teams | Channel messages, group chats and direct messages |
| Local Repository | Markdown, text, JSON and HTML files from a folder on one of your computers, read by its local daemon |

### Confluence

The Confluence source accepts a root, space, or page URL in the **Wiki URL**
field. This keeps standard and corporate Confluence deployments on the same
source type.

Examples:

```text
https://team.atlassian.net/wiki
https://team.atlassian.net/wiki/spaces/ENG
https://wiki.example.com/wiki/spaces/ENG/pages/123456/Release+Process
https://confluence.example.com
```

When a page URL is pasted, Apive infers the space key, page ID, REST API
path, and page-tree sync scope. `spaces` is required only for whole-space sync.
Plain Confluence roots first try `/wiki/rest/api` and then `/rest/api`; use the
advanced REST API path field only for deployments that serve Confluence below a
custom path.

### Jira

A Jira source authenticates with a personal access token by default. In Jira
Data Center or Server, create one under your profile's **Personal Access
Tokens**, and paste it into **Personal Access Token**; Apive sends it as a
bearer token, so the source works from the Docker quickstart with no local
daemon.

Choose **Browser session** instead for deployments where a personal access
token is not available. Apive then reads Jira with your signed-in browser's
session. For **Apive server**, the sign-in instructions in Configure let
you share that session once from the CLI without installing a login service.
Check the destination first. The server stores the session for Jira sources
on that site in the workspace. Repeat when the session expires.
For **Local sync**, the chosen computer holds the credential and must be
available for each sync. Enter a token in Configure or sign in there.

### Notion

The service reads Notion with an internal connection token, so a Notion source
works the same self-hosted and hosted.

1. Open [notion.so/profile/integrations](https://www.notion.so/profile/integrations),
   create an internal connection for your workspace, and give it **Read
   content**. Also give it **Read user information without email addresses**
   if you want people properties to show names instead of IDs.
2. Copy the connection's token into **Internal connection token**.
3. In Notion, share each root page or database with the connection: open it,
   choose **•••** → **Connections**, and add the connection.
4. Paste each root's URL, or its ID, into **Root pages** or **Databases**.

Add the source in the admin UI's **Add source**, or create it through the API
with `POST /api/v1/sources` and this body (`access_policy` is `"private"` or
`"workspace"`):

```json
{"type": "notion", "name": "Team wiki", "access_policy": "private",
 "config": {"token": "<token>", "root_pages": ["<page URL or ID>"], "databases": []}}
```

Apive collects every page under those roots: child pages, pages inside
toggles and columns, and the rows of each database, with a row's properties
kept apart from its body. It never uses Notion's search. A full sync reads
every page, so a Notion source syncs once a day unless you choose another
interval. A page moved to the trash is removed at the next sync; an archived
page, or one moved out of the roots, is kept as it was.

### Documentation website

A documentation website source reads the pages of a site that opens without a
sign-in, GitHub Pages included. Paste any page's address into **Site URL**:
Apive requests it without a credential, the way a reader's browser does,
and finds the site's root and sitemap. Then choose **Whole site**, **One
section** or **Selected pages** under **Pages to sync**.

Each page is read as its readers see it, or from the Markdown the site
publishes for it, and its own images become part of its evidence. A site that
sends its readers to a sign-in cannot be read this way: setup then offers
**Use the repository**, which adds the site as a **GitHub Repository** source
for the repository it is published from, with the repository filled in and, on
the server, the folder the site is built from suggested. A Markdown file's
images that the repository holds become part of that file's evidence.

```json
{"type": "documentation_website", "name": "Handbook", "access_policy": "workspace",
 "config": {"base_url": "https://docs.example.com/handbook/", "page_scope": "section",
            "section_url": "https://docs.example.com/handbook/guides/"}}
```

## 5. Search From An Agent

After a source has synced, ask:

```text
I'm about to change how Jira sources sync.
Search Apive for the decisions, conventions and documents that matter, and
open the source of any passage that could change your recommendation.
```

Search returns source passages, best first. Each has its text, the title and
`url` of its document, and an `id`. Agents call `read_document` with the `id`
to read the document around the passage. They can also pass the address of a
page as `url`, for example when you paste a link:

```text
Read https://github.example.com/acme/handbook/blob/main/docs/release.md
with Apive and summarise the release steps.
```

`read_document` reads what Apive stored and never fetches the web, so a link
answers only when one of your Sources holds that page. A result lists the
images and files its text names under `attachments`, and `get_attachment`
loads one: an image reaches the agent as an image, and any other file is saved
under `~/.apive-agent/artifacts` on the agent's machine, not in the Docker
container, with its `local_path` returned.

If you allow Apive's tools by name in your agent's permission settings, list
`read_document` and `get_attachment`, and on Apive Cloud `list_memories` and `search_memories`.
`read_document` and `list_memories` replace `get_resource` and
`list_recent_memories`.

## 6. Local Sync & Slim Collector

`uv tool install --python 3.12 apive` in [Section 1](#1-start-apive) already
installs the `apive` CLI. For a computer that **only** collects sources for
another server (such as Apive Cloud) and does not run a local server, install
the lightweight `apive-collector` distribution in its own environment instead:

```bash
uv tool install --python 3.12 apive-collector
```

Both packages provide the `apive` command (keep the full `apive` package if
you run `apive web` on the same machine). For pipx with Python 3.12, use
`pipx install --python python3.12 apive` or
`pipx install --python python3.12 apive-collector`. The base install is
the same on macOS, Windows and Linux.

### Enable browser sign-in

For Teams or Jira browser sign-in, use a native uv tool or pipx installation
of Apive 0.8.0 or later. On 0.7.0, run `apive update` first. On 0.6.0,
[upgrade manually](#upgrading-from-060-manually). Stop foreground Apive
processes before changing the installation.

Install Google Chrome on the computer where you sign in, then run:

```bash
apive browser enable
apive browser status
```

The first command adds browser support to the installed package at its
current version. The second checks the local installation. To use a
specific Chrome executable, set `APIVE_CHROME_PATH` to its full path.
After changing it, re-register any installed local sync service with
`apive daemon install` or `apive setup`. Restarting alone keeps the old
environment.

In the Teams session step, choose an online computer and select **Check
again** after fixing browser support. A working session can still sync
until it needs renewal. For Jira, you can also share a session with the
server once using the instructions in Configure.

### Connect this computer for local sync

Skip this step for CLI searches and sources that run directly on the server.
When a source needs a computer (local folders, Teams, or private-network
sources), select **Start setup** in the source form and confirm the server
address. Run the command shown in the form to set up one login service on
that host, then reuse it for additional sources. For the default self-hosted
address, run:

```bash
apive setup --api-url http://127.0.0.1:8765
```

Use the API address confirmed in the form if it differs. The default
self-hosted server needs no Apive API token. For a hosted server,
setup asks for the token and stores it in the OS keyring. Apive discovers
the server's edition and authentication requirements from
`/.well-known/apive`. See [Local repository sync](local-repo-sync.md).

Check the server address before running setup. It changes the active CLI
target and replaces the existing Apive user service. Starting with 0.4.2, the CLI
asks before changing servers. Run `apive destinations` and `apive mcp status`
at any time to inspect the local server, daemon upload target, and coding-agent
MCP targets side by side. An exported `APIVE_API_URL` still overrides the saved
target for commands in that shell.

The setup command manages launchd on macOS and the systemd user manager on
Linux. Use `apive daemon status`, `check`, `restart`, `logs`, `stop`,
`start`, and `uninstall` for subsequent operations; you do not need to write
native service files or keep a terminal open. Status and check include the
server-observed heartbeat, so you can prove connectivity before scheduling or
triggering a source sync.

## 7. Search From The CLI

The CLI mirrors the MCP read flow for local debugging and scripted checks. It
calls the Apive API instead of reading SQLite directly.

```bash
apive
apive search "docker artifact provenance"
apive read-document https://github.example.com/acme/handbook/blob/main/docs/release.md
```

Running `apive` with no subcommand opens the interactive Clack menu. Keep
Node.js available on `PATH`; Apive installs the packaged menu dependencies
into `~/.cache/apive/interactive-cli` on first use, so no manual
`npm install` step is required.

`read-document` takes a page's address or an `id`. `get-attachment` takes an
`id` from a result's `attachments` and saves the file to the same client-local
cache as the MCP proxy: `~/.apive-agent/artifacts`.

The CLI uses `APIVE_API_URL` and optional `APIVE_API_TOKEN` when set;
otherwise it targets the local Admin API port from config.

You can configure the same per-source automatic sync from the CLI:

```bash
apive sources schedule src-123 --every-minutes 60
apive sources schedule-show src-123
apive sources schedule src-123 --disable
```

To run a one-off sync of every configured source, or of one source by name:

```bash
apive sync
apive sync --source "Source name"
```

## Upgrading

Apive 0.7.0 introduces `apive update` for native `uv tool` and `pipx`
installations. It updates the installed package (`apive` or `apive-collector`)
to the latest stable PyPI release. To match a collector to its remote
server instead, use `apive upgrade`.

- Preview the release with `apive update --check`. Add `--json` for scripts.
- Use `apive update --pre` to include pre-releases, or
  `apive update --version X.Y.Z` to choose a specific published release.
  The updater refuses downgrades. Use `--yes` for unattended confirmation.
- Stop foreground processes with Ctrl-C first. After confirmation the updater
  stops managed services, creates and verifies a `pre-update` recovery point
  (`format: 2`) if a local database exists, and checks the new executable.
  It restarts the services it stopped, verifies the web server's release and
  database health, and checks the daemon's report. The three newest
  `pre-update` points survive startup migration cleanup.
- If verification fails, follow the recovery commands printed by the updater.
  Stop both services before rolling back a shared installation and
  [restore the matching recovery point](#restoring-a-recovery-point) before
  restarting the server. Restore always requires an explicit action.

The terminal and local admin UI use a cached daily release check.
Set `APIVE_NO_UPDATE_CHECK=1` in the process environment to disable these
notices. For a managed web service, set it when running `apive web install`
so the service keeps the setting across restarts. Explicit checks still work.
The web server never installs updates.

### PyPI mirrors and proxies (slow or restricted networks)

Use a trusted mirror that serves the Simple Repository API (PEP 503 HTML
or PEP 691 JSON). Replace the example URL with your mirror’s Simple endpoint.

- For `uv tool install`, set `UV_DEFAULT_INDEX=https://packages.example.com/simple/`
  in your environment. To save it in `~/.config/uv/uv.toml`, use the following table.

  ```toml
  [[index]]
  url = "https://packages.example.com/simple/"
  default = true
  ```

- For `pipx` with pip, set `PIP_INDEX_URL` or set `index-url` under `[global]` in `pip.conf`.
  For `pipx` with the uv backend, use `UV_DEFAULT_INDEX` or `uv.toml`.
- For a corporate proxy, set `HTTPS_PROXY`. The proxy handles upstream DNS
  resolution and destination filtering. For HTTPS mirrors accessed through an HTTP
  or HTTPS proxy, use a hostname instead of an IPv6 literal. Apive rejects literal
  IPv6 tunnel destinations on affected HTTP Core versions.
  Release checks keep cookies on the issuing origin, even for domain cookies.
  On slow links, try
  `UV_HTTP_TIMEOUT=120` for uv downloads.

From 0.8.1, `apive update`, `apive browser enable` and `apive upgrade`
use your installer’s settings. To share one mirror with Docker Compose
builds, set `APIVE_PYPI_INDEX_URL`. It takes priority for release checks.
Native installs keep any existing uv or pip index environment variable,
so unset conflicting values to use the same mirror for both steps.

Browser support uses your existing Google Chrome installation. Apive
doesn’t download Playwright’s Chromium binary.

### Upgrading from 0.6.0 manually

Version `0.6.0` predates `apive update`. Follow the steps for your installed
package and replace `X.Y.Z` with the published release you want.

**Full `apive` installation**

1. Stop every running Apive process on this machine:
   - Managed user services: `apive web stop` (and `apive daemon stop` if the
     local sync daemon shares this installation).
   - Foreground runs: stop `apive web` (and any foreground daemon) with Ctrl-C.
2. If you have a local database, create a manual recovery point.

   ```bash
   apive backup create
   ```

3. Keep services stopped while you install the target release, apply database
   migrations and run offline diagnostics.

   ```bash
   uv tool install --force --python 3.12 'apive==X.Y.Z'
   apive init
   apive doctor
   ```

   For an existing `pipx` installation use
   `pipx install --force 'apive==X.Y.Z'` in place of the `uv` command.
   A running server holds the exclusive data-root lock.
   `apive doctor --strict` also fails on optional warnings such
   as missing browser support for an active Teams source.
4. Start the services you stopped (`apive web start` or foreground `apive web`,
   plus `apive daemon start` if you stopped the daemon) and confirm live health:

   ```bash
   curl -fsS http://127.0.0.1:8765/api/v1/health
   ```

**Standalone `apive-collector` installation**

On the collector computer, wait for any active sync to finish. Stop the
managed daemon, reinstall the collector, then restart it and check its status.

```bash
apive daemon stop
uv tool install --force --python 3.12 'apive-collector==X.Y.Z'
apive daemon start
apive daemon status
```

For an existing `pipx` installation, replace the `uv` command with
`pipx install --force --python python3.12 'apive-collector==X.Y.Z'`.
For either package, [enable browser sign-in](#enable-browser-sign-in) if
needed after upgrading to 0.8.0 or later.

**Advanced manual package management.** To specify browser dependencies
directly in a pinned package requirement, use `'apive[browser]==X.Y.Z'` or
`'apive-collector[browser]==X.Y.Z'` in the corresponding install command.
Keep the distribution and Python interpreter you already use.

### Older releases and agent integrations

**Upgrading from `0.5.1` (CLI/daemon or Docker):** Published `0.5.1` does not
include `apive web` or `apive backup create`. Stop the `0.5.1` daemon with
`apive daemon stop`, reinstall with
`uv tool install --force --python 3.12 'apive==X.Y.Z'` (or
`pipx install --force --python python3.12 'apive==X.Y.Z'` for an existing
`pipx` install), then run `apive daemon start` (and `apive web` /
`apive web install` if moving to the native server). Existing Docker Compose
users can stay on Docker using
[Upgrading and restoring in Docker Compose](#upgrading-and-restoring-in-docker-compose).

**Agent integrations.** Refresh the standalone MCP server with
`uvx --refresh apive-mcp`. In Claude Code run `/plugin marketplace update apive`
followed by `/plugin update memory@apive`. For Codex run
`codex plugin marketplace update apive`. Restart the agent session to pick
up the update.

Moving from 0.3 to 0.4, read [Upgrading to 0.4](upgrading-to-0.4.md) first:
Memory moved to Apive Cloud. For a remote collector, `apive upgrade` matches
the daemon to its server with `uv` or `pipx` (and refuses to downgrade a shared
`apive` install that owns a newer local database unless `--allow-local-downgrade`
is passed).

When the new release has schema migrations that the data has not applied yet,
it upgrades the data before it serves anything:

1. It takes a **recovery point**: a complete snapshot of the SQLite database
   (via the Online Backup API), vector index, and documents with per-file
   checksums under `<data_dir>/backups` (or `/data/backups` in Docker). The
   copy runs only under the exclusive data-root lock. The newest recovery point
   of each of the three most recent schema versions is kept, plus the newest
   three taken before a restore; manual backups are never automatically pruned.
2. It applies the database migrations of the new release, recording a durable
   receipt in `receipts/` and updating `manifest.json`. A migration that fails
   or is interrupted rolls back cleanly and keeps the pre-upgrade recovery
   point intact.

A release refuses to start on data that a newer release has upgraded, and names
the recovery point to restore.

### Restoring a recovery point

List and verify recovery points before restoring (the restore needs free space
for both the live data and the recovery point plus 15 percent):

```bash
apive backup list
apive web stop
apive restore --check <ID>
apive restore <ID>
```

The restore asks for confirmation (`--yes` skips it) and keeps the data it
replaces as a new recovery point so it can be undone the same way. If a restore
is interrupted, repeat the same restore. To inspect damaged data without
running migrations or workers, start `apive web --safe-mode` (diagnostics,
export, and keyword search on a current schema) or run
`apive backup export --output PATH` while stopped.

Keep a separate backup outside your data directory and preserve your
encryption key separately. Version 0.5.1 wrote format 1 points that leave
documents unchanged on restore. Version 0.6.0 reads those points and writes format 2
complete backups (documents, database, vector index, and checksums) which
require 0.6.0 or a compatible newer release to restore.

- **Vectors:** Run `apive reindex --check` offline. `apive reindex --apply`
  rebuilds through a running local server or takes the lock offline. Add
  `--keep-previous-index` to retain replaced collections.
- **Uninstalling:** `apive uninstall` unregisters the `web` and `daemon` user
  services and prints exact executable removal and `uvx` recovery commands
  while keeping all settings, credentials, and data. Add `--clear-cache` for
  disposable caches, or `--purge-data` (only after stopping services and
  reviewing the exact path and keyring inventory; pass `--keep-keyring` to
  preserve shared accounts).

## Docker Compose (alternative)

Docker Compose remains supported if you prefer container isolation, need a
background stack on Windows, or already run an existing Compose installation.
Your Docker `apive-data` volume stays separate from native `uv` data.

### Starting with Docker Compose

Use Docker with Compose v2. Replace `X.Y.Z` with the exact version from
[Apive releases](https://github.com/dodo-labs-ai/apive/releases).

```bash
git clone https://github.com/dodo-labs-ai/apive.git
cd apive
git checkout apive-vX.Y.Z
cp .env.example .env
docker compose up -d --wait
```

Open `http://localhost:5174` (served by the `admin-ui` container, which proxies
`/api/*` to the `api` container on `http://127.0.0.1:8765`). If either port is
busy, set `APIVE_API_HOST_PORT` or `APIVE_ADMIN_UI_HOST_PORT` in `.env` and
restart. Compose publishes both ports strictly on `127.0.0.1`.

### Which images run

`compose.yaml` names the images that belong to your checkout:

| Checkout | What `docker compose up` does |
| --- | --- |
| A release | Pulls that release's `ghcr.io/dodo-labs-ai/apive-api` and `apive-admin-ui` images (`linux/amd64` and `linux/arm64`), unless you already have them. |
| A release whose `compose.yaml` names no image (up to `0.2.0b4`) | Builds the checkout; pass `--build` if earlier local images exist. |
| `main` or any other commit | Tries an unpublished `dev-${COMPOSE_PROJECT_NAME}` tag, then builds the checkout. |

Use `docker compose up --build` whenever you have changed source or pulled
`main`.

### Restricted registries and proxies (Docker)

If `ghcr.io` is slow or blocked and your network offers a mirror:

```bash
printf '\nAPIVE_IMAGE_REGISTRY=<mirror host>/dodo-labs-ai\n' >> .env
docker compose up -d
```

For Docker Hub, Debian apt, PyPI/uv, and npm build mirrors, use
`docker compose --env-file .env.mirrors.example up --build`. If model
providers are reachable only through a host proxy, add to `.env`:

```bash
HTTPS_PROXY=http://host.docker.internal:7890
HTTP_PROXY=http://host.docker.internal:7890
NO_PROXY=localhost,127.0.0.1,api,admin-ui,host.docker.internal
```

### Upgrading and restoring in Docker Compose

From the checkout on the host, use the exact release tag shown in Settings
or replace `X.Y.Z` with your chosen release.

```bash
git fetch origin --tags && git checkout apive-vX.Y.Z && docker compose up -d
```

To list or restore recovery points in a Docker volume:

```bash
docker compose exec api apive backup list
docker compose stop api
docker compose run --rm api apive restore --check <ID>
docker compose run --rm api apive restore <ID>
docker compose up -d
```

## 8. Development From Source

Use the source path when you are changing Apive itself rather than just
running it. Requirements: Python 3.12 or newer, Node.js 22.12+ (or 20.19+), and `uv`
for Python dependency management.

```bash
uv sync --extra dev
cp .env.example .env
uv run apive api
```

In another terminal, start the admin UI at `http://localhost:5175`:

```bash
cd admin
npm ci
npm run dev
```

Run checks for the packages you changed before opening a pull request:

```bash
uv run ruff check src tests
uv run pytest -q

cd admin
npm ci
npm run lint
npm run typecheck
npm test
npm run build
```

The same checks run in GitHub Actions. See
[CONTRIBUTING.md](../CONTRIBUTING.md) before opening a pull request.

Run `uv run apive paths` to check the data location. In source mode, prefix
CLI commands with `uv run`, for example `uv run apive sync`.

Project layout:

```text
src/apive/        Python service, CLI, pipeline, genes, plugin MCP proxy
admin/               React admin console, served at /
integrations/        Codex and Claude Code plugin packages
docs/                Quickstart, architecture overview and API notes
tests/               Python tests
```
