"""TelegramClient facade: the single chokepoint for every TDLib call."""

from __future__ import annotations

import json
import queue
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from copy import deepcopy
from typing import Any

from tdelegram import safety
from tdelegram.errors import (
    AuthError,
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

_IMMUTABLE_SCALARS = (str, int, float, bool, type(None))
_MAX_SNAPSHOT_DEPTH = 64


def _snapshot(value: Any, depth: int = 0) -> Any:
    """Fast recursive copy for JSON-like request trees, falling back to deepcopy."""
    if depth > _MAX_SNAPSHOT_DEPTH:
        raise ValueError(f"Request nesting exceeds maximum depth ({_MAX_SNAPSHOT_DEPTH}).")
    kind = type(value)
    if kind is dict:
        return {k: _snapshot(v, depth + 1) for k, v in value.items()}
    if kind is list:
        return [_snapshot(v, depth + 1) for v in value]
    if kind is tuple:
        return tuple(_snapshot(v, depth + 1) for v in value)
    if kind in _IMMUTABLE_SCALARS:
        return value
    return deepcopy(value)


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
        read_concurrency: int = 16,
    ) -> None:
        if read_concurrency < 1:
            raise ValueError(f"read_concurrency must be positive, got {read_concurrency!r}.")
        self._transport = transport
        self._loop, self._client_id, self._subscriber = register_client(transport)
        self._retry = retry_policy or RetryPolicy()
        self._default_timeout = default_timeout
        self._read_concurrency = read_concurrency
        self._closed = False
        self._no_retry = False
        self._latest: dict[str, dict[str, Any]] = {}
        self._latest_cond = threading.Condition()
        self._synced = threading.Event()
        self._closed_event = threading.Event()
        # A dormant TDLib instance emits nothing until its first request, so
        # registering here cannot miss an update.
        self._subscriber.add_handler(self._remember)

    @property
    def client_id(self) -> int:
        return self._client_id

    @property
    def transport(self) -> Transport:
        return self._transport

    @property
    def read_concurrency(self) -> int:
        return self._read_concurrency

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
        return self._loop.call(self._client_id, request, timeout=self._default_timeout, copy=False)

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

    # -- safety helpers ------------------------------------------------
    def _prepare_request(
        self, method: str, params: dict[str, Any] | None
    ) -> tuple[dict[str, Any], str]:
        # The gate must authorize the exact request that goes on the wire.
        # A top-level "@type" in params used to overwrite the gated method --
        # call("getMe", {"@type": "deleteChatHistory", ...}) passed as a read
        # and sent the destructive call -- so conflicting envelope metadata is
        # rejected outright, and the remaining envelope keys (which the loop
        # sets itself) are stripped rather than trusted from the caller.
        # Snapshot nested options too. A concurrent change after evaluation
        # must not turn an approved free send into a paid one.
        if params:
            supplied: dict[str, Any] = _snapshot(params if type(params) is dict else dict(params))
        else:
            supplied = {}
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
        return request, verdict

    def _check_gate(
        self,
        method: str,
        request: dict[str, Any],
        verdict: str,
        *,
        allow_write: bool,
        allow_destructive: bool,
    ) -> None:
        if verdict == "write" and not allow_write:
            from tdelegram.errors import WriteConfirmationRequired

            raise WriteConfirmationRequired(method, request)
        if verdict == "destructive" and not (allow_write and allow_destructive):
            from tdelegram.errors import DestructiveConfirmationRequired

            raise DestructiveConfirmationRequired(method, request)

    def _retry_read(
        self,
        method: str,
        request: dict[str, Any],
        first_error: TelegramError,
        effective_timeout: float,
        *,
        already_slept: float = 0.0,
    ) -> tuple[dict[str, Any], float]:
        err = first_error
        attempt = 0
        waited = 0.0
        while True:
            if isinstance(err, FloodWait) and not self._no_retry:
                delay = self._retry.delay_for(attempt, err.retry_after)
                if should_retry_read(err, attempt, self._retry, waited, delay):
                    # The server's hinted delay, in full: capping it at a
                    # few seconds (as this used to) retries into the rate
                    # limit instead of waiting it out. Cumulative wait is
                    # bounded by max_total_wait; beyond it, FloodWait.
                    # For a batch item whose initial FloodWait arrived alongside
                    # earlier items in the same chunk, subtract sleep already
                    # elapsed for that chunk's flood window on the first retry.
                    sleep_for = max(0.0, delay - already_slept) if attempt == 0 else delay
                    if sleep_for > 0:
                        sleep_retry(sleep_for)
                        waited += sleep_for
                    attempt += 1
                    raw = self._loop.call(
                        self._client_id, request, timeout=effective_timeout, copy=False
                    )
                    if raw.get("@type") == "error":
                        err = from_td_error(raw, method)
                        continue
                    return raw, waited
            raise err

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
        request, verdict = self._prepare_request(method, params)
        self._check_gate(
            method,
            request,
            verdict,
            allow_write=allow_write,
            allow_destructive=allow_destructive,
        )
        if method == "deleteMessages" and request.get("revoke") not in (True, 1):
            # Raw CLI and MCP calls also reach this path. An omitted revoke
            # defaults to false and cannot promise a local deletion everywhere.
            from tdelegram.api.messages import check_delete_only_for_self

            ids = request.get("message_ids")
            if not isinstance(ids, (list, tuple)) or not ids or not request.get("chat_id"):
                raise ValueError("Local deletion requires a chat id and message ids.")
            check_delete_only_for_self(self, int(request["chat_id"]), [int(mid) for mid in ids])
        effective_timeout = self._default_timeout if timeout is None else timeout
        raw = self._loop.call(self._client_id, request, timeout=effective_timeout, copy=False)
        if raw.get("@type") == "error":
            err = from_td_error(raw, method)
            if verdict == "read":
                retried, _ = self._retry_read(method, request, err, effective_timeout)
                return retried
            raise err
        return raw

    def _run_batch(
        self,
        requests: Sequence[tuple[str, dict[str, Any] | None]],
        *,
        concurrency: int | None,
        timeout: float | None,
        ignore_errors: bool,
    ) -> list[dict[str, Any] | None]:
        if not requests:
            return []
        limit = self._read_concurrency if concurrency is None else concurrency
        if limit < 1:
            raise ValueError(f"concurrency must be positive, got {limit!r}.")
        effective_timeout = self._default_timeout if timeout is None else timeout
        # Authorize every request before sending any: pipelining is strictly
        # read-only, so a mutating or unknown item stops the whole batch.
        prepared: list[tuple[str, dict[str, Any]]] = []
        for method, params in requests:
            request, verdict = self._prepare_request(method, params)
            self._check_gate(
                method, request, verdict, allow_write=False, allow_destructive=False
            )
            prepared.append((method, request))
        results: list[dict[str, Any] | None] = []
        for start in range(0, len(prepared), limit):
            chunk = prepared[start : start + limit]
            in_flight: list[tuple[str, dict[str, Any], str, Future[dict[str, Any]]]] = []
            try:
                for method, req in chunk:
                    extra, future = self._loop.submit(self._client_id, req, copy=False)
                    in_flight.append((method, req, extra, future))
                # Every request in this chunk is already in flight, so share one
                # chunk deadline instead of waiting N * effective_timeout when
                # multiple requests stall.
                chunk_deadline = time.monotonic() + effective_timeout
                slept_in_chunk = 0.0
                for method, req, extra, future in in_flight:
                    try:
                        remaining = max(0.0, chunk_deadline - time.monotonic())
                        raw = self._loop.await_result(extra, future, method, remaining)
                        if raw.get("@type") == "error":
                            err = from_td_error(raw, method)
                            raw, added_sleep = self._retry_read(
                                method,
                                req,
                                err,
                                effective_timeout,
                                already_slept=slept_in_chunk,
                            )
                            slept_in_chunk += added_sleep
                        results.append(raw)
                    except AuthError:
                        # A 401 means the session is dead; never swallow it as None.
                        raise
                    except TelegramError:
                        if ignore_errors:
                            results.append(None)
                        else:
                            raise
            finally:
                for _, _, pending_extra, pending_future in in_flight:
                    if not pending_future.done():
                        self._loop.abandon(pending_extra)
        return results

    def call_batch(
        self,
        requests: Sequence[tuple[str, dict[str, Any] | None]],
        *,
        concurrency: int | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """Execute read-only TDLib requests concurrently, returning results in order.

        Every item passes through the write gate before any request is sent;
        any write, destructive, or unknown method raises immediately.
        """
        raw = self._run_batch(
            requests, concurrency=concurrency, timeout=timeout, ignore_errors=False
        )
        return [item for item in raw if item is not None]

    def call_batch_tolerant(
        self,
        requests: Sequence[tuple[str, dict[str, Any] | None]],
        *,
        concurrency: int | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any] | None]:
        """Like `call_batch`, returning `None` for any item that raises `TelegramError`."""
        return self._run_batch(
            requests, concurrency=concurrency, timeout=timeout, ignore_errors=True
        )

    # -- updates -------------------------------------------------------
    def on_update(self, handler: UpdateHandler) -> Subscription:
        self._subscriber.add_handler(handler)

        def _off() -> None:
            self._subscriber.remove_handler(handler)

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
            with self._latest_cond:
                self._latest[str(kind)] = event
                self._latest_cond.notify_all()
        if kind == "updateConnectionState":
            if event.get("state", {}).get("@type") == "connectionStateReady":
                self._synced.set()
            else:
                self._synced.clear()
        elif kind == "updateAuthorizationState":
            if (event.get("authorization_state") or {}).get("@type") == "authorizationStateClosed":
                self._closed_event.set()

    def latest_update(self, kind: str) -> dict[str, Any] | None:
        """The most recent update of a kind in REMEMBERED_UPDATES, if one came."""
        with self._latest_cond:
            return self._latest.get(kind)

    def wait_for_latest_update(self, kind: str, timeout: float) -> dict[str, Any] | None:
        """Wait until an update of `kind` has been remembered, or return None on timeout."""
        with self._latest_cond:
            found = self._latest.get(kind)
            if found is not None:
                return found
            self._latest_cond.wait_for(lambda: kind in self._latest, timeout=max(0.0, timeout))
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
            self._closed_event.wait(timeout=1.0)
        finally:
            # Unregister even when the close handshake timed out: the loop
            # must not retain a closed client (and its handlers) forever.
            self._loop.remove_client(self._client_id)

    def __enter__(self) -> TelegramClient:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

