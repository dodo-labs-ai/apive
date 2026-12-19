"""The native Admin API is a same-host service (ADR 0015)."""

from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from apive.main import cli


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.1", "server.example.com"])
def test_native_api_rejects_non_loopback_hosts(monkeypatch, host):
    serve = Mock()
    monkeypatch.setattr("uvicorn.run", serve)
    monkeypatch.setattr("apive.server.admin_api.create_admin_app", Mock())
    result = CliRunner().invoke(cli, ["api", "--host", host])
    serve.assert_not_called()
    assert result.exit_code == 2
    assert "--host" in result.output


@pytest.mark.parametrize(
    "args, expected",
    [
        ([], "127.0.0.1"),
        (["--host", "localhost"], "127.0.0.1"),
        (["--host", "::1"], "::1"),
        (["--host", "127.0.0.1"], "127.0.0.1"),
    ],
)
def test_native_api_binds_loopback_on_the_requested_port(monkeypatch, args, expected):
    serve = Mock()
    app = Mock()
    monkeypatch.setattr("uvicorn.run", serve)
    monkeypatch.setattr("apive.server.admin_api.create_admin_app", app)
    result = CliRunner().invoke(cli, ["api", "--port", "8899", *args])
    assert result.exit_code == 0, result.output
    serve.assert_called_once_with(app.return_value, host=expected, port=8899, log_level="info")


def test_image_factory_loads_the_container_configuration(monkeypatch, tmp_path):
    from apive.main import create_container_app

    monkeypatch.setenv("APIVE_BASE_DIR", str(tmp_path))
    app = Mock()
    monkeypatch.setattr("apive.server.admin_api.create_admin_app", app)
    assert create_container_app() is app.return_value
    assert app.call_args.kwargs["config"].base_dir == tmp_path
