# Set up Apive with a coding agent

This guide is for a coding agent, such as Claude Code or Codex, that a person
asked to set up Apive on their machine. Follow the steps in order and run
each command yourself. Where a step says the person acts, tell them exactly
what to do, then wait for them.

Rules for the whole setup:

- Never ask for, read, print or write an API key, token or other credential.
  The person enters them in the admin UI, so they never pass through this
  conversation. Do not read `.env`, and leave its model settings empty.
- Never remove Apive's data: do not run `apive uninstall --purge-data`,
  `docker compose down -v` or `docker volume rm`.
- Apive listens on `127.0.0.1` only. Do not widen the host binding or expose
  the service on a network.
- Handle prerequisite checks and routine setup yourself. Use the host’s
  existing tools. If a dependency is missing, use a trusted package
  manager and prefer a user-scoped install. Obtain any required approval
  before changing system software. Never replace a system interpreter
  or edit shell startup files to work around a missing command.
- Recheck a failed step after fixing its cause. If a step needs a human
  action, explain just that action and resume when it is done. For an
  unresolved error, stop and summarize the failing step without exposing
  secrets. The [quickstart](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md)
  covers proxies, port conflicts and Docker Compose.
- Your sandbox may need the person's approval to reach the network or register
  a login service. Ask for it when a command is blocked.

## Installation choices

Use `uv` (`uv tool install --python 3.12 apive` and `apive web`) by default.
Docker Compose is supported as a secondary alternative if the person asks for
containers, already runs an existing Docker Compose stack, or needs a container
workflow on Windows; see
[Docker Compose (alternative)](quickstart.md#docker-compose-alternative).
If the person already runs Apive, check `apive destinations` and
`apive mcp status` before starting anything else. The web server, daemon
destination and agent settings are independent. A change of edition
requires a new agent session to refresh the tool list.

For native installations running 0.7.0 or later, preview the update with
`apive update --check` and run `apive update` when the owner is ready to
restart. For 0.6.0 and earlier, use the
[manual upgrade steps](quickstart.md#upgrading).

## 1. Check prerequisites and existing data

Run these checks on the computer that will run the agent. Check each one
separately so you know what needs attention.

```bash
uv --version
curl --version
python3 --version
```

Both agent plugins use the host's `python3`. Look for an existing Python 3
installation first. If `uv` is missing, install it with the host's package
manager or official installer (with approval if needed) and verify that `uv`
works. A temporary PATH change in a single tool call does not persist in a new
session. If the host requires an app restart, tell the person when to reopen it.

The public sample needs neither a local sync daemon nor a model key.

Before installing or starting Apive, check for an existing installation:

```bash
command -v apive && apive paths --json && apive web status
```

If an existing native installation (or an existing Docker Compose stack that
the person already uses) is present, ask before reusing or upgrading it.

## 2. Start Apive

Install the latest Apive release with `uv`:

```bash
uv tool install --python 3.12 apive
```

Start Apive as a background login service on macOS or Linux (systemd):

```bash
apive web install
apive web status
```

On Windows, or if a user service is not available, start Apive in the
foreground in its own terminal with `apive web` (or use
[Docker Compose](quickstart.md#docker-compose-alternative) if the person prefers
containers).

Confirm the loopback server is healthy:

```bash
curl -fsS http://127.0.0.1:8765/api/v1/health
```

The commands below use the default port `8765`. If `8765` is busy, choose
another port with `apive web install --port <port>` (or `apive web --port <port>`),
configure the plugin routing for that origin per
[Plugin routing](quickstart.md#plugin-routing) (otherwise both plugins keep
defaulting to `http://127.0.0.1:8765`), and verify the resolved origin with
`apive mcp status` before handing over.

## 3. Install the agent plugin

Install the plugin for the current agent only. Check existing marketplaces
and enabled plugins first, then run only the missing steps. Keep unrelated
agent settings intact.

```bash
# Claude Code
claude plugin marketplace add dodo-labs-ai/apive
claude plugin install memory@apive
```

```bash
# Codex
codex plugin marketplace add dodo-labs-ai/apive
codex plugin add memory@apive
```

Verify that `memory@apive` is installed and enabled using
`claude plugin list --json` or
`codex plugin list --json --marketplace apive --available`.
Inspect only the Apive entry. If the person requested both agents, repeat
for the other one. New tools load when a new session starts.

## 4. Start with keyword search

Continue to the first source without asking for a model key. Keyword
search works immediately. If the person asks for semantic search, tell
them how to configure it:

> Open http://127.0.0.1:8765/settings and choose an embedding model.
> If the provider requires a key, enter it there. Choose **Save and
> validate** and check for **Ready**. The open-source edition does
> not need a generation model.

If they set one up, confirm it when they say it is done:

```bash
curl -fsS http://127.0.0.1:8765/api/v1/health
```

The embedding model is ready when `models.embedding.state` is `ready`. If it
is not, ask the person to read the error that Settings shows for the model.

## 5. A first source

Use the public sample by default. Skip the team instructions when
setting up this sample. Connect private sources only on request.

**The sample.** Add the concepts section of the uv documentation, a public
site, and sync it yourself. If resuming, first check the sources list.
Reuse a matching public sample and its active run instead of creating
duplicates. Leave unrelated sources alone.

```bash
curl -fsS -X POST http://127.0.0.1:8765/api/v1/sources \
  -H 'content-type: application/json' \
  -d '{"type": "documentation_website", "name": "uv docs", "access_policy": "workspace",
       "config": {"base_url": "https://docs.astral.sh/uv/", "page_scope": "section",
                  "section_url": "https://docs.astral.sh/uv/concepts/"}}'
```

The answer names the source's `id`. Start its sync with that id:

```bash
curl -fsS -X POST http://127.0.0.1:8765/api/v1/sources/<id>/sync
```

Use the returned `run_id` to check the run every few seconds for up to
five minutes.

```bash
curl -fsS http://127.0.0.1:8765/api/v1/sources/<id>/sync-runs/<run_id>
```

Check the JSON `status` even when the request succeeds. Continue only on
`success`. On `failed`, stop and show the person where to find the error
under **Sources → Last sync**. If the run is still pending or running at
the time limit, stop polling and ask them to check its progress there.
Leave the existing run in place.

**A team source.** Tell the person:

> Open http://127.0.0.1:8765/sources and choose **Add source**. Pick a tool your
> team uses, enter the credentials the form asks for, and run a sync. Turn on **Sync automatically** to keep it current.

A public website needs no local helper or project. If the chosen source
requires local sync, reuse an already connected computer. For a new
computer, explain that `apive setup` installs one login service on the
host that sends selected content to the Apive server. Let the person
confirm the destination and follow the instructions in the form. Do not switch
their existing service or ask them to paste credentials into chat.

Link them to
[Add a source](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md#4-add-a-source)
for where each source's credentials come from. To follow the sync, list the
sources:

```bash
curl -fsS http://127.0.0.1:8765/api/v1/sources
```

Each source's `doc_count` grows as the sync runs.

## 6. Hand over

Tell the person what you set up: the native `uv` installation, the admin UI at
http://127.0.0.1:8765, and that `apive web status` / `apive web start` (or
`apive web` in the foreground) manages Apive later. Then ask them to start a
new agent session and try the question that fits the source they added. For the
sample:

```text
Search Apive: how do I pin the Python version of a uv project?
Cite the page you used.
```

For a team source, in their own project:

```text
Before you change this, search Apive for decisions and conventions that
apply, and show the source for each one you rely on.
```
