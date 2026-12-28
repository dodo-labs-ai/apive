"""Commands for the local user services and installation lifecycle."""

from __future__ import annotations

import json
import os
import webbrowser
from contextlib import contextmanager
from pathlib import Path

import click

from apive.release import installed_version
from apive.server.web_service import HOST, WebServiceManager
from apive.server.web_ui import WebAssetsUnavailableError, resolve_web_assets_dir
from apive.service.user_service import UserServiceError
from apive.storage.manifest import UpgradeError

_PORT = click.IntRange(1, 65535)
_KEY_STORAGE = click.Choice(["auto", "keyring", "file"])


@contextmanager
def _cli_errors():
    from apive.sources.secrets import SecretConfigurationError

    try:
        yield
    except (OSError, UpgradeError, UserServiceError, WebAssetsUnavailableError, SecretConfigurationError) as exc:
        raise click.ClickException(str(exc)) from exc


@contextmanager
def _web_storage(mode: str, safe_mode: bool):
    from apive.sources.secrets import KEY_STORAGE_ENV, web_key_storage

    previous = os.environ.get(KEY_STORAGE_ENV)
    if not safe_mode and (selected := web_key_storage(mode)) != "env":
        os.environ[KEY_STORAGE_ENV] = selected
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(KEY_STORAGE_ENV, None)
        else:
            os.environ[KEY_STORAGE_ENV] = previous


@click.group("web", invoke_without_command=True)
@click.option("--host", type=click.Choice([HOST, "localhost"]), default=HOST, show_default=True)
@click.option("--port", type=_PORT)
@click.option("--open/--no-open", "open_browser", default=False, help="Open the admin UI in a browser.")
@click.option("--safe-mode", is_flag=True, help="Allow read-only diagnostics and export.")
@click.option("--key-storage", type=_KEY_STORAGE, default="auto", show_default=True)
@click.pass_context
def web(ctx: click.Context, host: str, port: int | None, open_browser: bool, safe_mode: bool, key_storage: str):
    """Run the local admin UI and API or manage its login service."""
    if ctx.invoked_subcommand:
        return
    import uvicorn
    from apive.server.admin_api import create_admin_app

    config = ctx.obj["config"]
    port = port or config.server.admin_api_port
    url = f"http://{HOST}:{port}"
    with _cli_errors(), _web_storage(key_storage, safe_mode):
        assets = resolve_web_assets_dir()
        app = create_admin_app(config=config, serve_ui=True, ui_assets_dir=assets, safe_mode=safe_mode, owner_url=url)
        click.echo(f"Apive {installed_version()}\nAdmin UI & API: {url}\nData root: {config.base_dir}", err=True)
        if safe_mode:
            click.echo("Mode: safe-mode (read-only diagnostics and export)", err=True)
        if open_browser:
            webbrowser.open(url)
        uvicorn.run(app, host=HOST, port=port, workers=1)


@web.command("install")
@click.option("--port", type=_PORT)
@click.option("--key-storage", type=_KEY_STORAGE, default="auto", show_default=True)
@click.pass_context
def web_install(ctx: click.Context, port: int | None, key_storage: str):
    """Install and start the loopback web service."""
    from apive.main import _current_cli_executable

    config = ctx.obj["config"]
    with _cli_errors():
        result = WebServiceManager.current().install(
            executable=_current_cli_executable(),
            config=config,
            port=port or config.server.admin_api_port,
            key_storage=key_storage,
        )
        click.echo(json.dumps(result, indent=2))


@web.command("uninstall")
@click.option("--yes", is_flag=True, help="Remove the web service without prompting.")
def web_uninstall(yes: bool):
    """Stop the web service and remove its registration and settings."""
    if not yes:
        click.confirm("Remove the Apive web service?", abort=True)
    with _cli_errors():
        click.echo(json.dumps(WebServiceManager.current().uninstall(), indent=2))


@web.command("logs")
@click.option("--lines", type=click.IntRange(1), default=100, show_default=True)
@click.option("--follow", is_flag=True)
@click.pass_context
def web_logs(ctx: click.Context, lines: int, follow: bool):
    """Show native web service logs."""
    with _cli_errors():
        ctx.exit(WebServiceManager.current().logs(lines=lines, follow=follow))


def _service_command(action: str, help_text: str) -> None:
    @web.command(action, help=help_text)
    def run():
        with _cli_errors():
            manager = WebServiceManager.current()
            click.echo(json.dumps(getattr(manager, action)(), indent=2))


_service_command("status", "Show the web service status.")
_service_command("start", "Start the installed web service.")
_service_command("stop", "Stop the installed web service.")
_service_command("restart", "Restart the installed web service.")


def _show_removal_commands() -> None:
    from apive.local_agent.upgrade import UnknownInstallMethod, install_method
    from apive.main import _current_cli_executable

    try:
        method = install_method(Path(_current_cli_executable()))
    except (UnknownInstallMethod, click.ClickException):
        click.echo("Remove the executable with the package manager that installed it.")
    else:
        manager = "uv tool" if method.name == "uv" else method.name
        click.echo(f"Remove the executable with `{manager} uninstall {method.package}`.")
    click.echo(f"Recovery: uvx --python 3.12 --from 'apive=={installed_version()}' apive backup list")


@click.command("uninstall")
@click.option("--yes", is_flag=True, help="Unregister both services without prompting.")
@click.option("--clear-cache", is_flag=True, help="Also remove disposable cache files.")
@click.option("--purge-data", is_flag=True, help="Preview and remove Apive data, settings and credentials.")
@click.option("--confirm-purge-data", is_flag=True, help="Confirm --purge-data in scripts with --yes.")
@click.option("--keep-keyring", is_flag=True, help="Preserve all credentials in the OS keyring.")
@click.pass_context
def uninstall(
    ctx: click.Context, yes: bool, clear_cache: bool, purge_data: bool, confirm_purge_data: bool, keep_keyring: bool
):
    """Remove native registrations. Keep all data and credentials by default."""
    from apive.service.uninstall import remove_installation

    with _cli_errors():
        remove_installation(
            ctx.obj["config"],
            yes=yes,
            clear_cache=clear_cache,
            purge_data=purge_data,
            confirmed=confirm_purge_data,
            keep_keyring=keep_keyring,
        )
    _show_removal_commands()
