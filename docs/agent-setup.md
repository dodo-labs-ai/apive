# Set up Apive with a coding agent

This guide is for a coding agent, such as Claude Code or Codex, that a person
asked to set up Apive on their machine. Follow the steps in order and run
each command yourself. Where a step says the person acts, tell them exactly
what to do, then wait for them.

Rules for the whole setup:

- Never ask for, read, print or write an API key, token or other credential.
  The person enters them in the admin UI, so they never pass through this
  conversation. Do not read `.env`, and leave its model settings empty.
- Never remove Apive's data: do not run `docker compose down -v` or
  `docker volume rm`.
- Apive listens on `127.0.0.1` only. Do not change the port bindings in
  `compose.yaml` or expose the service on a network.
- If a command fails, show the person the error and stop. The
  [quickstart](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md)
  covers slow registries, proxies and port conflicts.
- Your sandbox may need the person's approval to reach the network or the
  Docker socket. Ask for it when a command is blocked.

## 1. Check Docker and an existing install

```bash
docker compose version
docker compose ls --all --filter name=apive
docker volume ls -q --filter name=apive_apive-data
```

Apive needs Docker with Compose v2. If the first command fails, ask the
person to install or start Docker, and continue when it works.

If the second command lists an `apive` project, or the third lists
`apive_apive-data`, Apive is already set up on this machine and has
data. Stop and ask the person whether to use that install: starting another
checkout would upgrade its data to that checkout's release. To use it, run the
remaining steps from the checkout the second command lists under CONFIG FILES,
or the one the person names.

## 2. Start Apive

Ask the person where to keep Apive, suggesting `~/apive`. Do not clone
it inside their own project. Then clone it there and move to the latest release:

```bash
git clone https://github.com/dodo-labs-ai/apive.git ~/apive
cd ~/apive
git checkout -q "$(git describe --tags --abbrev=0 --match 'apive-v*')"
```

In the checkout, create `.env` unless one exists, and start the stack:

```bash
[ -f .env ] || cp .env.example .env
docker compose up -d --wait
```

`--wait` returns once the API reports healthy. Compose pulls the release's
prebuilt images, or builds them from the checkout when the release names none.
If a pull fails it prints the registry's error, such as `denied` or `not found`,
and goes on to build the images; let that finish, because it is not a failure.
A build can take several minutes,
longer than a shell tool's default timeout, so allow up to 15 minutes.
If the command itself fails, show the person `docker compose logs api` and stop.

The commands below use the default ports. If the person set other ports in
`.env`, `docker compose port api 8765` shows the API's address.

## 3. Install the agent plugin

Run `python3 --version` on the host. Both plugins need `python3` on the
agent’s PATH. If it is missing, ask the person to install Python 3 before
continuing.

Install the plugin for the agent you are. A marketplace that is already added
or a plugin that is already installed counts as done.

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

Ask the person whether they also use the other agent, and install it there
only if they say so. The plugin's tools load when a new session starts,
so they are not available in this one.

## 4. Start with keyword search

Continue to the first source without asking for a model key. Keyword
search works immediately. If the person asks for semantic search, tell
them how to configure it:

> Open http://localhost:5174/settings and choose an embedding model.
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

Ask the person whether to start with a public sample, which needs no
credentials, or with a tool their team uses.

**The sample.** Add the concepts section of the uv documentation, a public
site, and sync it yourself:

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

> Open http://localhost:5174/sources and choose **Add source**. Pick a tool your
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

Tell the person what you set up: the checkout directory, the admin UI at
http://localhost:5174, and that `docker compose up -d` in the checkout starts
Apive again later. Then ask them to start a new agent session and try
the question that fits the source they added. For the sample:

```text
Search Apive: how do I pin the Python version of a uv project?
Cite the page you used.
```

For a team source, in their own project:

```text
Before you change this, search Apive for decisions and conventions that
apply, and show the source for each one you rely on.
```
