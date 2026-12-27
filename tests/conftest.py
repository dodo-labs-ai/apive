"""Setup shared by the whole test suite."""

import asyncio
import os
from pathlib import Path
import shutil

import pytest

# LiteLLM imports python-dotenv. A Compose .env in this checkout must not
# redirect fixtures to shared storage or change the test server's settings.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

# litellm loads its model table when it is first imported. A test module may
# import litellm before apive.llm, which selects the packaged copy for the
# product, so the suite selects it here as well.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")


@pytest.fixture(scope="session", autouse=True)
def migrated_database_template(tmp_path_factory):
    """Start each new test database from one migrated copy.

    Creating a database applies the whole migration history. The session does
    that once, and a test that opens a path holding no file starts from a copy
    of the result. A test that prepares its own file, such as an earlier schema
    to migrate, opens exactly the file it prepared. The template holds none of
    the objects the core retired, so a use the retired list's scan missed
    fails as a missing table or column (OSS ADR 0063). A test that applies
    migrations itself asks for the database as a release leaves it, with the
    retired objects still there (``database_as_released``): a migration is
    verified against the lock file, which holds them until they are dropped.
    """
    import sqlite3
    from contextlib import closing

    from apive.storage.database import CORE, Database
    from apive.storage.schema.retired import hide

    template = tmp_path_factory.mktemp("database-template") / "apive.db"

    async def build() -> None:
        database = Database(str(template))
        await database.connect()
        await database.close()

    asyncio.run(build())
    released = template.with_name("released.db")
    shutil.copyfile(template, released)
    with closing(sqlite3.connect(template)) as connection:
        hide(connection, [CORE])
    connect = Database.connect

    async def connect_from_template(self, *, run_migrations: bool = True) -> None:
        path = Path(self.db_path).expanduser()
        if run_migrations and not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(released if _AS_RELEASED else template, path)
        await connect(self, run_migrations=run_migrations)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Database, "connect", connect_from_template)
        yield


# The tests now running that asked for a database as a release leaves it.
_AS_RELEASED: list[str] = []


@pytest.fixture
def database_as_released(request):
    """New test databases keep the objects the core retired, as a release's own migrations leave them."""
    _AS_RELEASED.append(request.node.nodeid)
    yield
    _AS_RELEASED.remove(request.node.nodeid)


@pytest.fixture(autouse=True)
def own_device_files(tmp_path_factory, monkeypatch):
    """Keep each test's device identity and credential index out of the real home directory."""
    from apive.local_agent import device_credentials, device_identity

    directory = tmp_path_factory.mktemp("device")
    monkeypatch.setattr(device_identity, "device_identity_path", lambda: directory / "device.json")
    monkeypatch.setattr(device_credentials, "device_credentials_path", lambda: directory / "device-credentials.json")
    return directory


@pytest.fixture(autouse=True)
def no_unstored_model_checks():
    """Start each test with no check on record for a binding that is not stored.

    A process keeps those checks for as long as it runs; a test is a process
    start of its own.
    """
    from apive.llm import bindings

    bindings._unstored_checks.clear()
    yield
    bindings._unstored_checks.clear()


@pytest.fixture(scope="session", autouse=True)
def no_model_checks_at_server_start():
    """Keep a starting server from checking its models against a provider.

    A server checks its active model bindings once it is up, with real model
    requests. A test that starts a server makes none, unless it asks for the
    check with ``model_checks_at_server_start``. Yields the check a server
    runs outside the tests.
    """
    from apive.server import admin_api

    check_models = admin_api._validate_models_after_startup

    async def skip(_app) -> None:
        return None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(admin_api, "_validate_models_after_startup", skip)
        # Starting a test server must never contact PyPI or update the owner's cache.
        patch.setattr(admin_api, "refresh_if_stale", lambda package: 86_400)
        yield check_models


@pytest.fixture
def model_checks_at_server_start(monkeypatch, no_model_checks_at_server_start):
    """Let the server started by this test check its active model bindings."""
    from apive.server import admin_api

    monkeypatch.setattr(admin_api, "_validate_models_after_startup", no_model_checks_at_server_start)
