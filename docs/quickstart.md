# Quickstart

This guide starts Apive on your machine, connects Claude Code, Cursor or
Codex, adds a first source, and shows how agents search it and open the sources behind
the results.

## 1. Start The Stack

Requirements:

- Docker with a current Compose v2
- For the Codex or Claude Code plugin, `python3` on the host PATH
- Optionally, an embedding endpoint for semantic search and a key if the
  provider requires one. Keyword search works without a model.

```bash
git clone https://github.com/dodo-labs-ai/apive.git
cd apive
git checkout -q "$(git describe --tags --abbrev=0 --match 'apive-v*')"
cp .env.example .env
```

The `git checkout` line moves to the latest release. Leave the model settings
empty to start. For semantic search, you can add an embedding model later
in Settings or [configure it in `.env`](#configuring-models-in-env).

Then start the stack:

```bash
docker compose up
```

Open `http://localhost:5174`. The UI is served by the `admin-ui` container and
proxies `/api/*` requests to the `api` container. The API is also available
directly at `http://localhost:8765`.

Runtime data is stored in the `apive-data` Docker volume. Remove that volume
only when you intentionally want a clean local instance. To move to a new
release, see [Upgrading](#upgrading).

### Which images run

`compose.yaml` names the images that belong to your checkout:

| Checkout | What `docker compose up` does |
| --- | --- |
| A release | Pulls that release's `ghcr.io/dodo-labs-ai/apive-api` and `apive-admin-ui` images, built for `linux/amd64` and `linux/arm64`, unless you already have them. |
| A release whose `compose.yaml` names no image, as every release up to 0.2.0b4 does | Builds the checkout, unless images from an earlier build exist. Compose then runs those without a message, so add `--build` to run this checkout. |
| `main` or any other commit | Tries a tag that is never published, `dev-` and the Compose project's name, so the pull fails and Compose builds the checkout. |

When a pull fails, because the registry cannot be reached or the release has no
images yet, Compose goes on to build the images from your checkout. At a
terminal you see the pull give way to `[+] Building`; in a log or an agent's
shell, Compose also prints the registry's error, such as `denied` or `not found`.
The build takes several minutes, and it runs your checkout's code, so it is safe
to let it finish. `docker compose pull` shows why the pull failed, and
`docker compose up --no-build` stops at the failure instead of building.

`docker compose up --build` always builds your checkout and does not try the
registry. Compose reuses an image it already has, so use `--build` whenever you
have changed the source or pulled `main`.

### Network scope

This OSS profile is single-user and authentication-free. Compose publishes both
ports on host loopback only (`127.0.0.1`), so the browser, the CLI, the local
collection daemon, and host-side Codex or Claude Code plugins on the same
machine can connect, while other LAN devices cannot. Do not use this profile as
a shared or remote service.

A client running in another container has its own `localhost`; give it an
explicit host/container route instead of widening the published host binding.

If either port is already in use, set `APIVE_API_HOST_PORT` or
`APIVE_ADMIN_UI_HOST_PORT` in `.env` and restart with the same
`docker compose up` command.

### Restricted or slow registry networks

If `ghcr.io` is slow or blocked and your network offers a mirror of it, add the
mirror to `.env`, where the last value of a setting counts. No public mirror has
been verified for these images. The image tag stays the one your checkout names:

```bash
printf '\nAPIVE_IMAGE_REGISTRY=<mirror host>/dodo-labs-ai\n' >> .env
docker compose up
```

Without a mirror, Compose builds the images instead. If the base images of that
build fail to pull from Docker Hub, set a mirror prefix in `.env` before
rebuilding:

```bash
sed -i.bak 's#^APIVE_DOCKERHUB_PREFIX=.*#APIVE_DOCKERHUB_PREFIX=docker.m.daocloud.io/library/#' .env
docker compose up --build
```

The repository also includes a build mirror profile covering Docker Hub, Debian
apt, PyPI/uv, and npm:

```bash
docker compose --env-file .env.mirrors.example up --build
```

Copy `.env.mirrors.example` to `.env` only when you also want to edit local
model keys or ports.

### Reaching model providers through a proxy

The API container calls the model providers itself. If they are reachable only
through a proxy on your machine, add it to `.env` and restart the stack.
`host.docker.internal` is the host as the container sees it, and the proxy must
accept connections from the container:

```bash
HTTPS_PROXY=http://host.docker.internal:7890
HTTP_PROXY=http://host.docker.internal:7890
NO_PROXY=localhost,127.0.0.1,api,admin-ui,host.docker.internal
```

A model server on your machine, such as Ollama at `host.docker.internal`, is
reached directly through `NO_PROXY`.

The image build downloads packages too. When the build can reach them only
through the same proxy, pass it to the build; Docker uses these values while
building and does not keep them in the image:

```bash
docker compose build \
  --build-arg HTTPS_PROXY=http://host.docker.internal:7890 \
  --build-arg HTTP_PROXY=http://host.docker.internal:7890
docker compose up
```

## 2. Optional Embedding Model

For keyword search, [install the agent plugin](#3-install-agent-plugins)
and [try the public uv docs](../README.md#2-sync-a-sample-source).

An embedding model adds semantic search by turning passages and queries into
vectors. Open `http://localhost:5174/settings`, choose a provider and fill
in what it asks for:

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

If Apive runs in Docker and your model server runs on your Mac, use
`http://host.docker.internal:<port>` instead of `http://localhost:<port>`.
Inside the container, `localhost` points back to the container itself.

### Configuring models in `.env`

You can name the embedding model in `.env` instead of Settings:

```bash
APIVE_EMBEDDING_MODEL=...
APIVE_EMBEDDING_BASE_URL=...
APIVE_EMBEDDING_API_KEY=...
```

These values apply until you save and validate a model in Settings; from then
on the saved model is used. A plain model name is sent to the
OpenAI-compatible endpoint at the base URL, and a name that starts with a
provider LiteLLM knows (`ollama/nomic-embed-text`) is a LiteLLM route. A base
URL left unset is `https://api.openai.com/v1`.

Restart the stack after editing `.env`:

```bash
docker compose up
```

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
Docker running while the agent client is open.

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

**Apive server** uses the server you already run in Docker. For a local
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

## 6. Install The Host CLI

Install the host-side CLI in an isolated environment when you want to query the
service from a terminal or run local-source adapters from this machine:

```bash
uv tool install --python 3.12 apive
apive --help
```

This installs the full CLI available today. With pipx and Python 3.12, use
`pipx install --python python3.12 apive`. Keep using pipx for an existing pipx
installation. Version 0.5.1 supports `apive setup` but its `apive upgrade`
only manages pipx installations. For a uv installation on 0.5.1, stop the
daemon, reinstall the required full version with
`uv tool install --force --python 3.12 'apive==X.Y.Z'` and restart the daemon.

`apive` is the Python distribution name; the installed command and import
package remain `apive`.

### Native installation preview

The commands in this section target 0.6.0 or later. They are available
from a release-style build of this checkout. The version in the checkout
is still 0.5.1. Installing the published 0.5.1 wheel will not provide them.

Build once from the repository root. Node is only needed to build the UI.

```bash
(cd admin && npm ci && npm run build)
APIVE_REQUIRE_WEB_ASSETS=1 uv build
uv tool install --python 3.12 dist/apive-0.5.1-py3-none-any.whl
apive paths
apive web
```

Open http://127.0.0.1:8765 for both the UI and the API. Use `--port` to
choose a free port and `--open` to launch your browser. The web server
binds only to IPv4 loopback. Stop the foreground server before running
`apive web install` to start it at login on macOS or Linux with systemd user
services. Use `apive web status`, `start`, `stop`, `restart`, `logs` or
`uninstall` to manage it. Windows supports foreground use only. Installing
the web service leaves the separate Local Sync daemon unchanged.

Once published, install a pinned release with
`uv tool install --python 3.12 'apive==X.Y.Z'`. Use `uvx` for trials only.
For a computer that only collects for another server, the planned
`apive-collector` distribution provides the same CLI without a local server.
Use a separate environment because both packages install the `apive` command.
For browser sign-in use Google Chrome and the matching `[browser]` extra
(e.g. `uv tool install --force --python 3.12 'apive[browser]==X.Y.Z'`
after publication). Set `APIVE_CHROME_PATH` to choose an executable.

- **Data.** `apive paths --json` lists every path. Per-file overrides win,
  followed by `APIVE_HOME`, `APIVE_BASE_DIR`, an existing `~/.apive` directory,
  then macOS Application Support, Linux XDG directories or Windows LocalAppData.
  Set `APIVE_HOME` before the first launch for a portable installation.
  Keep the same root for every command. A Docker volume remains separate.
- **Keys.** New web installs use the OS keyring for the encryption key.
  To use a private file instead, start with `apive web --key-storage file`.
  Preserve that file or keyring entry separately. The recorded backend in
  `secrets/key-backend.json` contains no key. If the key goes missing, restore
  it before saving credentials. Docker uses a file in the volume by default.
- **Capacity.** Health reports local disk, RAM and vector usage. Ingestion
  pauses below 512 MiB free disk or 256 MiB available RAM, or at 250,000
  vectors. Reads stay available. Configure `APIVE_MIN_FREE_DISK_MB`,
  `APIVE_MIN_AVAILABLE_RAM_MB`, `APIVE_MAX_VECTORS` or
  `APIVE_RESOURCE_GUARDS_ENABLED` for the installation.
- **Recovery.** Stop the server and run `apive doctor --strict`. Warnings
  including missing optional browser support fail strict checks.
  `apive backup create` prints an ID. Check it with `apive restore --check ID`
  before `apive restore ID`. The restore needs free space for both the live
  data and the point plus 15 percent. If interrupted, repeat the same restore.
  Migration receipts are in `receipts/` and the current generation is in
  `manifest.json`. To inspect damaged data, use `apive web --safe-mode` for
  diagnostics, export and keyword search on a current schema. With the
  server stopped, `apive backup export --output PATH` writes source settings,
  document metadata and Markdown. Protect the exported content as private.
  The export is limited to 256 MiB, 50,000 Markdown files and 16 MiB per document.
- **Vectors.** Run `apive reindex --check` offline. `apive reindex --apply`
  rebuilds through a running local server or takes the lock itself offline.
  Add `--keep-previous-index` to retain replaced collections. Make a backup
  before consenting to discard older vector data with `--drop-earlier-vectors`.
- **Updates.** `apive upgrade` matches the daemon to its server with uv or
  pipx. Stop the local server before changing the full package. If a remote
  server runs an older version, prefer a separate collector. An explicit
  `--allow-local-downgrade` does not make newer data readable by an old release.
- **Removal.** `apive uninstall` unregisters both services and prints the
  executable removal and version-specific recovery commands. It keeps your
  settings, credentials and data. Add `--clear-cache` for disposable files.
  Only use `--purge-data` after stopping both services and reviewing every
  listed path and shared account. Use `--keep-keyring` to preserve accounts
  used by other installations. The separate `apive daemon uninstall`
  removes that daemon's credentials.

### Connect this computer for local sync

Skip this step for CLI searches and sources that run on the server.
Docker Compose starts the API and admin UI. When a source needs a
computer, select **Start setup** and confirm the server. If you installed
the CLI above, select **Continue**. Run the command shown in the form to
set up one login service on that host. Reuse it for additional sources.
For the default self-hosted address, run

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
asks before changing servers. Older clients, including 0.4.1, can switch
without prompting. An exported `APIVE_API_URL` still overrides the saved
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

Check out the new release and start it. The `apive-data` volume, with your
sources and settings, is kept. Moving from 0.3 to 0.4, read
[Upgrading to 0.4](upgrading-to-0.4.md) first: Memory moved to Apive Cloud.
Then run:

```bash
git fetch origin --tags
git checkout -q "$(git describe --tags --abbrev=0 --match 'apive-v*' origin/main)"
docker compose up -d
```

Compose pulls the release's images and replaces the containers. The images of the
release you left stay on disk until you remove them with `docker image rm`.

If `grep image: compose.yaml` prints nothing, as for every release up to 0.2.0b4,
the release has no images to pull. Use `docker compose up -d --build` for it: a
plain `up -d` goes on running the images you already have, without a message.

A checkout that follows `main` moves with `git pull` and
`docker compose up -d --build` instead.

When the new release has schema migrations that the data has not applied
yet, it upgrades the data before it serves anything:

1. It takes a **recovery point**: a copy of the database, made with the SQLite
   backup API, and of the vector index, saved under `/data/backups` in the
   volume. The copy is made only while no other Apive process has the data
   open. The newest recovery point of each of the three most recent schema
   versions is kept, and so are the newest three taken before a restore;
   older ones are deleted.
2. It applies the database migrations of the new release, each one together
   with the record that it was applied. A migration that fails is rolled back
   whole, and so is one interrupted by a crash or a stopped container: the
   database stays as the last completed migration left it, and the next start
   applies the remaining migrations again. That start keeps the recovery point
   taken before the upgrade began rather than taking another.

If a migration fails, the `api` container exits and `docker compose logs api`
names the migration and the recovery point taken before it. An upgrade needs
space for a copy of the database and vector index, plus the document store on complete backups.

A release refuses to start on data that a newer release has upgraded, and
names the recovery point to restore. Going back to an older release therefore
means restoring the recovery point taken before the upgrade.

### Restoring a recovery point

List the recovery points. While the stack runs:

```bash
docker compose exec api apive backup list
```

When the `api` container is not running, for example after an upgrade it
refused or that failed:

```bash
docker compose run --rm api apive backup list
```

Each recovery point shows the schema version of the data it holds and the
release that took it before upgrading. A restore replaces the database and
vector index with the recovery point and is refused while Apive runs, so
stop the `api` service first:

```bash
docker compose stop api
docker compose run --rm api apive backup restore <ID>
```

The restore asks for confirmation (`--yes` skips it) and keeps the data it
replaces as a new recovery point, so it can be undone the same way. If a
restore stops before it finishes, Apive refuses to start until the same
restore is run again. Then start the release you want to run. To go back to
the release before the upgrade, check it out and start it, adding `--build` if
its `compose.yaml` names no image:

```bash
git checkout <previous release tag>
docker compose up -d
```

Starting the newer release again instead upgrades the restored data again.

Keep a separate backup outside the `apive-data` volume in case you lose it.
Version 0.5.1 wrote format 1 points that leave documents unchanged on restore.
The native preview and corresponding API image also read these points. New
format 2 points include the documents, database, vector index and checksums.
A restore replaces the documents too. Preserve the encryption key separately.
Use the release that created a complete backup or a compatible newer release
to restore it. Manual points are never automatically pruned.

From source, run the same commands with `uv run apive backup list` and
`uv run apive backup restore <ID>` after stopping `apive api`.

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
