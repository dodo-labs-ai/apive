"""A secret remains recoverable by every process using the same installation."""

import json
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.fernet import Fernet

from apive.paths import resolve_paths
from apive.sources import secrets
from apive.sources.secrets import (
    SecretConfigurationError,
    _key_material,
    describe_secret_key_storage,
    encrypt_secret,
    decrypt_secret,
    web_key_storage,
)


@pytest.fixture
def paths(tmp_path, monkeypatch):
    for name in ("APIVE_SECRET_KEY", "APIVE_SECRET_KEY_FILE", "APIVE_SECRET_KEY_STORAGE", "APIVE_STORAGE_DB_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APIVE_HOME", str(tmp_path))
    return resolve_paths()


class Keyring:
    def __init__(self):
        self.items = {}
        self.saved = 0

    def set_password(self, service, username, password):
        self.items[service, username] = password
        self.saved += 1

    def get_password(self, service, username):
        return self.items.get((service, username))


def test_keyring_backend_survives_fresh_cli_environment(monkeypatch, paths):
    store = Keyring()
    monkeypatch.setattr(secrets, "_keyring", lambda _: store)
    assert web_key_storage() == "keyring"
    monkeypatch.setenv("APIVE_SECRET_KEY_STORAGE", web_key_storage())
    stored = encrypt_secret("token")
    descriptor = paths.secrets_dir / "key-backend.json"
    assert stat.S_IMODE(descriptor.stat().st_mode) == 0o600
    assert json.loads(descriptor.read_text()) == {
        "version": 1,
        "backend": "keyring",
        "keyring_account": secrets.keyring_account(paths.data_dir),
        "keyring_service": "apive-local-secrets",
        "key_file": None,
    }
    monkeypatch.delenv("APIVE_SECRET_KEY_STORAGE")
    assert decrypt_secret(stored) == "token"
    assert not paths.secret_key_path.exists()
    inspection = describe_secret_key_storage(paths.data_dir)
    assert inspection["backend"] == "keyring" and inspection["healthy"]
    assert next(iter(store.items.values())) not in str(inspection)
    store.items.clear()
    for create in (False, True):
        with pytest.raises(SecretConfigurationError, match="restore"):
            _key_material(allow_create=create)
    assert store.saved == 1
    assert not describe_secret_key_storage(paths.data_dir)["healthy"]


def test_keyring_creation_is_serialized_across_callers(paths, monkeypatch):
    monkeypatch.setenv("APIVE_SECRET_KEY_STORAGE", "keyring")
    store = Keyring()
    with ThreadPoolExecutor(max_workers=4) as threads:
        keys = list(threads.map(lambda _: _key_material(allow_create=True, keyring_store=store), range(10)))
    assert len(set(keys)) == store.saved == 1


def test_unavailable_keyring_fails_closed(paths, monkeypatch):
    monkeypatch.setenv("APIVE_SECRET_KEY_STORAGE", "keyring")

    class Missing:
        def get_password(self, *args):
            raise RuntimeError("unavailable")

    with pytest.raises(SecretConfigurationError, match="--key-storage file"):
        _key_material(allow_create=True, keyring_store=Missing())
    assert not paths.secret_key_path.exists()
    assert not (paths.secrets_dir / "key-backend.json").exists()


def test_existing_file_explicit_and_missing_keys(paths, monkeypatch):
    existing = paths.secret_key_path
    existing.parent.mkdir()
    key = Fernet.generate_key()
    existing.write_bytes(key)
    assert web_key_storage() == "file"
    assert _key_material(allow_create=True).encode() == key
    assert (paths.secrets_dir / "key-backend.json").is_file()
    monkeypatch.setenv("APIVE_SECRET_KEY_STORAGE", "keyring")
    with pytest.raises(SecretConfigurationError, match="mismatch"):
        encrypt_secret("pat")
    monkeypatch.setenv("APIVE_SECRET_KEY_STORAGE", "auto")
    monkeypatch.setenv("APIVE_SECRET_KEY_FILE", str(paths.root / "new"))
    with pytest.raises(SecretConfigurationError, match="mismatch"):
        encrypt_secret("pat")
    monkeypatch.delenv("APIVE_SECRET_KEY_FILE")
    existing.unlink()
    with pytest.raises(SecretConfigurationError, match="restore"):
        encrypt_secret("pat")
    assert not existing.exists()


def test_explicit_key_path_is_retained_without_environment(paths, monkeypatch):
    custom = paths.root / "keydir" / "custom"
    monkeypatch.setenv("APIVE_SECRET_KEY_FILE", str(custom))
    stored = encrypt_secret("secret")
    assert stat.S_IMODE(custom.stat().st_mode) == 0o600
    assert json.loads((paths.secrets_dir / "key-backend.json").read_text())["key_file"] == str(custom)
    monkeypatch.delenv("APIVE_SECRET_KEY_FILE")
    assert decrypt_secret(stored) == "secret"
    assert not paths.secret_key_path.exists()


@pytest.mark.parametrize(
    "table, column", [("sources", "config"), ("model_secrets", "ciphertext"), ("auth_sessions", "secret_encrypted")]
)
def test_missing_key_and_backend_with_encrypted_rows_never_creates_a_replacement(paths, table, column):
    paths.db_path.parent.mkdir()
    db = sqlite3.connect(paths.db_path)
    db.execute(f"CREATE TABLE {table} ({column} TEXT)")
    db.execute(f"INSERT INTO {table} VALUES (?)", ('{"pat_encrypted": "enc:v1:ciphertext"}',))
    db.commit()
    db.close()
    assert not describe_secret_key_storage()["healthy"]
    assert not paths.secrets_dir.exists()
    with pytest.raises(SecretConfigurationError, match="original key"):
        encrypt_secret("pat")
    assert not paths.secret_key_path.exists()


def test_corrupt_descriptor_fails_closed_and_env_key_still_takes_precedence(paths, monkeypatch):
    paths.secrets_dir.mkdir()
    (paths.secrets_dir / "key-backend.json").write_text("{invalid")
    with pytest.raises(SecretConfigurationError, match="metadata"):
        encrypt_secret("pat")
    monkeypatch.setenv("APIVE_SECRET_KEY", Fernet.generate_key().decode())
    assert decrypt_secret(encrypt_secret("hello")) == "hello"
    assert describe_secret_key_storage()["backend"] == "env"
    assert not paths.secret_key_path.exists()


def test_explicit_installations_keep_their_keys_isolated_across_concurrent_tasks(paths):
    from apive.sources.secrets import secret_storage
    import asyncio

    async def use_root(name):
        base = paths.root / name
        with secret_storage(base, str(base / "db" / "custom.db")):
            stored = await asyncio.to_thread(encrypt_secret, name)
            await asyncio.sleep(0)
            assert decrypt_secret(stored) == name
        return (base / "secrets/source-secrets.key").read_bytes()

    async def concurrently():
        return await asyncio.gather(use_root("one"), use_root("two"))

    first, second = asyncio.run(concurrently())
    assert first != second
    assert not paths.secrets_dir.exists()


def test_an_explicit_db_is_checked_for_secrets_even_when_not_under_the_data_root(paths):
    db = sqlite3.connect(paths.root / "custom.db")
    db.executescript(
        "CREATE TABLE auth_sessions(secret_encrypted TEXT); INSERT INTO auth_sessions VALUES('enc:v1:foo');"
    )
    db.close()
    with secrets.secret_storage(paths.root / "install", str(paths.root / "custom.db")):
        assert not describe_secret_key_storage()["healthy"]
        with pytest.raises(SecretConfigurationError, match="original key"):
            encrypt_secret("token")
    assert not (paths.root / "install/secrets/source-secrets.key").exists()


def test_backend_choice_matches_legacy_files_and_service_explicit_key_file(paths, monkeypatch):
    paths.secrets_dir.mkdir()
    paths.secret_key_path.write_bytes(Fernet.generate_key())
    assert web_key_storage() == "file"
    with pytest.raises(SecretConfigurationError, match="existing file"):
        web_key_storage("keyring")
    monkeypatch.setenv("APIVE_SECRET_KEY", Fernet.generate_key().decode())
    assert web_key_storage() == "env"
    assert web_key_storage(for_service=True) == "file"
