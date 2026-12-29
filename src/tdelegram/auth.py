"""Authorization state machine with injectable credentials.

Covers all eleven TDLib authorization states. Secrets are never read
inline: they come from a CredentialProvider, so the machine is
testable without a console and every prompt is EOFError-guarded at the
provider boundary.
"""

from __future__ import annotations

import base64
import platform
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from tdelegram.errors import FloodWait, TelegramError, TelegramTimeoutError, from_td_error


class CredentialProvider(Protocol):
    def get_api_id(self) -> int: ...
    def get_api_hash(self) -> str: ...
    def get_database_key(self) -> str: ...
    def get_phone(self) -> str: ...
    def get_code(self) -> str: ...
    def get_password(self) -> str: ...
    def get_email(self) -> str: ...
    def get_email_code(self) -> str: ...


class SecretUnavailable(RuntimeError):
    """A secret was needed but could not be resolved without asking a human."""


def _refuse_to_prompt(prompt: str, secret: bool) -> str:
    raise SecretUnavailable(prompt.strip() or "a secret is required")


# Stored secrets belonging to one account/profile, namespaced by canonical
# profile directory so two profiles sharing this machine cannot inherit or
# overwrite each other's phone, login email or database key. Application
# credentials (api_id, api_hash) identify the app, not the account, and stay
# shared.
PER_PROFILE_ACCOUNTS = frozenset({"phone", "email", "database_key"})


def _profile_namespace(profile_dir: Path) -> str:
    import hashlib

    canonical = str(profile_dir.expanduser().resolve())
    return f"profile-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]}"


class ConsoleCredentialProvider:
    """Resolves secrets via env, OS store, file, and finally a console prompt.

    Pass `prompt_fn` to change the last step. `NonInteractiveCredentialProvider`
    uses that to read stored secrets without ever blocking on stdin.

    `profile_dir` namespaces the per-profile accounts (see
    PER_PROFILE_ACCOUNTS) and is where their file-fallback secrets live;
    without it, storage is the legacy shared layout. `database_directory`
    lets the database key fall back to its legacy shared entry only when
    this profile's database already exists on disk.
    """

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        prompt_fn: Callable[[str, bool], str] | None = None,
        profile_dir: Path | None = None,
        database_directory: str | Path | None = None,
    ) -> None:
        from tdelegram import credentials as creds

        self._creds = creds
        self._base_dir = base_dir
        self._prompt_fn = prompt_fn
        self._profile_dir = profile_dir
        self._database_directory = database_directory
        self._legacy_database_key: str | None = None

    def _namespace(self) -> str:
        return _profile_namespace(self._profile_dir) if self._profile_dir else ""

    def _database_exists(self) -> bool:
        if not self._database_directory:
            return False
        path = Path(self._database_directory)
        try:
            # Metadata such as .DS_Store does not establish a legacy login.
            return any(
                (path / name).is_file()
                for name in ("td.binlog", "db.sqlite", "td_test.binlog", "db_test.sqlite")
            )
        except OSError:
            return False

    def _remember_legacy_key(self, value: str) -> None:
        self._legacy_database_key = value

    def migrate_legacy_credentials(self) -> None:
        """Save a legacy-read database key under this profile's namespace.

        Called by the auth machine once authorization has succeeded with
        that key, so the migration only ever happens for a key TDLib has
        actually accepted. Best-effort: failing to save must not fail a
        login that already worked.
        """
        if self._legacy_database_key is None or not self._namespace():
            return
        account = f"{self._namespace()}:database_key"
        value = self._legacy_database_key
        self._legacy_database_key = None
        try:
            if not self._creds.os_store_set(self._creds.SERVICE, account, value):
                self._creds.file_set(self._profile_dir or self._base_dir, account, value)  # type: ignore[arg-type]
        except OSError:
            pass

    def _resolve(
        self,
        account: str,
        env: str,
        prompt: str,
        *,
        secret: bool,
        allow_empty: bool = False,
        ephemeral: bool = False,
        save: bool = True,
    ) -> str:
        namespace = self._namespace()
        if namespace and account in PER_PROFILE_ACCOUNTS:
            storage_account = f"{namespace}:{account}"
            storage_base = self._profile_dir
        else:
            storage_account = account
            storage_base = self._base_dir
        legacy_kwargs: dict[str, Any] = {}
        if account == "database_key" and namespace:
            legacy_kwargs = {
                "legacy_account": "database_key",
                "legacy_base_dir": self._base_dir,
                "allow_legacy": self._database_exists(),
                "legacy_hit": self._remember_legacy_key,
            }
        return self._creds.resolve_secret(
            account=storage_account,
            env_name=env,
            base_dir=storage_base,
            prompt_text=prompt,
            secret=secret,
            allow_empty=allow_empty,
            prompt_fn=self._prompt_fn,
            ephemeral=ephemeral,
            save=save,
            **legacy_kwargs,
        )

    def get_api_id(self) -> int:
        raw = self._resolve("api_id", "TELEGRAM_API_ID", "Telegram API ID: ", secret=False)
        try:
            return int(raw)
        except ValueError as exc:
            raise RuntimeError("TELEGRAM_API_ID must be an integer.") from exc

    def get_api_hash(self) -> str:
        value = self._resolve("api_hash", "TELEGRAM_API_HASH", "Telegram API hash: ", secret=True)
        if not value:
            raise RuntimeError("Telegram API hash cannot be empty.")
        return value

    def get_database_key(self) -> str:
        return self._resolve(
            "database_key",
            "TELEGRAM_DB_KEY",
            "Local TDLib database key (blank for unencrypted): ",
            secret=True,
            allow_empty=True,
        )

    def get_phone(self) -> str:
        value = self._resolve(
            "phone",
            "TELEGRAM_PHONE",
            "Telegram phone number, including country code: ",
            secret=False,
        )
        if not value:
            raise RuntimeError("Telegram phone number cannot be empty.")
        return value

    def get_code(self) -> str:
        value = self._resolve(
            "code",
            "TELEGRAM_CODE",
            "Telegram verification code: ",
            secret=False,
            ephemeral=True,
        )
        if not value:
            raise RuntimeError("Telegram verification code cannot be empty.")
        return value

    def get_password(self) -> str:
        """The 2FA password: read if supplied, never saved.

        It is needed once per login and never again, since the session outlives
        it. Saving it left the second factor in the keychain -- or, wherever
        there is no keychain, as in a container, in a plain file beside the
        session it was meant to protect.
        """
        return self._resolve(
            "password", "TELEGRAM_PASSWORD", "Telegram 2FA password: ", secret=True, ephemeral=True
        )

    def get_email(self) -> str:
        return self._resolve(
            "email", "TELEGRAM_EMAIL", "Telegram login email address: ", secret=False
        )

    def get_email_code(self) -> str:
        return self._resolve(
            "email_code",
            "TELEGRAM_EMAIL_CODE",
            "Telegram email verification code: ",
            secret=False,
            ephemeral=True,
        )


class NonInteractiveCredentialProvider(ConsoleCredentialProvider):
    """Reads stored secrets, but raises SecretUnavailable instead of prompting.

    Lets a caller drive the handshake as far as stored credentials allow and
    then report where it stopped, rather than blocking on stdin.
    """

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        profile_dir: Path | None = None,
        database_directory: str | Path | None = None,
    ) -> None:
        super().__init__(
            base_dir,
            prompt_fn=_refuse_to_prompt,
            profile_dir=profile_dir,
            database_directory=database_directory,
        )

    def _resolve(
        self,
        account: str,
        env: str,
        prompt: str,
        *,
        secret: bool,
        allow_empty: bool = False,
        ephemeral: bool = False,
        save: bool = True,
    ) -> str:
        try:
            return super()._resolve(
                account,
                env,
                prompt,
                secret=secret,
                allow_empty=allow_empty,
                ephemeral=ephemeral,
                save=save,
            )
        except SecretUnavailable:
            # An optional secret nobody can be asked for is simply blank. An
            # unencrypted database has no key, and refusing here made a
            # perfectly usable session look unauthorized -- and blamed the
            # wrong credential, because the caller could only guess from the
            # state which requirement had failed.
            if allow_empty:
                return ""
            raise


# States the handshake can clear using only already-stored secrets. Anything
# else (a login code, a 2FA password) needs a human, so reporting stops there.
UNATTENDED_STATES = frozenset({"authorizationStateWaitTdlibParameters"})

# Submissions of one answer to one state before the mapped error surfaces.
_MAX_AUTH_ATTEMPTS = 3


def current_state(
    client: Any,
    provider: CredentialProvider,
    *,
    database_directory: str = "",
    files_directory: str = "",
    use_test_dc: bool = False,
) -> dict[str, Any]:
    """Report the authorization state without prompting for anything.

    TDLib parameters live on the client instance, so a fresh process always
    starts at `authorizationStateWaitTdlibParameters` no matter how complete
    the saved session is. Answering "am I logged in?" therefore means clearing
    the steps that stored secrets can clear, then reporting what is left.
    """
    initial = client.send_request({"@type": "getAuthorizationState"})
    state = str(initial.get("@type", "")) if isinstance(initial, dict) else ""
    seen: set[str] = set()
    blocked_on = ""
    failure: str | None = None
    if isinstance(initial, dict) and state == "error":
        failure = str(from_td_error(initial, "getAuthorizationState"))
    while state in UNATTENDED_STATES and state not in seen:
        seen.add(state)
        try:
            request = response_for_state(
                state,
                {},
                provider,
                database_directory=database_directory,
                files_directory=files_directory,
                use_test_dc=use_test_dc,
            )
        except SecretUnavailable as exc:
            blocked_on = str(exc).strip().rstrip(":").strip()
            break
        except RuntimeError as exc:
            failure = str(exc)
            break
        if request is None:
            break
        result = client.send_request(request)
        if isinstance(result, dict) and result.get("@type") == "error":
            # Surface the real reason (a rejected database key, bad API
            # credentials) instead of guessing from the unchanged state,
            # which used to blame whichever credential the state names first.
            failure = str(from_td_error(result, str(request.get("@type", ""))))
            break
        polled = client.send_request({"@type": "getAuthorizationState"})
        state = str(polled.get("@type", "")) if isinstance(polled, dict) else ""
        if isinstance(polled, dict) and state == "error":
            failure = str(from_td_error(polled, "getAuthorizationState"))
            break
    authorized = state == "authorizationStateReady"
    if authorized:
        migrate = getattr(provider, "migrate_legacy_credentials", None)
        if callable(migrate):
            migrate()
    report: dict[str, Any] = {
        "@type": state,
        "authorized": authorized,
        # Prefer the secret that actually failed to resolve, then the error
        # TDLib actually gave. Inferring from the state alone reports
        # whatever that state needs first, which is not necessarily what
        # is missing.
        "needs": blocked_on or failure or _needed_for(state),
    }
    if failure:
        report["error"] = failure
    return report


def _needed_for(state: str) -> str | None:
    """What a human would have to supply to move past this state."""
    return {
        "authorizationStateReady": None,
        "authorizationStateWaitTdlibParameters": "api_id and api_hash",
        "authorizationStateWaitPhoneNumber": "a phone number",
        "authorizationStateWaitCode": "the login code",
        "authorizationStateWaitPassword": "the 2FA password",
        "authorizationStateWaitEmailAddress": "a login email address",
        "authorizationStateWaitEmailCode": "the email login code",
        "authorizationStateWaitRegistration": "account registration",
    }.get(state, "an unknown step")


def tdlib_parameters(
    *,
    api_id: int,
    api_hash: str,
    database_directory: str,
    files_directory: str,
    database_encryption_key: str = "",
    use_test_dc: bool = False,
    application_version: str | None = None,
) -> dict[str, Any]:
    if application_version is None:
        # Report the installed release, not a copy that drifts behind it.
        from tdelegram import __version__

        application_version = __version__
    return {
        "@type": "setTdlibParameters",
        "use_test_dc": use_test_dc,
        "database_directory": database_directory,
        "files_directory": files_directory,
        "use_file_database": True,
        "use_chat_info_database": True,
        "use_message_database": True,
        "use_secret_chats": True,
        "api_id": api_id,
        "api_hash": api_hash,
        "system_language_code": "en",
        "device_model": "tdelegram",
        "system_version": platform.release(),
        "application_version": application_version,
        "database_encryption_key": database_encryption_key,
    }


def response_for_state(
    state: str,
    state_data: dict[str, Any],
    provider: CredentialProvider,
    *,
    database_directory: str,
    files_directory: str,
    use_test_dc: bool = False,
) -> dict[str, Any] | None:
    """Build the TDLib request for an authorization state, or None if terminal."""
    if state == "authorizationStateWaitTdlibParameters":
        key = provider.get_database_key()
        return tdlib_parameters(
            api_id=provider.get_api_id(),
            api_hash=provider.get_api_hash(),
            database_directory=database_directory,
            files_directory=files_directory,
            database_encryption_key=base64.b64encode(key.encode("utf-8")).decode("ascii")
            if key
            else "",
            use_test_dc=use_test_dc,
        )
    if state == "authorizationStateWaitPhoneNumber":
        return {
            "@type": "setAuthenticationPhoneNumber",
            "phone_number": provider.get_phone(),
            "settings": {
                "@type": "phoneNumberAuthenticationSettings",
                "allow_flash_call": False,
                "allow_missed_call": False,
                "is_current_phone_number": False,
                "allow_sms_retriever_api": False,
                "authentication_tokens": [],
            },
        }
    if state == "authorizationStateWaitCode":
        return {"@type": "checkAuthenticationCode", "code": provider.get_code()}
    if state == "authorizationStateWaitPassword":
        return {"@type": "checkAuthenticationPassword", "password": provider.get_password()}
    if state == "authorizationStateWaitEmailAddress":
        return {"@type": "setAuthenticationEmailAddress", "email_address": provider.get_email()}
    if state == "authorizationStateWaitEmailCode":
        return {
            "@type": "checkAuthenticationEmailCode",
            "code": {"@type": "emailAddressAuthenticationCode", "code": provider.get_email_code()},
        }
    if state == "authorizationStateWaitOtherDeviceConfirmation":
        link = state_data.get("link", "")
        raise RuntimeError(
            "TDLib requested QR/device confirmation. Confirm it in Telegram."
            + (f" Link: {link}" if link else "")
        )
    if state == "authorizationStateWaitRegistration":
        raise RuntimeError("This Telegram account is not registered yet.")
    if state == "authorizationStateWaitPremiumPurchase":
        raise RuntimeError("Telegram requires a Premium purchase before this login can continue.")
    if state == "authorizationStateReady":
        return None
    if state in {
        "authorizationStateLoggingOut",
        "authorizationStateClosing",
        "authorizationStateClosed",
    }:
        raise RuntimeError(f"Telegram authorization ended in {state}.")
    raise RuntimeError(f"Unknown authorization state: {state}")


def run_auth(
    client: Any,
    provider: CredentialProvider,
    *,
    timeout: float = 300.0,
    database_directory: str = "",
    files_directory: str = "",
    use_test_dc: bool = False,
) -> dict[str, Any]:
    """Drive the auth state machine to `authorizationStateReady`.

    A recoverable input error (a mistyped login code or password) retries
    the same state at once -- re-prompting without waiting for another
    update TDLib may never re-send -- but only a bounded number of times
    per state, so a rejected stored value is not resubmitted forever.
    Initialization failures (`setTdlibParameters`, FloodWait) surface
    immediately: retrying them is what turned a wrong database key into a
    misleading "needs api_id and api_hash" or a bare timeout. Bounded by
    an overall timeout, chained from the last error seen.
    """
    import time

    deadline = time.monotonic() + timeout
    last_state: str | None = None
    attempts: dict[tuple[str, str], int] = {}
    last_error: TelegramError | None = None

    def _succeeded() -> bool:
        migrate = getattr(provider, "migrate_legacy_credentials", None)
        if callable(migrate):
            migrate()
        return True

    def advance(state_data: dict[str, Any]) -> bool:
        """Answer one authorization state. True when the machine is done."""
        nonlocal last_state, last_error
        state = str(state_data.get("@type", ""))
        if state == "authorizationStateReady":
            return _succeeded()
        if state == last_state:
            return False
        request = response_for_state(
            state,
            state_data,
            provider,
            database_directory=database_directory,
            files_directory=files_directory,
            use_test_dc=use_test_dc,
        )
        if request is None:
            return _succeeded()
        method = str(request.get("@type", ""))
        result = client.send_request(request)
        if isinstance(result, dict) and result.get("@type") == "error":
            err = from_td_error(result, method)
            last_error = err
            if method == "setTdlibParameters" or isinstance(err, FloodWait):
                raise err
            key = (state, method)
            attempts[key] = attempts.get(key, 0) + 1
            if attempts[key] >= _MAX_AUTH_ATTEMPTS:
                raise err
            # Stay in this state and answer it again right away: a fresh
            # prompt for a mistyped code, not a wait for an update that
            # may never come. The attempt bound above is what stops a
            # rejected stored value from being resubmitted indefinitely.
            last_state = None
            return advance(state_data)
        last_state = state
        return False

    # td_create_client_id only reserves an id: the TDLib instance stays
    # dormant and emits no updates until it receives its first request.
    # Asking for the current state both wakes it and seeds the machine,
    # so this must happen before the update loop or it waits forever.
    bootstrap = client.send_request({"@type": "getAuthorizationState"})
    if isinstance(bootstrap, dict):
        btype = str(bootstrap.get("@type", ""))
        if btype == "error":
            raise from_td_error(bootstrap, "getAuthorizationState")
        if btype.startswith("authorizationState"):
            if advance(bootstrap):
                return {"@type": "ok"}

    while True:
        if time.monotonic() > deadline:
            raise TelegramTimeoutError(
                "Timed out during Telegram authentication."
            ) from last_error
        event = client.next_update(timeout=1.0)
        if event is None:
            continue
        etype = event.get("@type")
        if etype == "error":
            # Do not abort the whole login on one mistyped code; stay in
            # the current state so the next update re-prompts. Remembered,
            # so a timeout here says what actually went wrong.
            last_error = from_td_error(event, "")
            last_state = None
            continue
        if etype != "updateAuthorizationState":
            continue
        if advance(event.get("authorization_state", {})):
            return {"@type": "ok"}
