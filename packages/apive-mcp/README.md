# apive-mcp

The tools of [Apive](https://apive.dev) for any MCP client: search the
passages of your team's docs, tickets and chat, and read their sources. Against
Apive Cloud it adds the Memory tools: read a Memory's sources, and save what
you confirm. It is the MCP server the Codex and Claude Code plugins bundle,
packaged alone with no dependencies beyond Python, so it starts at once.

It talks to an Apive service over HTTP(S). Run one first, as the
[quickstart](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md) describes.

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

| Variable | Meaning |
| --- | --- |
| `APIVE_API_URL` | Origin of the Apive service, without an API path. Defaults to `http://127.0.0.1:8765`. |
| `APIVE_API_TOKEN` | Bearer token, when the service requires one. |
| `APIVE_EDITION` | `oss` or `cloud`; leave it unset to ask the service. |

The URL and its token come from one place: these variables when
`APIVE_API_URL` is set, otherwise the `[apive]` table of Codex's `config.toml`.

The Codex and Claude Code plugins add usage guidance at session start; this
server alone does not.

<!-- mcp-name: io.github.dodo-labs-ai/apive -->
