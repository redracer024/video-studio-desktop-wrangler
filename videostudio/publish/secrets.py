"""Credential storage for publishing accounts.

Preference order:

1. ``keyring`` (SecretStorage / KWallet / macOS Keychain) when installed;
2. ``secret-tool`` (libsecret) on Linux desktops;
3. a ``0600`` JSON file inside the app config directory, with an explicit warning.

Tokens never appear in log output, exports or the catalogue database: the database only
stores an opaque ``token_key`` that points at the credential store.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Protocol

from ..paths import config_dir

SERVICE_NAME = "video-studio"
SECRETS_FILE = "publish-credentials.json"


class CredentialError(RuntimeError):
    pass


class CredentialStore(Protocol):
    name: str

    def save(self, key: str, payload: dict[str, Any]) -> None: ...

    def load(self, key: str) -> dict[str, Any] | None: ...

    def delete(self, key: str) -> None: ...

    def describe(self) -> str: ...


class KeyringStore:
    """Backed by the ``keyring`` package, which uses the OS secret service."""

    name = "keyring"

    def __init__(self) -> None:
        import keyring  # imported lazily: optional dependency

        self._keyring = keyring

    def save(self, key: str, payload: dict[str, Any]) -> None:
        try:
            self._keyring.set_password(SERVICE_NAME, key, json.dumps(payload))
        except Exception as exc:  # noqa: BLE001 - backend specific failures
            raise CredentialError(f"Could not write to the system keyring: {exc}") from exc

    def load(self, key: str) -> dict[str, Any] | None:
        try:
            raw = self._keyring.get_password(SERVICE_NAME, key)
        except Exception as exc:  # noqa: BLE001
            raise CredentialError(f"Could not read from the system keyring: {exc}") from exc
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CredentialError(f"Stored credential for {key} is corrupt: {exc}") from exc
        return data if isinstance(data, dict) else None

    def delete(self, key: str) -> None:
        try:
            self._keyring.delete_password(SERVICE_NAME, key)
        except Exception:  # noqa: BLE001 - missing entries are fine
            pass

    def describe(self) -> str:
        return f"System keyring ({getattr(self._keyring, 'get_keyring', lambda: '')()})"


class SecretToolStore:
    """Linux fallback that talks to libsecret through ``secret-tool``."""

    name = "secret-tool"

    def __init__(self, binary: str) -> None:
        self._binary = binary

    def _run(self, args: list[str], *, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - fixed binary path from PATH
            [self._binary, *args],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def save(self, key: str, payload: dict[str, Any]) -> None:
        result = self._run(
            ["store", "--label", f"Video Studio {key}", "service", SERVICE_NAME, "account", key],
            stdin=json.dumps(payload),
        )
        if result.returncode != 0:
            raise CredentialError((result.stderr or "secret-tool store failed").strip()[:300])

    def load(self, key: str) -> dict[str, Any] | None:
        result = self._run(["lookup", "service", SERVICE_NAME, "account", key])
        if result.returncode != 0 or not result.stdout.strip():
            return None
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise CredentialError(f"Stored credential for {key} is corrupt: {exc}") from exc
        return data if isinstance(data, dict) else None

    def delete(self, key: str) -> None:
        self._run(["clear", "service", SERVICE_NAME, "account", key])

    def describe(self) -> str:
        return "libsecret (secret-tool)"


class FileStore:
    """Last-resort store: a single ``0600`` JSON file in the app config directory."""

    name = "file"

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (config_dir() / SECRETS_FILE)

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except (OSError, json.JSONDecodeError) as exc:
            raise CredentialError(f"Cannot read {self.path}: {exc}") from exc
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.chmod(temp, 0o600)
        temp.replace(self.path)
        os.chmod(self.path, 0o600)

    def save(self, key: str, payload: dict[str, Any]) -> None:
        data = self._read()
        data[key] = payload
        self._write(data)

    def load(self, key: str) -> dict[str, Any] | None:
        entry = self._read().get(key)
        return entry if isinstance(entry, dict) else None

    def delete(self, key: str) -> None:
        data = self._read()
        if key in data:
            del data[key]
            self._write(data)

    def describe(self) -> str:
        return f"Local file (mode 0600): {self.path}"


def _keyring_available() -> bool:
    try:
        import keyring  # noqa: F401
    except Exception:  # noqa: BLE001 - optional dependency
        return False
    try:
        from keyring.backends import fail

        backend = keyring.get_keyring()
        return not isinstance(backend, fail.Keyring)
    except Exception:  # noqa: BLE001
        return False


def default_store() -> CredentialStore:
    """Pick the most secure store this machine actually supports."""
    if _keyring_available():
        return KeyringStore()
    binary = shutil.which("secret-tool")
    if binary:
        return SecretToolStore(binary)
    return FileStore()


_STORE: CredentialStore | None = None


def store() -> CredentialStore:
    global _STORE
    if _STORE is None:
        _STORE = default_store()
    return _STORE


def set_store(replacement: CredentialStore | None) -> None:
    """Test hook: install a deterministic store."""
    global _STORE
    _STORE = replacement


def token_key(provider: str, channel_id: str) -> str:
    return f"{provider}:{channel_id}"


def redact(value: str | None, keep: int = 4) -> str:
    """Never log a token: show only a short suffix so support can distinguish them."""
    if not value:
        return "(none)"
    text = str(value)
    if len(text) <= keep:
        return "*" * len(text)
    return f"…{text[-keep:]}"
