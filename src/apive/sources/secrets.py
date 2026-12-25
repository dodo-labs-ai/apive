"""Encrypted source-configuration secrets.

Source configs live in SQLite and are returned to the admin UI. Secret fields
therefore use authenticated encryption before persistence and write-only
redaction before display.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, Protocol

from cryptography.fernet import Fernet, InvalidToken

from apive.paths import ApivePaths, resolve_paths
from apive.private_file import atomic_write, lock_exclusively

SECRET_KEY_ENV = "APIVE_SECRET_KEY"
SECRET_KEY_FILE_ENV = "APIVE_SECRET_KEY_FILE"
ENCRYPTED_PREFIX = "enc:v1:"
SOURCE_SECRET_FIELDS = ("pat",)
KEYRING_SERVICE = "apive-local-secrets"
KEY_STORAGE_ENV = "APIVE_SECRET_KEY_STORAGE"


_INSTALLATION: ContextVar[ApivePaths | None] = ContextVar("apive_secret_storage", default=None)


@contextmanager
def secret_storage(base_dir: Path, db_path: str) -> Iterator[None]:
    """Scope key resolution to this installation, including child tasks and worker threads."""
    paths = replace(resolve_paths(base_dir), db_path=Path(db_path).expanduser())
    token = _INSTALLATION.set(paths)
    try:
        yield
    finally:
        _INSTALLATION.reset(token)


def _paths(base_dir: Path | None = None) -> ApivePaths:
    current = _INSTALLATION.get()
    if current is not None and (base_dir is None or current.data_dir == Path(base_dir)):
        return current
    return resolve_paths(base_dir)


class SecretConfigurationError(RuntimeError):
    """Raised when source secrets cannot be encrypted or decrypted safely."""


def source_secret_fields(source_type: str, gene_registry: dict[str, Any]) -> tuple[str, ...]:
    """Return the secret fields declared by a source's gene schema."""
    gene_cls = gene_registry.get(source_type)
    if gene_cls is None:
        return SOURCE_SECRET_FIELDS

    from apive.models import ConfigFieldType

    return tuple(
        sorted({field.key for field in gene_cls.config_schema().fields if field.field_type == ConfigFieldType.SECRET})
    )


def prepare_source_config_for_storage(
    config: dict[str, Any],
    existing_config: dict[str, Any] | None = None,
    secret_fields: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Encrypt write-only source secrets before storing a source config."""
    prepared = dict(config)
    existing_config = existing_config or {}

    for field in _secret_fields(secret_fields):
        incoming_provided = field in prepared
        incoming = prepared.pop(field, None)
        encrypted_key = f"{field}_encrypted"
        configured_key = f"{field}_configured"
        hint_key = f"{field}_hint"

        if isinstance(incoming, str) and incoming.strip():
            secret = incoming.strip()
            existing_encrypted = existing_config.get(encrypted_key)
            if existing_encrypted and _encrypted_secret_matches(str(existing_encrypted), secret):
                prepared[encrypted_key] = existing_encrypted
                prepared[configured_key] = True
                prepared.pop(hint_key, None)
                continue
            prepared[encrypted_key] = encrypt_secret(secret)
            prepared[configured_key] = True
            prepared.pop(hint_key, None)
            continue

        if existing_config.get(encrypted_key):
            prepared[encrypted_key] = existing_config[encrypted_key]
            prepared[configured_key] = True
            prepared.pop(hint_key, None)
            continue

        legacy_plaintext = existing_config.get(field)
        if isinstance(legacy_plaintext, str) and legacy_plaintext.strip():
            secret = legacy_plaintext.strip()
            prepared[encrypted_key] = encrypt_secret(secret)
            prepared[configured_key] = True
            prepared.pop(hint_key, None)
            continue

        prepared.pop(encrypted_key, None)
        prepared.pop(hint_key, None)
        if incoming_provided or configured_key in existing_config:
            prepared[configured_key] = False
        else:
            prepared.pop(configured_key, None)

    return prepared


def decrypt_source_config_for_runtime(
    config: dict[str, Any],
    secret_fields: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Return a runtime-only config with encrypted secrets decrypted."""
    runtime_config = dict(config)

    for field in _secret_fields(secret_fields):
        encrypted_key = f"{field}_encrypted"
        configured_key = f"{field}_configured"
        hint_key = f"{field}_hint"
        encrypted = runtime_config.pop(encrypted_key, None)
        runtime_config.pop(configured_key, None)
        runtime_config.pop(hint_key, None)
        if encrypted:
            runtime_config[field] = decrypt_secret(str(encrypted))

    return runtime_config


def redact_source_config(
    config: dict[str, Any],
    secret_fields: Iterable[str] | None = None,
    validate_encryption: bool = False,
) -> dict[str, Any]:
    """Return a source config safe for API responses."""
    redacted = dict(config)

    for field in _secret_fields(secret_fields):
        encrypted_key = f"{field}_encrypted"
        configured_key = f"{field}_configured"
        hint_key = f"{field}_hint"
        decrypt_failed_key = f"{field}_decrypt_failed"
        encrypted = redacted.get(encrypted_key)
        has_secret = bool(encrypted or redacted.get(field))
        redacted.pop(field, None)
        redacted.pop(encrypted_key, None)
        redacted.pop(hint_key, None)
        redacted.pop(decrypt_failed_key, None)
        if encrypted and validate_encryption:
            try:
                decrypt_secret(str(encrypted))
            except SecretConfigurationError:
                redacted[configured_key] = False
                redacted[decrypt_failed_key] = True
                continue
        configured = bool(redacted.get(configured_key) or has_secret)
        if configured or configured_key in redacted:
            redacted[configured_key] = configured

    return redacted


def encrypt_secret(secret: str) -> str:
    token = _fernet(allow_create=True).encrypt(secret.encode("utf-8")).decode("ascii")
    return f"{ENCRYPTED_PREFIX}{token}"


def decrypt_secret(encrypted: str) -> str:
    token = encrypted
    if token.startswith(ENCRYPTED_PREFIX):
        token = token[len(ENCRYPTED_PREFIX) :]
    try:
        return _fernet(allow_create=False).decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise SecretConfigurationError("Source secret could not be decrypted with the configured key") from exc


def _encrypted_secret_matches(encrypted: str, secret: str) -> bool:
    try:
        return decrypt_secret(encrypted) == secret
    except SecretConfigurationError:
        return False


def _secret_fields(secret_fields: Iterable[str] | None) -> tuple[str, ...]:
    return tuple(secret_fields) if secret_fields is not None else SOURCE_SECRET_FIELDS


def _fernet(*, allow_create: bool) -> Fernet:
    return Fernet(_key_material(allow_create=allow_create).encode("ascii"))


class SecretStore(Protocol):
    def get_password(self, service: str, username: str) -> str | None: ...

    def set_password(self, service: str, username: str, password: str) -> None: ...


def keyring_account(data_dir: Path) -> str:
    return hashlib.sha256(str(data_dir.resolve()).encode()).hexdigest()


@dataclass(frozen=True)
class _Backend:
    name: str
    location: str
    recorded: bool = False

    @classmethod
    def resolve(
        cls, paths: ApivePaths, *, default: str = "file", requested: str = "auto", for_service: bool = False
    ) -> _Backend:
        if not for_service and os.getenv(SECRET_KEY_ENV, "").strip():
            return cls("env", SECRET_KEY_ENV)
        configured = requested if requested != "auto" else os.getenv(KEY_STORAGE_ENV, "").strip() or "auto"
        if configured not in {"auto", "file", "keyring"}:
            raise SecretConfigurationError(f"Set {KEY_STORAGE_ENV} to auto, file or keyring.")
        explicit = bool(os.getenv(SECRET_KEY_FILE_ENV, "").strip())
        if explicit:
            if configured == "keyring":
                raise SecretConfigurationError(f"Key backend mismatch. Unset {SECRET_KEY_FILE_ENV} to use a keyring.")
            configured = "file"
        descriptor = paths.secrets_dir / "key-backend.json"
        account = keyring_account(paths.data_dir)
        try:
            data = json.loads(descriptor.read_text(encoding="utf-8"))
        except FileNotFoundError:
            name = configured if configured != "auto" else default
            if paths.secret_key_path.is_file():
                if configured == "keyring":
                    raise SecretConfigurationError(
                        f"An existing file key is configured. Set {KEY_STORAGE_ENV}=file to reuse it."
                    )
                name = "file"
            return cls(name, str(paths.secret_key_path) if name == "file" else account)
        except (ValueError, OSError) as exc:
            raise SecretConfigurationError(f"Could not read {descriptor}. Restore the backend metadata.") from exc
        if (
            not isinstance(data, dict)
            or data.get("version") != 1
            or data.get("backend") not in ("file", "keyring")
            or data.get("keyring_service") != KEYRING_SERVICE
            or data.get("keyring_account") != account
        ):
            raise SecretConfigurationError(f"Invalid key backend in {descriptor}. Restore the original metadata.")
        name = data["backend"]
        location = data.get("key_file") or str(paths.secrets_dir / "source-secrets.key")
        if name == "file" and (not isinstance(location, str) or not Path(location).is_absolute()):
            raise SecretConfigurationError(f"Invalid key file in {descriptor}. Restore the original metadata.")
        if configured not in ("auto", name) or (
            explicit and (name != "file" or location != str(paths.secret_key_path))
        ):
            raise SecretConfigurationError(
                f"Key backend mismatch. This installation uses {name}. Remove conflicting "
                f"{KEY_STORAGE_ENV} or {SECRET_KEY_FILE_ENV} settings."
            )
        return cls(name, location if name == "file" else account, recorded=True)

    def record(self, paths: ApivePaths) -> None:
        metadata = {
            "version": 1,
            "backend": self.name,
            "keyring_service": KEYRING_SERVICE,
            "keyring_account": keyring_account(paths.data_dir),
            "key_file": self.location if self.name == "file" else None,
        }
        atomic_write(paths.secrets_dir / "key-backend.json", (json.dumps(metadata) + "\n").encode())

    def read(self, store: SecretStore | None) -> str | None:
        if self.name == "env":
            value = os.environ[SECRET_KEY_ENV].strip()
        elif self.name == "file":
            try:
                value = Path(self.location).read_text(encoding="ascii").strip()
            except FileNotFoundError:
                return None
            except (ValueError, OSError) as exc:
                raise SecretConfigurationError(f"Could not read the key file at {self.location}.") from exc
        else:
            try:
                value = _keyring(store).get_password(KEYRING_SERVICE, self.location)
            except Exception as exc:
                raise self.keyring_error() from exc
            if value is None:
                return None
        try:
            Fernet(value.encode("ascii"))
        except (TypeError, ValueError) as exc:
            raise SecretConfigurationError(
                f"{self.location} must contain a 32-byte url-safe base64 Fernet key"
            ) from exc
        return value

    def keyring_error(self) -> SecretConfigurationError:
        help_text = (
            "Unlock the original keyring."
            if self.recorded
            else ("Unlock the keyring or use --key-storage file or APIVE_SECRET_KEY_STORAGE=file.")
        )
        return SecretConfigurationError(f"The operating-system keyring is unavailable. {help_text}")

    def create(self, store: SecretStore | None) -> str:
        key = Fernet.generate_key().decode("ascii")
        if self.name == "file":
            path = Path(self.location)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(key + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        else:
            try:
                backend = _keyring(store)
                backend.set_password(KEYRING_SERVICE, self.location, key)
                if backend.get_password(KEYRING_SERVICE, self.location) != key:
                    raise self.keyring_error()
            except Exception as exc:
                raise self.keyring_error() from exc
        return key


def _keyring(store: SecretStore | None) -> SecretStore:
    if store is not None:
        return store
    import keyring

    return keyring


def _has_ciphertext(path: Path) -> bool:
    """A lost descriptor and key must not strand an existing encrypted installation."""
    if not path.exists():
        return False
    try:
        uri = f"{path.resolve().as_uri()}?mode=ro"
        if not Path(f"{path}-wal").exists():
            uri += "&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            for name, query in (
                ("model_secrets", "SELECT 1 FROM model_secrets LIMIT 1"),
                ("auth_sessions", "SELECT 1 FROM auth_sessions LIMIT 1"),
                ("sources", "SELECT 1 FROM sources WHERE instr(config, 'enc:v1:') > 0 LIMIT 1"),
            ):
                if name in tables and db.execute(query).fetchone():
                    return True
    except sqlite3.Error as exc:
        raise SecretConfigurationError(f"Cannot verify existing secrets at {path}. Run apive doctor.") from exc
    return False


def web_key_storage(mode: str = "auto", *, for_service: bool = False) -> str:
    """The service cannot inherit a master key supplied by a caller's shell."""
    return _Backend.resolve(_paths(), default="keyring", requested=mode, for_service=for_service).name


def _key_material(*, allow_create: bool, keyring_store: SecretStore | None = None) -> str:
    paths = _paths()
    backend = _Backend.resolve(paths)
    if not allow_create or backend.recorded or backend.name == "env":
        if value := backend.read(keyring_store):
            return value
        raise SecretConfigurationError(
            f"Source secret key is missing; restore the key file or re-enter stored source PATs: {backend.location}"
        )

    fd = None
    try:
        paths.secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not paths.secrets_dir.is_symlink():
            paths.secrets_dir.chmod(0o700)
        fd = os.open(paths.secrets_dir / ".key-backend.lock", os.O_RDWR | os.O_CREAT, 0o600)
        lock_exclusively(fd)
        backend = _Backend.resolve(paths)
        key = backend.read(keyring_store)
        if key is None:
            if backend.recorded or _has_ciphertext(paths.db_path):
                raise SecretConfigurationError("Encrypted data needs its original key. Restore the missing key.")
            key = backend.create(keyring_store)
        if not backend.recorded:
            backend.record(paths)
        return key
    except OSError as exc:
        raise SecretConfigurationError("Cannot initialize secret storage. Check permissions and retry.") from exc
    finally:
        if fd is not None:
            os.close(fd)


def describe_secret_key_storage(
    base_dir: Path | None = None, *, keyring_store: SecretStore | None = None
) -> dict[str, Any]:
    """Inspect key availability without creating keys, descriptors or directories."""
    paths = _paths(base_dir)
    backend = None
    try:
        backend = _Backend.resolve(paths)
        present = bool(backend.read(keyring_store))
        healthy = present or (not backend.recorded and not _has_ciphertext(paths.db_path))
        error = None if healthy else "Restore the original secret key."
    except SecretConfigurationError as exc:
        present = healthy = False
        error = str(exc)
    return {
        "backend": backend.name if backend else None,
        "location": backend.location if backend else str(paths.secrets_dir),
        "key_present": present,
        "healthy": healthy,
        "error": error,
    }
