"""Single global reader thread with @extra/@client_id routing.

`td_receive(timeout)` is global, not per-client: exactly one thread may
call it. Loops are therefore keyed on the transport's *receive domain*,
not on the transport object -- two TdJsonTransport instances over one
library share a reader thread, because two would make TDLib abort the
process. Every client in a domain shares that loop.

Responses are routed by `@extra` through a pending dict, with timed-out
requests parked in an abandoned set so a late reply is dropped rather
than mismatched. Updates fan out to per-client bounded queues.
"""

from __future__ import annotations

import itertools
import json
import queue
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Any

from tdelegram.errors import TelegramTimeoutError
from tdelegram.transport import Transport

UpdateHandler = Callable[[dict[str, Any]], None]

SUBSCRIBER_QUEUE_SIZE = 1000
# Timed-out @extras whose late replies must be dropped. Bounded FIFO: a reply
# that never comes (or comes after eviction) cannot be parked forever --
# the set used to grow by one entry per timeout for the life of the process.
MAX_ABANDONED = 1024


class _BoundedUpdateQueue:
    """Drop-oldest bounded queue without queue.Full exception thrashing."""

    def __init__(self, maxsize: int = SUBSCRIBER_QUEUE_SIZE) -> None:
        self._maxsize = maxsize
        self._buf: deque[dict[str, Any]] = deque(maxlen=maxsize)
        self._cond = threading.Condition()

    def put_drop_oldest(self, item: dict[str, Any]) -> bool:
        with self._cond:
            dropped = len(self._buf) >= self._maxsize
            self._buf.append(item)
            self._cond.notify()
            return dropped

    def put_nowait(self, item: dict[str, Any]) -> None:
        self.put_drop_oldest(item)

    def get(self, timeout: float | None = None) -> dict[str, Any]:
        with self._cond:
            if self._buf:
                return self._buf.popleft()
            if timeout == 0:
                raise queue.Empty
            if timeout is None:
                while not self._buf:
                    self._cond.wait()
                return self._buf.popleft()
            deadline = time.monotonic() + timeout
            while not self._buf:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty
                self._cond.wait(timeout=remaining)
            return self._buf.popleft()

    def qsize(self) -> int:
        with self._cond:
            return len(self._buf)


class _Subscriber:
    def __init__(self, maxsize: int = SUBSCRIBER_QUEUE_SIZE) -> None:
        self.queue = _BoundedUpdateQueue(maxsize=maxsize)
        self.dropped = 0
        self.handlers: list[UpdateHandler] = []
        self._handlers_lock = threading.Lock()

    def add_handler(self, handler: UpdateHandler) -> None:
        with self._handlers_lock:
            self.handlers.append(handler)

    def remove_handler(self, handler: UpdateHandler) -> None:
        with self._handlers_lock:
            try:
                self.handlers.remove(handler)
            except ValueError:
                pass

    def push(self, event: dict[str, Any]) -> None:
        if self.queue.put_drop_oldest(event):
            self.dropped += 1
        with self._handlers_lock:
            snapshot = list(self.handlers)
        for handler in snapshot:
            try:
                handler(event)
            except Exception:
                continue


class DispatchLoop:
    """Routes td_receive events to pending futures or client subscribers."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport
        self._pending: dict[str, tuple[int, Future[dict[str, Any]]]] = {}
        self._abandoned: OrderedDict[str, float] = OrderedDict()
        self._subscribers: dict[int, _Subscriber] = {}
        self._lock = threading.Lock()
        self._extra_seq = itertools.count(1)
        self._thread: threading.Thread | None = None
        self._running = False
        self._key: object = None

    def start(self) -> None:
        with self._lock:
            self._running = True
            if self._thread is not None:
                # The last client closed while receive was blocked. Reuse
                # that reader until it has actually left the receive loop.
                return
            self._thread = threading.Thread(target=self._run, daemon=True, name="tdelegram-loop")
            try:
                self._thread.start()
            except BaseException:
                self._thread = None
                self._running = False
                raise

    def stop(self) -> None:
        with self._lock:
            self._running = False

    def ensure_client(self, client_id: int) -> _Subscriber:
        with self._lock:
            sub = self._subscribers.get(client_id)
            if sub is None:
                sub = _Subscriber()
                self._subscribers[client_id] = sub
            return sub

    def _record_abandoned_locked(self, extra: str) -> None:
        self._abandoned[extra] = time.monotonic()
        while len(self._abandoned) > MAX_ABANDONED:
            self._abandoned.popitem(last=False)

    def remove_client(self, client_id: int) -> None:
        """Unregister a closed client; fail its in-flight requests and retire when empty.

        Without this the subscriber (and through its handlers the closed
        TelegramClient) was retained for the life of the process, a stopped
        loop stayed registered, and concurrent callers waiting on pending
        futures hung until their full timeout elapsed.
        """
        orphaned: list[Future[dict[str, Any]]] = []
        with self._lock:
            self._subscribers.pop(client_id, None)
            stale_extras = [
                extra for extra, (cid, _) in self._pending.items() if cid == client_id
            ]
            for extra in stale_extras:
                _, fut = self._pending.pop(extra)
                self._record_abandoned_locked(extra)
                orphaned.append(fut)
            if not self._subscribers:
                self._running = False
        for fut in orphaned:
            if not fut.done():
                fut.set_exception(RuntimeError("The Telegram client has closed."))

    def submit(
        self, client_id: int, request: dict[str, Any], *, copy: bool = True
    ) -> tuple[str, Future[dict[str, Any]]]:
        """Register and send a request, returning its `@extra` and pending Future."""
        extra = f"r{next(self._extra_seq)}"
        payload = dict(request) if copy else request
        payload["@extra"] = extra
        data = json.dumps(payload, separators=(",", ":"))
        future: Future[dict[str, Any]] = Future()
        with self._lock:
            if client_id not in self._subscribers:
                raise RuntimeError("The Telegram client has closed.")
            self._pending[extra] = (client_id, future)
        try:
            self._transport.send(client_id, data)
        except BaseException:
            with self._lock:
                self._pending.pop(extra, None)
            raise
        return extra, future

    def abandon(self, extra: str) -> None:
        """Drop a pending `@extra` and remember it briefly so a late reply is discarded."""
        with self._lock:
            if self._pending.pop(extra, None) is None:
                return
            self._record_abandoned_locked(extra)

    def await_result(
        self, extra: str, future: Future[dict[str, Any]], method: str, timeout: float
    ) -> dict[str, Any]:
        """Wait for a submitted Future, abandoning its `@extra` on timeout."""
        try:
            return future.result(timeout=timeout)
        # Future.result raises concurrent.futures.TimeoutError, which only
        # became an alias of the builtin in 3.11. Catching the builtin
        # lets the raw error escape on 3.10, so catch the real one.
        except FuturesTimeoutError as exc:
            self.abandon(extra)
            raise TelegramTimeoutError(f"Timed out waiting for {method}.") from exc

    def call(
        self,
        client_id: int,
        request: dict[str, Any],
        timeout: float = 30.0,
        *,
        copy: bool = True,
    ) -> dict[str, Any]:
        extra, future = self.submit(client_id, request, copy=copy)
        return self.await_result(extra, future, str(request.get("@type", "request")), timeout)

    def _run(self) -> None:
        while True:
            # Retire only between receives, atomically with registration.
            # Removing the loop on close could race a second td_receive
            # against the first, which aborts the process in libtdjson.
            if not self._running:
                with _loops_lock, self._lock:
                    if not self._running:
                        self._thread = None
                        if _loops.get(self._key) is self:
                            _loops.pop(self._key)
                        return
            try:
                raw = self._transport.receive(1.0)
            except Exception:
                time.sleep(0.05)
                continue
            if raw is None:
                continue
            try:
                event = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            self._dispatch(event)

    def _dispatch(self, event: dict[str, Any]) -> None:
        extra = event.get("@extra")
        if isinstance(extra, str) and extra:
            with self._lock:
                if extra in self._abandoned:
                    self._abandoned.pop(extra, None)
                    return
                entry = self._pending.pop(extra, None)
            future = entry[1] if entry is not None else None
            if future is not None and not future.done():
                future.set_result(event)
                return
        client_id = event.get("@client_id")
        if isinstance(client_id, int):
            with self._lock:
                sub = self._subscribers.get(client_id)
            if sub is not None:
                sub.push(event)
            return
        # No @client_id (e.g. some td_execute-shaped events): broadcast.
        with self._lock:
            subs = list(self._subscribers.values())
        for sub in subs:
            sub.push(event)


_loops: dict[object, DispatchLoop] = {}
_loops_lock = threading.RLock()


def loop_for(transport: Transport) -> DispatchLoop:
    """Return the shared DispatchLoop for a transport, creating it on demand."""
    domain = getattr(transport, "receive_domain", None)
    key: object = domain() if callable(domain) else id(transport)
    with _loops_lock:
        loop = _loops.get(key)
        if loop is None:
            loop = DispatchLoop(transport)
            loop._key = key
            _loops[key] = loop
        return loop


def register_client(transport: Transport) -> tuple[DispatchLoop, int, _Subscriber]:
    """Reserve a subscriber before the reader can retire or route an update."""
    client_id = transport.create_client_id()
    with _loops_lock:
        loop = loop_for(transport)
        subscriber = loop.ensure_client(client_id)
        try:
            loop.start()
        except BaseException:
            loop.remove_client(client_id)
            raise
        return loop, client_id, subscriber


def reset_loops() -> None:
    """Test helper: stop and drop all shared loops."""
    with _loops_lock:
        for loop in _loops.values():
            try:
                loop.stop()
            except Exception:
                continue
        _loops.clear()


def pending_count(loop: DispatchLoop) -> int:
    with loop._lock:
        return len(loop._pending)


def abandoned_count(loop: DispatchLoop) -> int:
    with loop._lock:
        return len(loop._abandoned)
