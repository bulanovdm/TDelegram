"""TelegramClient facade: the single chokepoint for every TDLib call."""

from __future__ import annotations

import json
import queue
import threading
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from tdelegram import safety
from tdelegram.errors import (
    FloodWait,
    RetryPolicy,
    TelegramError,
    TelegramTimeoutError,
    from_td_error,
    should_retry_read,
    sleep_retry,
)
from tdelegram.loop import register_client
from tdelegram.transport import Transport

UpdateHandler = Callable[[dict[str, Any]], None]

# State TDLib only ever pushes, never returns from a request. The chat folder
# list, for one, arrives as an update around login and has no getter, so the
# latest of each is kept for `latest_update()` to read after the fact.
REMEMBERED_UPDATES = frozenset(
    {"updateChatFolders", "updateConnectionState", "updateSpeechRecognitionTrial"}
)

# The only methods `send_request` may carry: the authorization handshake,
# which has to run before there is a verdict to gate on. Everything else goes
# through `call()`, so there is exactly one ungated path and it cannot be
# pointed at an ordinary -- let alone destructive -- TDLib function.
AUTH_HANDSHAKE_METHODS = frozenset(
    {
        "getAuthorizationState",
        "setTdlibParameters",
        "setAuthenticationPhoneNumber",
        "setAuthenticationEmailAddress",
        "checkAuthenticationCode",
        "checkAuthenticationEmailCode",
        "checkAuthenticationPassword",
    }
)


class Subscription:
    def __init__(self, unsubscribe: Callable[[], None]) -> None:
        self._unsubscribe = unsubscribe

    def unsubscribe(self) -> None:
        self._unsubscribe()


class TelegramClient:
    """Synchronous facade over a Transport + shared DispatchLoop."""

    def __init__(
        self,
        transport: Transport,
        *,
        retry_policy: RetryPolicy | None = None,
        default_timeout: float = 30.0,
    ) -> None:
        self._transport = transport
        self._loop, self._client_id, self._subscriber = register_client(transport)
        self._retry = retry_policy or RetryPolicy()
        self._default_timeout = default_timeout
        self._closed = False
        self._no_retry = False
        self._latest: dict[str, dict[str, Any]] = {}
        self._synced = threading.Event()
        # A dormant TDLib instance emits nothing until its first request, so
        # registering here cannot miss an update.
        self._subscriber.handlers.append(self._remember)

    @property
    def client_id(self) -> int:
        return self._client_id

    @property
    def transport(self) -> Transport:
        return self._transport

    def disable_retry(self) -> None:
        self._no_retry = True

    # -- low-level -----------------------------------------------------
    def send_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """Send without safety gate or error mapping (auth handshake only).

        Restricted to the authorization handshake methods: this path exists
        because login must happen before any verdict can be evaluated, and it
        must not become a second, weaker gate for ordinary calls.
        """
        request = dict(request)
        method = request.get("@type")
        if method not in AUTH_HANDSHAKE_METHODS:
            raise ValueError(
                f"send_request is restricted to the authentication handshake; "
                f"{method!r} must go through call() and its write gate."
            )
        return self._loop.call(self._client_id, request, timeout=self._default_timeout)

    def execute(self, request: dict[str, Any]) -> dict[str, Any]:
        raw = self._transport.execute(json.dumps(request, separators=(",", ":")))
        if not raw:
            raise TelegramError(0, "td_execute returned no data", str(request.get("@type", "")))
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TelegramError(
                0, "td_execute returned invalid JSON", str(request.get("@type", ""))
            ) from exc
        if isinstance(obj, dict) and obj.get("@type") == "error":
            raise from_td_error(obj, str(request.get("@type", "")))
        return obj  # type: ignore[no-any-return]

    # -- main entry ----------------------------------------------------
    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        allow_write: bool = False,
        allow_destructive: bool = False,
    ) -> dict[str, Any]:
        """Call a TDLib function through the write gate with error mapping.

        Raises WriteConfirmationRequired / DestructiveConfirmationRequired
        unless the matching allow flag is set. FloodWait auto-retries for
        reads only; writes always raise.
        """
        # The gate must authorize the exact request that goes on the wire.
        # A top-level "@type" in params used to overwrite the gated method --
        # call("getMe", {"@type": "deleteChatHistory", ...}) passed as a read
        # and sent the destructive call -- so conflicting envelope metadata is
        # rejected outright, and the remaining envelope keys (which the loop
        # sets itself) are stripped rather than trusted from the caller.
        # Snapshot nested options too. A concurrent change after evaluation
        # must not turn an approved free send into a paid one.
        supplied = deepcopy(dict(params or {}))
        declared = supplied.pop("@type", None)
        if declared is not None and declared != method:
            raise ValueError(
                f"params declare @type {declared!r} but the call names {method!r}: "
                "refusing to authorize one method and send another."
            )
        supplied.pop("@extra", None)
        supplied.pop("@client_id", None)
        request = {"@type": method, **supplied}
        verdict = safety.verdict(method, request)
        if verdict == "write" and not allow_write:
            from tdelegram.errors import WriteConfirmationRequired

            raise WriteConfirmationRequired(method, request)
        if verdict == "destructive" and not (allow_write and allow_destructive):
            from tdelegram.errors import DestructiveConfirmationRequired

            raise DestructiveConfirmationRequired(method, request)
        if method == "deleteMessages" and request.get("revoke") not in (True, 1):
            # Raw CLI and MCP calls also reach this path. An omitted revoke
            # defaults to false and cannot promise a local deletion everywhere.
            from tdelegram.api.messages import check_delete_only_for_self

            ids = request.get("message_ids")
            if not isinstance(ids, (list, tuple)) or not ids or not request.get("chat_id"):
                raise ValueError("Local deletion requires a chat id and message ids.")
            check_delete_only_for_self(self, int(request["chat_id"]), [int(mid) for mid in ids])
        effective_timeout = self._default_timeout if timeout is None else timeout
        attempt = 0
        waited = 0.0
        while True:
            raw = self._loop.call(self._client_id, request, timeout=effective_timeout)
            if raw.get("@type") == "error":
                err = from_td_error(raw, method)
                if isinstance(err, FloodWait) and verdict == "read" and not self._no_retry:
                    delay = self._retry.delay_for(attempt, err.retry_after)
                    if should_retry_read(err, attempt, self._retry, waited, delay):
                        # The server's hinted delay, in full: capping it at a
                        # few seconds (as this used to) retries into the rate
                        # limit instead of waiting it out. Cumulative wait is
                        # bounded by max_total_wait; beyond it, FloodWait.
                        sleep_retry(delay)
                        waited += delay
                        attempt += 1
                        continue
                raise err
            return raw

    # -- updates -------------------------------------------------------
    def on_update(self, handler: UpdateHandler) -> Subscription:
        self._subscriber.handlers.append(handler)

        def _off() -> None:
            try:
                self._subscriber.handlers.remove(handler)
            except ValueError:
                pass

        return Subscription(_off)

    def next_update(self, timeout: float = 1.0) -> dict[str, Any] | None:
        try:
            return self._subscriber.queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def dropped_updates(self) -> int:
        return self._subscriber.dropped

    def _remember(self, event: dict[str, Any]) -> None:
        kind = event.get("@type")
        if kind in REMEMBERED_UPDATES:
            self._latest[str(kind)] = event
        if kind == "updateConnectionState":
            if event.get("state", {}).get("@type") == "connectionStateReady":
                self._synced.set()
            else:
                self._synced.clear()

    def latest_update(self, kind: str) -> dict[str, Any] | None:
        """The most recent update of a kind in REMEMBERED_UPDATES, if one came."""
        return self._latest.get(kind)

    def wait_until_synced(self, timeout: float) -> bool:
        """Wait for TDLib to report `connectionStateReady`. False if it did not in time.

        A new process starts from the local database and answers reads from it
        at once, but only fetches what it missed while offline once it has
        connected. Until then a history read is as old as the last process that
        stayed connected. Ready means connected and caught up.

        Reads nothing from the update queue, so a caller streaming updates
        afterwards loses none that arrived during the wait.
        """
        return self._synced.wait(timeout)

    # -- lifecycle -----------------------------------------------------
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            try:
                self._loop.call(self._client_id, {"@type": "close"}, timeout=2.0)
            except (TelegramError, TelegramTimeoutError):
                pass
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                event = self.next_update(timeout=0.1)
                if event is None:
                    continue
                if event.get("@type") == "updateAuthorizationState":
                    state = event.get("authorization_state", {}).get("@type")
                    if state == "authorizationStateClosed":
                        break
        finally:
            # Unregister even when the close handshake timed out: the loop
            # must not retain a closed client (and its handlers) forever.
            self._loop.remove_client(self._client_id)

    def __enter__(self) -> TelegramClient:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

