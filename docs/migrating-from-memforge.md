# Moving from MemForge to Apive

MemForge is now Apive. This release renames the package, the command, the configuration, the images and the agent plugin. Your data carries over, but you move it once by hand, because Apive keeps nothing under the old names.

From 0.4 the open-source edition no longer writes or searches Memories. Move your data as below, then read [Upgrading to 0.4](upgrading-to-0.4.md) to export the Memories it holds.

## What changes

| Thing | Before | After |
|---|---|---|
| Python package | `memforge-ai` | `apive` |
| Command | `memforge` | `apive` |
| Environment variables | `MEMFORGE_*` | `APIVE_*` (same suffix, for example `APIVE_API_URL`) |
| Data and settings directory | `~/.memforge` | `~/.apive` |
| Database file | `db/memforge.db` | `db/apive.db` |
| Agent cache | `~/.memforge-agent` | `~/.apive-agent` |
| Daemon service | launchd `com.memforge.local-daemon`, systemd `memforge-local-daemon.service` | `com.apive.local-daemon`, `apive-local-daemon.service` |
| Compose project and volume | `memforge`, `memforge_memforge-data` | `apive`, `apive_apive-data` |
| Images | `ghcr.io/dodo-labs-ai/memforge-api`, `memforge-admin-ui` | `ghcr.io/dodo-labs-ai/apive-api`, `apive-admin-ui` |
| Agent plugin | `memory@memforge` | `memory@apive` |
| Claude Code tool names | `mcp__plugin_memory_memforge__*` | `mcp__plugin_memory_apive__*` |
| Repository | `github.com/dodo-labs-ai/mem-forge` | `github.com/dodo-labs-ai/apive` (the old address redirects) |

Old and new versions cannot talk to each other. The server's discovery path changes from `/.well-known/memforge` to `/.well-known/apive`, and so do the device credential handshake and the error codes. Upgrade the server first, then every computer's daemon and every agent plugin. Don't update the plugin before the server.

A MemForge plugin still installed against an Apive server stops before it sends anything, with `memforge_capability_version_unsupported`. Against an Apive server that predates this change, it stops with `memforge_capability_content_type_invalid` when the Compose admin UI answers, or `memforge_capability_unavailable` when it reaches the API directly. Any of these errors means the plugin is the old one: replace it as [Agent plugins](#agent-plugins) shows.

Most saved tokens and sign-ins stay where they are. Tokens a computer keeps for its Sources, and Jira and Teams browser sign-ins, live in the operating system's keychain under names that do not change, so you don't enter them again. The one exception is the API token the local daemon uses to reach an authenticated server: `apive setup` asks for it once more.

## Docker Compose

Run these commands in your Apive checkout, after you pull the release. They use the default project name. If you set `COMPOSE_PROJECT_NAME`, put your own project name in place of `memforge` and `apive`, in the volume names too.

```bash
# 1. Stop the old stack. Its volume stays.
docker compose -p memforge down

# 2. Copy the data into the new volume and rename the database files inside it.
docker volume create --label com.docker.compose.project=apive \
  --label com.docker.compose.volume=apive-data apive_apive-data
docker run --rm \
  -v memforge_memforge-data:/from:ro \
  -v apive_apive-data:/to \
  alpine sh -c '
    cp -a /from/. /to/
    cd /to/db && for f in memforge.db*; do [ -e "$f" ] && mv "$f" "apive.db${f#memforge.db}"; done
    for d in /to/backups/*/; do [ -e "$d/memforge.db" ] && mv "$d/memforge.db" "$d/apive.db"; done
    true'

# 3. Rename your environment variables, then check that none are left.
[ -f .env ] && sed -i.bak 's/MEMFORGE_/APIVE_/g' .env
[ -f .env ] && grep -n MEMFORGE_ .env && echo "Rename these before you continue."

# 4. Start Apive.
docker compose up -d
```

Step 3 matters. If `.env` sets `MEMFORGE_SECRET_KEY` and it is not renamed, Apive starts without its key and cannot read the source tokens it stored.

When Apive shows your Sources, remove the old volume with `docker volume rm memforge_memforge-data`.

## The command, server or daemon installed with pip or uv

```bash
memforge daemon uninstall --yes          # only on computers that ran the daemon
pip uninstall -y memforge-ai             # or: uv tool uninstall memforge-ai
pip install apive                        # or: uv tool install apive

# Run this before any apive command, so ~/.apive does not exist yet.
if [ -e ~/.apive ]; then echo "~/.apive already exists: merge ~/.memforge into it by hand."; else mv ~/.memforge ~/.apive; fi
cd ~/.apive/db && for f in memforge.db*; do [ -e "$f" ] && mv "$f" "apive.db${f#memforge.db}"; done
for d in ~/.apive/backups/*/; do [ -e "$d/memforge.db" ] && mv "$d/memforge.db" "$d/apive.db"; done
[ -f ~/.apive/cli.toml ] && sed -i.bak 's/"MEMFORGE_/"APIVE_/g' ~/.apive/cli.toml
[ -d ~/.memforge-agent ] && [ ! -e ~/.apive-agent ] && mv ~/.memforge-agent ~/.apive-agent
rm -rf "${XDG_CACHE_HOME:-$HOME/.cache}/memforge"

# In your shell profile, rename every MEMFORGE_ variable to APIVE_. Then open a new shell and check:
env | grep '^MEMFORGE_' && echo "Rename these before you continue."

apive setup                              # only on computers that ran the daemon; asks for the API token again
```

If `MEMFORGE_BASE_DIR` pointed at another directory, move that directory's `db/memforge.db` and its recovery points the same way, and set `APIVE_BASE_DIR`. If `MEMFORGE_STORAGE_DB_PATH` named a database file, keep the file where it is and set `APIVE_STORAGE_DB_PATH` to the same path.

## Agent plugins

On a computer where you only use the plugin, and did not follow the pip or uv steps above, move its workspace bindings and file cache first:

```bash
mkdir -p ~/.apive
[ -f ~/.memforge/workspace-bindings.json ] && [ ! -e ~/.apive/workspace-bindings.json ] && \
  mv ~/.memforge/workspace-bindings.json ~/.apive/
[ -d ~/.memforge-agent ] && [ ! -e ~/.apive-agent ] && mv ~/.memforge-agent ~/.apive-agent
```

Claude Code:

```text
/plugin uninstall memory@memforge
/plugin marketplace remove memforge
/plugin marketplace add dodo-labs-ai/apive
/plugin install memory@apive
```

If you set `MEMFORGE_API_URL`, `MEMFORGE_API_TOKEN` or another `MEMFORGE_` key in the `env` object of `~/.claude/settings.json` or a project's `.claude/settings.json`, rename it to `APIVE_`. A plugin that finds no `APIVE_API_URL` uses a local server at `http://127.0.0.1:8765` without saying so. If your Claude Code permission rules allow `mcp__plugin_memory_memforge__*` tools, rename them to `mcp__plugin_memory_apive__*`.

Codex:

```bash
codex plugin remove memory@memforge
codex plugin marketplace remove memforge
codex plugin marketplace add dodo-labs-ai/apive
codex plugin add memory@apive
```

If you configured the plugin in `~/.codex/config.toml`, rename its `[memforge]` table to `[apive]`, and its keys to `APIVE_API_URL`, `APIVE_API_TOKEN` and `APIVE_EDITION`.

## What resets once

- The old admin UI under `/v1/` forgets the selected project and the cross-project setting.
- The local daemon asks for its API token again when you run `apive setup`.
- Short trace ids in the agent evaluation start with `aps1-` and `apo1-` instead of `mfs1-` and `mfo1-`, and evaluator names start with `apive.`. Traces and assessments recorded before the upgrade keep their old ids and names, so they do not match ones recorded after it for the same event.

## What stays as it was

- A memory you corrected or wrote by hand before the upgrade keeps its source link, `memforge://user-memory/...` or `memforge://memory-corrections/...`. It only shows where the memory came from, and nothing reads it.
- Recovery points made before the upgrade restore normally after the steps above.
