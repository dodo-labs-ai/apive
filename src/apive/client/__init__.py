"""The client side: what runs in an agent client or the CLI, not in the server.

The plugin runtime (``plugin_mcp_proxy``, ``hook_adapter``, ``plugin_config``,
``api_target``, ``capability_discovery``, ``repo_identity``,
``repository_context`` and ``workspace_bindings``) uses the standard library
alone and imports its siblings relatively, because
``scripts/sync_plugin_mcp_proxy.py`` copies each of these files into the agent
plugins and the ``apive-mcp`` package. ``tool_client`` is the CLI's HTTP client
for the read tools.
"""
