# Apive collector

The device CLI and Local Sync daemon for an existing Apive server, without the local server dependencies.
Install in its own environment with `uv tool install --python 3.12 apive-collector`
or `pipx install --python python3.12 apive-collector`.
Use `apive setup` to select the server. Both `apive` and `apive-collector` invoke the CLI.
Use the full `apive` distribution to run a local server.

Starting with 0.7.0, run `apive update --check` to preview the latest stable
release on PyPI, then `apive update` to install it. For 0.6.0, follow the
[manual upgrade steps](https://github.com/dodo-labs-ai/apive/blob/main/docs/quickstart.md#upgrading-from-060-manually).
To match the remote server's version, use `apive upgrade`. Both commands
preserve the browser extra.

For Jira or Teams browser sign-in, upgrade to 0.8.0 or later first using
the steps above. Install Google Chrome on the sign-in computer, then run
`apive browser enable`. Check the result with `apive browser status`.
If you change `APIVE_CHROME_PATH`, re-register an installed daemon with
`apive daemon install` or `apive setup`. Restarting alone keeps the old
environment.
