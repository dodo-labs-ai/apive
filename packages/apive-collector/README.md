# Apive collector

The device CLI and Local Sync daemon for an existing Apive server, without the local server dependencies.
Install in its own environment with `uv tool install --python 3.12 apive-collector` once published.
Use `apive setup` to select the server. Both `apive` and `apive-collector` invoke the CLI.
For Jira or Teams browser sign-in, install `apive-collector[browser]` and Google Chrome.
Use the full `apive` distribution to run a local server.

Run `apive update --check` to preview the latest stable release on PyPI, then
`apive update` to install it. To match this device to the release its remote
server runs, use `apive upgrade`. Both commands preserve the browser extra.
