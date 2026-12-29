"""Credential resolution: explicit -> env -> config file -> OS store -> prompt.

Secrets never travel via argv: macOS `security` receives them on stdin,
Linux uses `secret-tool`, Windows tries `keyring` if installed, and a
0600 file is the documented fallback everywhere.
"""

from __future__ import annotations

import getpass
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

_KEYCHAIN_TIMEOUT = 10.0


def _macos_get(service: str, account: str) -> str | None:
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True,
            text=True,
            check=False,
            timeout=_KEYCHAIN_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.rstrip("\n")


def _macos_set(service: str, account: str, value: str) -> bool:
    try:
        # Secret on stdin (-w reads password securely path differs by version;
        # use stdin-capable invocation to avoid argv exposure).
        delete = subprocess.run(
            ["security", "delete-generic-password", "-s", service, "-a", account],
            capture_output=True,
            text=True,
            check=False,
            timeout=_KEYCHAIN_TIMEOUT,
        )
        _ = delete
        result = subprocess.run(
            ["security", "add-generic-password", "-U", "-s", service, "-a", account, "-w"],
            input=value,
            capture_output=True,
            text=True,
            check=False,
            timeout=_KEYCHAIN_TIMEOUT,
        )
        # Older macOS `security` does not accept -w without a value; fall back
        # to stdin-piped form explicitly.
        if result.returncode != 0:
            proc = subprocess.run(
                ["security", "add-generic-password", "-U", "-s", service, "-a", account],
                input=value,
                capture_output=True,
                text=True,
                check=False,
                timeout=_KEYCHAIN_TIMEOUT,
            )
            return proc.returncode == 0
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def _linux_get(service: str, account: str) -> str | None:
    try:
        result = subprocess.run(
            ["secret-tool", "lookup", "service", service, "account", account],
            capture_output=True,
            text=True,
            check=False,
            timeout=_KEYCHAIN_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.rstrip("\n")


def _linux_set(service: str, account: str, value: str) -> bool:
    try:
        result = subprocess.run(
            [
                "secret-tool",
                "store",
                "--label",
                f"{service}/{account}",
                "service",
                service,
                "account",
                account,
            ],
            input=value,
            capture_output=True,
            text=True,
            check=False,
            timeout=_KEYCHAIN_TIMEOUT,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def os_store_get(service: str, account: str) -> str | None:
    if sys.platform == "darwin":
        return _macos_get(service, account)
    if sys.platform.startswith("linux"):
        return _linux_get(service, account)
    if sys.platform == "win32":
        try:
            import keyring  # type: ignore[import-not-found]

            return keyring.get_password(service, account)  # type: ignore[no-any-return]
        except Exception:
            return None
    return None


def os_store_set(service: str, account: str, value: str) -> bool:
    if sys.platform == "darwin":
        return _macos_set(service, account, value)
    if sys.platform.startswith("linux"):
        return _linux_set(service, account, value)
    if sys.platform == "win32":
        try:
            import keyring  # type: ignore[import-not-found]

            keyring.set_password(service, account, value)
            return True
        except Exception:
            return False
    return False


SERVICE = "tdelegram"


def file_secret_path(base_dir: Path, account: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in account)
    if safe != account:
        # Sanitization is lossy ("a/b" and "a_b" collide); a short digest of
        # the original name keeps distinct accounts in distinct files.
        import hashlib

        safe = f"{safe}-{hashlib.sha256(account.encode('utf-8')).hexdigest()[:8]}"
    return base_dir / "secrets" / f"{safe}.secret"


def file_get(base_dir: Path, account: str) -> str | None:
    path = file_secret_path(base_dir, account)
    try:
        data = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return data.strip()


def file_set(base_dir: Path, account: str, value: str) -> None:
    """Write a secret fallback file owner-only from the moment it is created.

    The directory is made (and tightened) to 0700 and the file opened with
    0600 via os.open, tightened again with fchmod before any bytes land --
    including when the file already existed with looser permissions. A
    failure to enforce that raises rather than leaving a readable secret
    behind and reporting success.
    """
    path = file_secret_path(base_dir, account)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "wb") as handle:
        handle.write(value.encode("utf-8"))


PromptFn = Callable[[str, bool], str]


def default_prompt(prompt: str, secret: bool) -> str:
    try:
        if secret:
            return getpass.getpass(prompt)
        return input(prompt)
    except EOFError as exc:
        raise RuntimeError(f"Required secret prompt failed (EOF): {prompt}") from exc


def resolve_secret(
    *,
    account: str,
    env_name: str,
    explicit: str | None = None,
    base_dir: Path | None = None,
    prompt_text: str = "",
    secret: bool = True,
    allow_empty: bool = False,
    prompt_fn: PromptFn | None = None,
    save: bool = True,
    ephemeral: bool = False,
    legacy_account: str | None = None,
    legacy_base_dir: Path | None = None,
    allow_legacy: bool = False,
    legacy_hit: Callable[[str], None] | None = None,
) -> str:
    """Resolve one secret through the full precedence chain.

    `ephemeral` marks a single-use secret such as a login code: it is never
    read from or written to persistent storage. Storing one is worse than
    useless -- the saved value is reused on the next login, the user is never
    prompted, and the handshake retries an expired code until it times out.

    `legacy_account` names the pre-namespacing storage key for this secret.
    It is consulted only when `allow_legacy` (for the database key: only
    when the profile's database already exists) and only after the
    namespaced entry misses; `legacy_hit` is told the value so the caller
    can migrate it under the namespaced account once it has proved good.
    Explicit and environment values always win and never count as legacy.
    """
    if explicit is not None and (explicit != "" or allow_empty):
        return explicit
    env_value = os.environ.get(env_name)
    if env_value is not None and (env_value != "" or allow_empty):
        return env_value
    if not ephemeral:
        stored = os_store_get(SERVICE, account)
        if stored is not None and (stored != "" or allow_empty):
            return stored
        if base_dir is not None:
            file_value = file_get(base_dir, account)
            if file_value is not None and (file_value != "" or allow_empty):
                return file_value
        if allow_legacy and legacy_account:
            legacy_stored = os_store_get(SERVICE, legacy_account)
            if legacy_stored is not None and (legacy_stored != "" or allow_empty):
                if legacy_hit is not None:
                    legacy_hit(legacy_stored)
                return legacy_stored
            legacy_dir = legacy_base_dir if legacy_base_dir is not None else base_dir
            if legacy_dir is not None:
                legacy_file = file_get(legacy_dir, legacy_account)
                if legacy_file is not None and (legacy_file != "" or allow_empty):
                    if legacy_hit is not None:
                        legacy_hit(legacy_file)
                    return legacy_file
    if allow_empty and not sys.stdin.isatty():
        # Nothing can be asked for without a terminal, and blank is an allowed
        # answer for this secret, so blank is the answer. Prompting here can
        # only end in EOF -- which is what every containerised, cron-driven or
        # piped invocation used to hit on the unencrypted-database key.
        return ""
    fn = prompt_fn or default_prompt
    try:
        value = fn(prompt_text or f"{account}: ", secret).strip()
    except EOFError as exc:
        raise RuntimeError(f"Value for {account} is required.") from exc
    if not value and not allow_empty:
        raise RuntimeError(f"Value for {account} cannot be empty.")
    if save and value and not ephemeral:
        if not os_store_set(SERVICE, account, value) and base_dir is not None:
            try:
                file_set(base_dir, account, value)
            except OSError:
                pass
    return value
