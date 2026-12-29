"""Reader loop: @extra routing, abandoned late responses, bounded queues."""

from __future__ import annotations

import time

from tdelegram.client import TelegramClient
from tdelegram.loop import abandoned_count, loop_for, pending_count
from tdelegram.transport import FakeTransport


def test_call_routes_by_extra() -> None:
    transport = FakeTransport()
    transport.add_simple_response("getMe", {"@type": "user", "id": 1})
    client = TelegramClient(transport)
    try:
        result = client.call("getMe", {}, allow_write=True)
        assert result["@type"] == "user"
    finally:
        client.close()


def test_timed_out_request_abandons_late_response() -> None:
    class SlowTransport(FakeTransport):
        def send(self, client_id: int, request: str) -> None:
            import json as _json

            req = _json.loads(request)
            # Never reply immediately; reply late after the caller timed out.
            import threading as _t

            def _late() -> None:
                time.sleep(0.3)
                obj = {"@type": "ok", "@client_id": client_id, "@extra": req.get("@extra")}
                self._inbox.put(_json.dumps(obj))

            _t.Thread(target=_late, daemon=True).start()

    transport = SlowTransport()
    client = TelegramClient(transport, default_timeout=0.1)
    try:
        try:
            client.call("getMe", {})
            raise AssertionError("should have timed out")
        except Exception as exc:
            assert "Timed out" in str(exc)
        loop = loop_for(transport)
        time.sleep(0.6)  # let the late response arrive and be dropped
        assert pending_count(loop) == 0
        # Abandoned set consumed the late response (no leak into subscriber queue).
        assert abandoned_count(loop) == 0
        assert client.next_update(timeout=0.2) is None
    finally:
        client.close()


def test_subscriber_queue_bounded_drop_oldest() -> None:
    transport = FakeTransport()
    client = TelegramClient(transport)
    try:
        for i in range(1200):
            transport.add_update({"@type": "updateNewMessage", "n": i}, client_id=client.client_id)
        time.sleep(1.0)
        assert client.dropped_updates() >= 100
        # Queue never grows unbounded.
        assert client._subscriber.queue.qsize() <= 1000
    finally:
        client.close()


def test_update_dispatch_by_client_id() -> None:
    transport = FakeTransport()
    a = TelegramClient(transport)
    b = TelegramClient(transport)
    try:
        transport.add_update({"@type": "updateNewMessage", "which": "a"}, client_id=a.client_id)
        transport.add_update({"@type": "updateNewMessage", "which": "b"}, client_id=b.client_id)
        time.sleep(0.5)
        ea = a.next_update(timeout=2.0)
        eb = b.next_update(timeout=2.0)
        assert ea is not None and ea.get("which") == "a"
        assert eb is not None and eb.get("which") == "b"
    finally:
        a.close()
        b.close()


def test_one_reader_thread_per_receive_domain() -> None:
    """Two real transports must share a loop, or TDLib aborts the process.

    `td_receive` is global to the loaded library. Loops were keyed on
    `id(transport)`, so a second TelegramClient started a second reader
    thread and libtdjson killed the process with "Receive must not be
    called simultaneously from two different threads".
    """
    from tdelegram.loop import loop_for, reset_loops
    from tdelegram.transport import FakeTransport

    class LibraryBacked(FakeTransport):
        """Stands in for TdJsonTransport: a shared, global receive source."""

        def receive_domain(self) -> str:
            return "tdjson:/usr/lib/libtdjson.so"

    reset_loops()
    try:
        assert loop_for(LibraryBacked()) is loop_for(LibraryBacked()), (
            "two transports over one library must share a reader thread"
        )
        # Fakes own their queues, so they stay independent.
        assert loop_for(FakeTransport()) is not loop_for(FakeTransport())
    finally:
        reset_loops()


def test_close_unregisters_the_client_and_evicts_the_empty_loop() -> None:
    from tdelegram.loop import reset_loops

    reset_loops()
    transport = FakeTransport()
    client = TelegramClient(transport)
    loop = loop_for(transport)
    client_id = client.client_id
    client.close()
    assert client_id not in loop._subscribers
    thread = loop._thread
    if thread is not None:
        thread.join(timeout=2)
    assert loop_for(transport) is not loop, "an emptied loop must not be reused"
    reset_loops()


def test_closing_one_client_leaves_a_sharing_loop_running() -> None:
    from tdelegram.loop import reset_loops

    class LibraryBacked(FakeTransport):
        def receive_domain(self) -> str:
            return "tdjson:shared-close"

    reset_loops()
    transport = LibraryBacked()
    transport.add_simple_response("getMe", {"@type": "user", "id": 1})
    first, second = TelegramClient(transport), TelegramClient(transport)
    try:
        first.close()
        assert second.call("getMe", {})["@type"] == "user"
    finally:
        second.close()
        reset_loops()


def test_abandoned_responses_are_bounded() -> None:
    """Timeouts that TDLib never answers must not park extras forever."""
    import pytest

    import tdelegram.loop as loop_module
    from tdelegram.loop import abandoned_count, loop_for, reset_loops

    class Silent(FakeTransport):
        def send(self, client_id: int, request: str) -> None:
            pass

    reset_loops()
    monkey = pytest.MonkeyPatch()
    monkey.setattr(loop_module, "MAX_ABANDONED", 8)
    transport = Silent()
    client = TelegramClient(transport, default_timeout=0.01)
    try:
        for _ in range(14):
            try:
                client.call("getMe", {})
            except Exception:
                pass
        assert abandoned_count(loop_for(transport)) <= 8
    finally:
        monkey.undo()
        client.close()
        reset_loops()


def test_tdjson_domain_ignores_path_spelling() -> None:
    from tdelegram.transport import TdJsonTransport

    def _transport(path: str) -> TdJsonTransport:
        transport = object.__new__(TdJsonTransport)
        transport._library_path = path
        transport._lib = type("L", (), {"_lib": type("C", (), {"_handle": 4242})()})()
        return transport

    assert _transport("/x/../x/libtdjson.so").receive_domain() == _transport(
        "/x/libtdjson.so"
    ).receive_domain()
    assert _transport("/x/libtdjson.so").receive_domain() == _transport(
        "libtdjson.so"
    ).receive_domain()
    assert _transport("libtdjson.dylib").receive_domain() == "tdjson:handle:4242"


def test_a_shared_loop_serves_several_clients() -> None:
    """Sharing a loop must not merge the clients' update streams."""
    from tdelegram.client import TelegramClient
    from tdelegram.loop import loop_for, reset_loops
    from tdelegram.transport import FakeTransport

    class LibraryBacked(FakeTransport):
        def receive_domain(self) -> str:
            return "tdjson:shared"

    reset_loops()
    transport = LibraryBacked()
    try:
        first, second = TelegramClient(transport), TelegramClient(transport)
        assert first.client_id != second.client_id
        assert loop_for(transport) is loop_for(transport)
        transport.add_update({"@type": "updateNewMessage"}, client_id=second.client_id)
        assert second.next_update(timeout=2.0) is not None
        assert first.next_update(timeout=0.2) is None, "updates leaked across clients"
    finally:
        reset_loops()


def test_reopen_during_receive_keeps_the_single_reader() -> None:
    import threading

    class WaitingTransport(FakeTransport):
        receiving = threading.Event()
        resume = threading.Event()

        def receive(self, timeout: float) -> str | None:
            if self.receiving.is_set():
                self.resume.wait(timeout=2)
            result = super().receive(timeout)
            if result and "authorizationStateClosed" in result:
                self.receiving.set()
            return result

    transport = WaitingTransport()
    first = TelegramClient(transport)
    first.close()
    assert transport.receiving.wait(1)
    second = TelegramClient(transport)
    transport.resume.set()
    try:
        assert second.call("getMe", timeout=2)["@type"] == "ok"
    finally:
        second.close()


def test_serialization_and_send_errors_leave_no_pending_calls() -> None:
    import pytest

    class Failing(FakeTransport):
        def send(self, client_id: int, request: str) -> None:
            if "getMe" in request:
                raise RuntimeError("send failed")
            super().send(client_id, request)

    transport = Failing()
    with TelegramClient(transport) as client:
        with pytest.raises(TypeError):
            client.call("getMe", {"bad": object()})
        with pytest.raises(RuntimeError, match="send failed"):
            client.call("getMe")
        assert pending_count(loop_for(transport)) == 0
    with pytest.raises(RuntimeError, match="closed"):
        client.call("getMe")


def test_bounded_update_queue_drop_oldest_and_timeout() -> None:
    import queue as _queue

    from tdelegram.loop import _BoundedUpdateQueue

    q = _BoundedUpdateQueue(maxsize=3)
    assert q.put_drop_oldest({"n": 1}) is False
    assert q.put_drop_oldest({"n": 2}) is False
    assert q.put_drop_oldest({"n": 3}) is False
    assert q.put_drop_oldest({"n": 4}) is True
    assert q.qsize() == 3
    assert [q.get(timeout=0.1)["n"] for _ in range(3)] == [2, 3, 4]
    try:
        q.get(timeout=0.05)
        raise AssertionError("expected queue.Empty")
    except _queue.Empty:
        pass
    try:
        q.get(timeout=0)
        raise AssertionError("expected queue.Empty")
    except _queue.Empty:
        pass


def test_call_batch_is_concurrent_ordered_and_retries_flood(monkeypatch: object) -> None:
    import json as _json
    import threading

    import pytest

    from tdelegram import client as client_module

    mp = pytest.MonkeyPatch()
    sleeps: list[float] = []
    mp.setattr(client_module, "sleep_retry", lambda d: sleeps.append(d))
    try:
        entered = threading.Barrier(3, timeout=3.0)
        seen_ids: set[int] = set()
        seen_lock = threading.Lock()
        flood_once = {"done": False}

        class ConcurrentTransport(FakeTransport):
            def send(self, client_id: int, request: str) -> None:
                req = _json.loads(request)
                if req.get("@type") == "getChat":
                    cid = req["chat_id"]
                    if cid in (1, 2, 3):

                        def _reply() -> None:
                            with seen_lock:
                                first = cid not in seen_ids
                                seen_ids.add(cid)
                            if first:
                                entered.wait()
                            if cid == 2 and not flood_once["done"]:
                                flood_once["done"] = True
                                payload = {
                                    "@type": "error",
                                    "code": 429,
                                    "message": "FLOOD_WAIT_1",
                                }
                            else:
                                payload = {"@type": "chat", "id": cid}
                            payload["@client_id"] = client_id
                            payload["@extra"] = req["@extra"]
                            self._inbox.put(_json.dumps(payload))

                        threading.Thread(target=_reply, daemon=True).start()
                        return
                super().send(client_id, request)

        transport = ConcurrentTransport()
        with TelegramClient(transport, read_concurrency=3) as client:
            results = client.call_batch(
                [("getChat", {"chat_id": i}) for i in (1, 2, 3)]
            )
            assert [r["id"] for r in results] == [1, 2, 3]
            extras = [r["@extra"] for _, r in transport.sent if r.get("@type") == "getChat"]
            assert len(extras) == len(set(extras))
            assert sleeps == [1.0]
            # Wait for retry reply
            assert pending_count(loop_for(transport)) == 0
    finally:
        mp.undo()


def test_call_batch_refuses_writes_and_cleans_up_on_error() -> None:
    import json as _json

    import pytest

    from tdelegram.errors import DestructiveConfirmationRequired, WriteConfirmationRequired

    transport = FakeTransport()
    with TelegramClient(transport) as client:
        with pytest.raises(WriteConfirmationRequired):
            client.call_batch([("getMe", {}), ("sendMessage", {"chat_id": 1})])
        with pytest.raises(DestructiveConfirmationRequired):
            client.call_batch([("getMe", {}), ("deleteChatHistory", {"chat_id": 1})])
        assert not transport.sent

        transport.add_response(
            lambda r: r.get("@type") == "getChat" and r.get("chat_id") == 2,
            {"@type": "error", "code": 400, "message": "not found"},
        )
        transport.add_response(
            lambda r: r.get("@type") == "getChat" and r.get("chat_id") != 2,
            lambda r: {"@type": "chat", "id": r["chat_id"]},
        )
        tolerant = client.call_batch_tolerant(
            [("getChat", {"chat_id": i}) for i in (1, 2, 3)]
        )
        assert [r["id"] if r else None for r in tolerant] == [1, None, 3]

    # Mid-batch error cleans up unawaited in-flight requests.
    class HalfSilent(FakeTransport):
        def send(self, client_id: int, request: str) -> None:
            req = _json.loads(request)
            if req.get("@type") == "getChat" and req.get("chat_id") == 2:
                return  # never answer chat 2
            super().send(client_id, request)

    silent = HalfSilent()
    silent.add_response(
        lambda r: r.get("@type") == "getChat" and r.get("chat_id") == 1,
        {"@type": "error", "code": 400, "message": "boom"},
    )
    with TelegramClient(silent) as client:
        with pytest.raises(Exception, match="boom"):
            client.call_batch([("getChat", {"chat_id": 1}), ("getChat", {"chat_id": 2})])
        assert pending_count(loop_for(silent)) == 0
        assert abandoned_count(loop_for(silent)) == 1


def test_close_fails_in_flight_requests_immediately() -> None:
    import json as _json
    import threading

    class SilentChat(FakeTransport):
        def send(self, client_id: int, request: str) -> None:
            req = _json.loads(request)
            if req.get("@type") == "getChat":
                return  # never reply
            super().send(client_id, request)

    transport = SilentChat()
    client = TelegramClient(transport, default_timeout=10.0)
    errors: list[BaseException] = []
    started = threading.Event()

    def _worker() -> None:
        started.set()
        try:
            client.call("getChat", {"chat_id": 1}, timeout=10.0)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=_worker)
    thread.start()
    started.wait(timeout=2.0)
    deadline = time.monotonic() + 2.0
    while pending_count(loop_for(transport)) == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    t0 = time.monotonic()
    client.close()
    thread.join(timeout=2.0)
    assert time.monotonic() - t0 < 2.0
    assert errors and isinstance(errors[0], RuntimeError)
    assert "closed" in str(errors[0])


def test_abandon_ignores_already_dispatched_extra() -> None:
    transport = FakeTransport()
    transport.add_simple_response("getMe", {"@type": "user", "id": 1})
    with TelegramClient(transport) as client:
        loop = loop_for(transport)
        client.call("getMe", {})
        loop.abandon("r1")
        assert abandoned_count(loop) == 0


def test_call_batch_tolerant_reraises_auth_error() -> None:
    import pytest

    from tdelegram.errors import AuthError

    transport = FakeTransport()
    transport.add_simple_response(
        "getChat", {"@type": "error", "code": 401, "message": "AUTH_KEY_UNREGISTERED"}
    )
    with TelegramClient(transport) as client:
        with pytest.raises(AuthError):
            client.call_batch_tolerant([("getChat", {"chat_id": 1}), ("getChat", {"chat_id": 2})])
        assert pending_count(loop_for(transport)) == 0


def test_call_batch_shares_chunk_timeout_instead_of_multiplying() -> None:
    import json as _json

    class SilentAll(FakeTransport):
        def send(self, client_id: int, request: str) -> None:
            req = _json.loads(request)
            if req.get("@type") == "getChat":
                return
            super().send(client_id, request)

    transport = SilentAll()
    with TelegramClient(transport, read_concurrency=4, default_timeout=0.2) as client:
        t0 = time.monotonic()
        results = client.call_batch_tolerant(
            [("getChat", {"chat_id": i}) for i in range(1, 5)], timeout=0.2
        )
        elapsed = time.monotonic() - t0
        assert results == [None, None, None, None]
        # Shared chunk deadline: ~0.2s total, not 4 * 0.2s = 0.8s.
        assert elapsed < 0.55
        assert pending_count(loop_for(transport)) == 0


def test_call_batch_deduplicates_simultaneous_flood_wait_sleeps() -> None:
    import pytest

    from tdelegram import client as client_module

    mp = pytest.MonkeyPatch()
    sleeps: list[float] = []
    mp.setattr(client_module, "sleep_retry", lambda d: sleeps.append(d))
    try:
        attempts: dict[int, int] = {}

        def _answer(req: dict[str, object]) -> dict[str, object]:
            cid = int(req["chat_id"])  # type: ignore[call-overload]
            attempts[cid] = attempts.get(cid, 0) + 1
            if attempts[cid] == 1:
                return {"@type": "error", "code": 429, "message": "FLOOD_WAIT_5"}
            return {"@type": "chat", "id": cid}

        transport = FakeTransport()
        transport.add_response(lambda r: r.get("@type") == "getChat", _answer)
        with TelegramClient(transport, read_concurrency=3) as client:
            results = client.call_batch([("getChat", {"chat_id": i}) for i in (1, 2, 3)])
            assert [r["id"] for r in results] == [1, 2, 3]
            assert sleeps == [5.0]
    finally:
        mp.undo()


