<h1><img src="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/logo.svg" width="36" align="absmiddle" alt=""> Apive</h1>

**Give every agent your team's knowledge on day one.**

Search for AI agents over everything your team writes down. Your docs,
tickets and chat, synced ahead of time, searchable over MCP, and cited back
to the source.

<p>
  <a href="https://github.com/dodo-labs-ai/apive/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/dodo-labs-ai/apive/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="License Apache 2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue">
  <a href="https://pypi.org/project/apive/"><img alt="PyPI" src="https://img.shields.io/pypi/v/apive"></a>
</p>

<p align="center">
  The open-source edition runs on your machine. The <b>Team Cloud Edition</b> is on the way:
  we host it and provide the models, and it adds Memory, the short, cited facts
  a model keeps current as your sources change.
  <a href="https://github.com/dodo-labs-ai/apive/discussions/13">Join the waitlist</a>.
</p>

## Why Apive

- **Brings your team's wiki, tickets and chat to your coding agents.** On its
  own, a coding agent sees only the local checkout. Apive syncs sources such as
  Confluence, Jira and Teams ahead of time and indexes them in one place, so
  agents search that index instead of querying each tool. New sources plug into
  the same
  [connector interface](https://github.com/dodo-labs-ai/apive/blob/main/docs/architecture.md#adding-a-source),
  so the list can keep growing.
- **Gives agents passages, not documents that blow up their context.** Each
  document is split into source passages. Agents search them over MCP by
  keyword, and by meaning if you add an embedding model, and get the best
  passages with a link to the source. A whole document enters the context only
  when the agent asks for it.
- **Stays current with your sources.** Sync on demand or on a schedule.
  Apive replaces passages when a document changes and removes a document
  when the source confirms its deletion.
- **Cites every result.** Each passage names the document it came from and,
  where one exists, links to the original page, ticket or file. The agent can
  open the text before and after a passage, or the whole document, to check it.
- **Runs on your machine.** The open-source edition is Apache-2.0 and
  single-user, with local storage and your own embedding key. It needs no
  generation model. The agent plugins don't record your sessions. The hosted
  [Team Cloud Edition](https://github.com/dodo-labs-ai/apive/discussions/13)
  will give the whole team one shared workspace, with Memory.

## Quick start

Run Apive locally for one user. Sync a public documentation site and ask
your coding agent for an answer with a link to the page. Keyword search
needs no Apive account or model API key. Your coding agent may require its
own sign-in.

**Let your agent set it up.** Paste this into Claude Code or Codex.

```text
Set up Apive for me. Follow this guide and try the public sample.
https://raw.githubusercontent.com/dodo-labs-ai/apive/main/docs/agent-setup.md
```

When setup finishes, start a new session and [try a question](#4-ask).
For manual setup, follow the steps below with
[uv](https://docs.astral.sh/uv/getting-started/installation/).

### 1. Start Apive

```bash
uv tool install --python 3.12 apive
apive web
```

The admin UI and API open together at http://127.0.0.1:8765. To run Apive as a
background login service on macOS or Linux (systemd), stop the foreground
server and run `apive web install`.

For Jira or Teams browser sign-in, install Google Chrome and run
`apive browser enable` on the computer where you sign in (Apive 0.8.0 or
later). On 0.7.0, run `apive update` first. On 0.6.0,
[upgrade manually](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md#upgrading-from-060-manually).
If you change `APIVE_CHROME_PATH`, re-register an installed local sync
service with `apive daemon install` or `apive setup`. Restarting alone
keeps the previous environment.

For other versions or Docker, see the [upgrade steps](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md#upgrading).

Prefer containers, or want a managed background stack on Windows?
[Docker Compose](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md#docker-compose-alternative)
is also supported as an alternative.

### 2. Sync a sample source

In the admin UI, open **Sources**, choose **Add source**, then
**Documentation website**:

1. **Site URL:** `https://docs.astral.sh/uv/`, then **Next**.
2. **Sync scope:** **One section**, with **Section URL**
   `https://docs.astral.sh/uv/concepts/`, then **Next**.
3. **Create source**. Apive requests the first sync automatically.
   If the start is unconfirmed, check **Last sync** on the Sources page.
   If no sync started, choose **Sync now** from the source’s actions.

The Apive server reads this public
site directly. You can search the results without creating a project,
installing a background service or configuring a model.

### 3. Connect your agent

For manual installation, the Claude Code and Codex plugins use the host’s
`python3`. The `uvx` option for other MCP clients uses
[uv](https://docs.astral.sh/uv/getting-started/installation/).

<details open>
<summary><b>Claude Code</b></summary>

Install the plugin inside a Claude Code session. It adds the search tools and
a short note at session start that tells the agent when to use them:

```text
/plugin marketplace add dodo-labs-ai/apive
/plugin install memory@apive
```

Or add only the MCP server, from a terminal:

```bash
claude mcp add apive --scope user -- uvx apive-mcp
```

</details>

<details>
<summary><b>Cursor</b></summary>

<a href="https://cursor.com/install-mcp?name=apive&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyJhcGl2ZS1tY3AiXX0%3D"><img src="https://cursor.com/deeplink/mcp-install-dark.svg" alt="Add Apive to Cursor" height="32"></a>

Or add it to `~/.cursor/mcp.json` yourself:

```json
{
  "mcpServers": {
    "apive": {
      "command": "uvx",
      "args": ["apive-mcp"]
    }
  }
}
```

</details>

<details>
<summary><b>Codex</b></summary>

```bash
codex plugin marketplace add dodo-labs-ai/apive
codex plugin add memory@apive
```

</details>

<details>
<summary><b>Any other MCP client</b></summary>

Start `uvx apive-mcp` as a stdio server. It talks to the Apive at
`http://127.0.0.1:8765`; set `APIVE_API_URL` to use another. See
[Cursor, and Claude Code without the plugin](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md#cursor-and-claude-code-without-the-plugin).

</details>

### 4. Ask

Start a new agent session and ask:

```text
Search Apive: how do I pin the Python version of a uv project?
Cite the page you used.
```

The agent searches the passages Apive stored, answers from them, and links the
uv page each one came from.

### Next: your team's sources

Add the sources your team writes in, such as Confluence, Jira, Notion, GitHub,
Teams or a local folder, the same way, and turn on **Sync automatically** to
keep them current. Search ranks by keywords until you choose an embedding
model in **Settings**, from OpenAI, OpenRouter or Ollama for example; then it
also finds passages by meaning. Enter provider keys in Settings. A hosted embedding provider receives text for indexing and search.

The [quickstart](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md)
covers every source and model provider, the host CLI, proxies and upgrades.

## How it works

```mermaid
flowchart LR
  subgraph You["Your machine"]
    CC["Claude Code, Cursor, Codex"]
    Plugin["Apive plugin"]
    API["Apive"]
    Split["Split each document<br/>into source passages"]
    Store[("Local storage")]
  end
  Docs["Your team's wikis, tickets,<br/>repositories and chat"]

  CC --> Plugin
  Docs -- "sync" --> API
  API --> Split --> Store
  Plugin -- "search, open a source" --> API
  API -- "read" --> Store
```

1. **Sync.** Connectors read your docs, tickets and chat, on a schedule or
   when you ask, and keep only what changed.
2. **Index.** Each document is split into source passages, indexed for keyword
   search and, with an embedding model, for semantic search.
3. **Search.** Agents search the passages over MCP and open the document
   behind any of them.

More detail: [architecture overview](https://github.com/dodo-labs-ai/apive/blob/main/docs/architecture.md).

## Integrations

Apive sits between the systems where your team writes things down and the
agents that do the work.

**Agent integrations**

<p>
  <img src="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/claude.svg" width="18" height="18" align="absmiddle" alt="">&nbsp;Claude&nbsp;Code&nbsp;&nbsp;&nbsp;
  <picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/openai-dark.svg"><img src="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/openai-light.svg" width="18" height="18" align="absmiddle" alt=""></picture>&nbsp;Codex&nbsp;&nbsp;&nbsp;
  Cursor&nbsp;&nbsp;&nbsp;
  Any&nbsp;MCP&nbsp;client
</p>

**Sources**

<table>
  <tr>
    <td>Docs and wikis</td>
    <td nowrap>
      <img src="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/confluence.svg" width="18" height="18" align="absmiddle" alt="">&nbsp;Confluence&nbsp;&nbsp;&nbsp;
      <picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/notion-dark.svg"><img src="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/notion-light.svg" width="18" height="18" align="absmiddle" alt=""></picture>&nbsp;Notion&nbsp;&nbsp;&nbsp;
      <img src="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/globe.svg" width="18" height="18" align="absmiddle" alt="">&nbsp;Documentation&nbsp;websites&nbsp;&nbsp;&nbsp;
      <picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/github-dark.svg"><img src="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/github-light.svg" width="18" height="18" align="absmiddle" alt=""></picture>&nbsp;GitHub&nbsp;repo&nbsp;docs&nbsp;&nbsp;&nbsp;
      <img src="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/folder.svg" width="18" height="18" align="absmiddle" alt="">&nbsp;Local&nbsp;folders
    </td>
  </tr>
  <tr>
    <td>Tickets</td>
    <td nowrap><img src="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/jira.svg" width="18" height="18" align="absmiddle" alt="">&nbsp;Jira</td>
  </tr>
  <tr>
    <td>Chat</td>
    <td nowrap><img src="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/teams.svg" width="18" height="18" align="absmiddle" alt="">&nbsp;Teams</td>
  </tr>
  <tr>
    <td>Planned</td>
    <td nowrap>
      <img src="https://raw.githubusercontent.com/dodo-labs-ai/apive/main/.github/assets/icons/obsidian.svg" width="18" height="18" align="absmiddle" alt="">&nbsp;Obsidian
    </td>
  </tr>
</table>

[Add a source](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md#4-add-a-source) lists what each one syncs and
how to scope it. Need one that is missing?
[Vote for the next source](https://github.com/dodo-labs-ai/apive/discussions/12).

## Limits

- The open-source edition runs for one person on one machine. It has no
  accounts or authentication and listens on `127.0.0.1` only, so do not expose
  it on a network. For a workspace your whole team shares, join the
  [Team Cloud Edition waitlist](https://github.com/dodo-labs-ai/apive/discussions/13).
- Search finds the passages that match a question; it does not reconcile two
  sources that disagree. Check the source before relying on a consequential
  claim.

## Documentation

- [Quickstart](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md): setup, models, plugins, sources, CLI,
  development from source
- [Upgrading to 0.4](https://github.com/dodo-labs-ai/apive/blob/main/docs/upgrading-to-0.4.md): Memory moved to Apive
  Cloud in 0.4; this explains how the Memories an earlier release kept are
  exported. Coming from MemForge, see
  [Moving from MemForge to Apive](https://github.com/dodo-labs-ai/apive/blob/main/docs/migrating-from-memforge.md)
- [Docs index](https://github.com/dodo-labs-ai/apive/blob/main/docs/README.md): quickstart, architecture, API and release guides
- [How Apive compares](https://github.com/dodo-labs-ai/apive/blob/main/docs/comparison.md): when to choose Apive and when
  another tool fits better
- [Contributing](https://github.com/dodo-labs-ai/apive/blob/main/CONTRIBUTING.md)

## License

Apache License 2.0. See [LICENSE](https://github.com/dodo-labs-ai/apive/blob/main/LICENSE).
