# Apive Memory for Claude Code

This plugin connects Claude Code to an Apive API through a thin local MCP proxy,
and adds Apive usage guidance when a session starts. Against an open-source
server it searches your synced sources and reads their artifacts; against Apive
Cloud it adds the Memory tools.
The packaged runtime and plugin version is `0.4.0-beta.5`.

With no routing variables, the plugin targets local OSS at
`http://127.0.0.1:8765/api/v1`. Otherwise put the target in the top-level `env`
object in `~/.claude/settings.json`. `APIVE_API_URL` must be an HTTP(S)
origin without an API path. OSS and Cloud share the same `/api/v1` contract.

```json
{
  "env": {
    "APIVE_API_URL": "https://apive.example.com"
  }
}
```

Set `APIVE_API_TOKEN` separately in the process or
top-level agent environment when bearer authentication is required; the token
is an identity credential, not a workspace selector. Call `list_workspaces`
when discovery is useful and pass optional `workspace_id` to any data tool for
a one-request override. It may be omitted when the account has exactly one
accessible workspace or the project has a user-confirmed local binding. Use the
`apive-setup` skill to bind a Git repository or ordinary directory. Use
`apive-daemon-setup` when the agent should securely install, configure,
verify, troubleshoot, or remove the managed local collection daemon.
Repository context remains
provenance attribution; it never selects or authorizes a workspace.

Do not add a manual MCP server block for Apive. The plugin's `.mcp.json`
registers the MCP server; duplicating it in config can pin the agent to a stale
plugin cache path after upgrades.

The bundled MCP proxy does not need a local Apive CLI or local-DB MCP
process. It forwards each tool call, and on Apive Cloud the Memory and Review calls,
through the configured immutable target. `get_attachment` is
handled locally, so an image reaches the agent as an image and a returned
`local_path` points to the agent machine.

```text
Claude Code MCP stdio -> plugin-local proxy -> HTTP(S) Apive API
get_attachment -> the image itself, or ~/.apive-agent/artifacts -> local_path
```

Claude Code may pass its exact current working directory through the optional
MCP `repository_context` argument on every Apive tool. The local proxy uses
it to derive a normalized Git remote, then
discards the path before calling OSS or Cloud. Negotiated request-scoped host
context, when supported by a client, sits behind an explicit argument and ahead
of compatible MCP Roots. Malformed
negotiated or explicit context fails before HTTP instead of silently reading
another workspace.

Install from GitHub (run inside an active Claude Code session):

```text
/plugin marketplace add dodo-labs-ai/apive
/plugin install memory@apive
```

Start a new Claude Code session after install.

To add a local folder as a source, open the Apive Admin UI, choose
**Add Source -> Local Repository**, choose your computer in **Where it runs**
and pick the folder.

Try a search:

```text
Use Apive to search for "<topic>". Call read_document with the best result's
id before relying on details, and cite the document's title and url.
```

Or give it a link to a page one of your Sources holds:

```text
Use Apive read_document to read <link>, then summarise it.
```

On Apive Cloud, list current Memories observed from active sources during a resolved time
window without inventing a topic query:

```text
Use Apive list_memories for 2026-07-21T00:00:00+08:00 through
2026-07-28T00:00:00+08:00. This is a current-Memory view, not a source
changelog. Follow next_cursor with the same filters until there is none.
```

On Apive Cloud, fetch a Memory's backing evidence:

```text
Call Apive search_memories for "<topic>". Call get_memory for the relevant
memory, then call read_document with the id of its best Evidence.
```

The plugin registers one hook, `SessionStart`. It adds static Apive usage
guidance to a new, resumed or compacted session, and it makes no network call
and writes no local state. Per-prompt memory retrieval is left to the MCP
`search` tool, which fetches query-aware context on demand.

The bundled MCP proxy lists the tools the server answers. Against an
open-source server, which has no Memory, it lists `search`, `read_document`,
`get_attachment`, `list_sources` and `list_workspaces`, and search returns source passages.
Against Apive Cloud it also lists the Memory tools, such as
`search_memories`, `get_memory` and `create_memory`. The examples above
that name a Memory tool need Apive Cloud. A plugin from an earlier release lists
the Memory tools against any server; update it.
`read_document` reads the text Apive stored, through `APIVE_API_URL`, and never
fetches the web. `get_attachment` loads an image or file the text names: an
image as itself, any other file saved under `~/.apive-agent/artifacts`.

`read_document` and `list_memories` replace `get_resource` and
`list_recent_memories`, and `search_memories` is new. If your permission
settings allow Apive's tools by name, change the names there.

The plugin captures nothing on its own. On Apive Cloud, to keep something,
ask Claude Code to remember it: the agent shows a preview, and after you confirm
it writes one private Memory with the MCP `create_memory` tool.

## Moving from the MemForge plugin

The plugin used to install as `memory@memforge`. That marketplace no longer updates.
Remove it and install `memory@apive` as
[Moving from MemForge to Apive](https://github.com/dodo-labs-ai/apive/blob/main/docs/migrating-from-memforge.md) describes, after the server runs
Apive.

## Upgrading from 0.2.0-beta.1 or earlier

Earlier plugin releases uploaded redacted session windows automatically. That
capture is removed, and Apive refuses those uploads. Update the plugin and
restart Claude Code:

```bash
claude plugin marketplace update apive
claude plugin update memory@apive
```

After the update:

- You can delete `queue.sqlite`, `queue.sqlite-wal`, `queue.sqlite-shm` and
  `worker.lock` in `~/.apive-agent`; nothing reads them. Keep `~/.apive-agent/artifacts` if you use
  `get_attachment`.
- A `hook_workspace_id` entry in `~/.apive/workspace-bindings.json` is
  ignored. The `apive-setup` skill reports it and can remove it.
- Memories captured from earlier sessions belong to the Claude Code Session
  Source. A server on a release after 0.2.0b2 retires that Source
  when it upgrades, with the Memories no other Source supports. On a server
  still on 0.2.0b2, delete the Source in the admin UI to retire it the same way.

## Troubleshooting

**Claude Code shows `Apive hook skipped: /hooks/receipts returned HTTP 410` or
`Apive hook skipped: /hooks/receipts returned HTTP 404` at the end of a turn
or at compaction.** An earlier plugin release is still installed, and Apive
no longer accepts its session uploads: a 0.2.0b2 server answers `410`, and a
later server, which no longer has the upload routes, answers `404`. Update the
plugin with the commands above and restart Claude Code.
