"""TelegramClient's wait for TDLib to catch up with what it missed offline."""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from tdelegram.client import TelegramClient
from tdelegram.transport import FakeTransport


def _connection(state: str) -> dict[str, Any]:
    return {"@type": "updateConnectionState", "state": {"@type": state}}


def _wake(transport: FakeTransport, client: TelegramClient, *states: str) -> None:
    """Send the first request, after which TDLib reports `states`.

    A dormant TDLib reports nothing until it is asked something, so the
    updates go out with the answer rather than ahead of it.
    """

    def _answer(request: dict[str, Any]) -> dict[str, Any]:
        for state in states:
            transport.add_update(_connection(state))
        return {"@type": "authorizationStateReady"}

    transport.add_response(lambda r: r.get("@type") == "getAuthorizationState", _answer)
    client.send_request({"@type": "getAuthorizationState"})


def test_waits_through_updating_until_ready(
    client: TelegramClient, transport: FakeTransport
) -> None:
    _wake(transport, client, "connectionStateConnecting", "connectionStateUpdating")
    later = threading.Timer(0.2, transport.add_update, [_connection("connectionStateReady")])
    later.start()
    try:
        assert client.wait_until_synced(5.0)
    finally:
        later.join()


def test_gives_up_when_ready_never_comes(client: TelegramClient, transport: FakeTransport) -> None:
    _wake(transport, client, "connectionStateUpdating")
    started = time.monotonic()
    assert not client.wait_until_synced(0.2)
    assert time.monotonic() - started < 2.0


def test_a_ready_that_came_first_is_not_missed(
    client: TelegramClient, transport: FakeTransport
) -> None:
    _wake(transport, client, "connectionStateReady")
    # Let the reader thread hand the update over before asking.
    deadline = time.monotonic() + 2.0
    while client.latest_update("updateConnectionState") is None and time.monotonic() < deadline:
        time.sleep(0.01)
    started = time.monotonic()
    assert client.wait_until_synced(5.0)
    assert time.monotonic() - started < 1.0


def test_losing_the_connection_means_not_caught_up(
    client: TelegramClient, transport: FakeTransport
) -> None:
    _wake(transport, client, "connectionStateReady", "connectionStateConnecting")
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        event = client.latest_update("updateConnectionState") or {}
        if event.get("state", {}).get("@type") == "connectionStateConnecting":
            break
        time.sleep(0.01)
    assert not client.wait_until_synced(0.1)


def test_waiting_leaves_the_update_queue_alone(
    client: TelegramClient, transport: FakeTransport
) -> None:
    """`watch` waits first and streams after; nothing it should see may be eaten."""
    message = {"@type": "updateNewMessage", "message": {"@type": "message", "id": 1}}

    def _answer(request: dict[str, Any]) -> dict[str, Any]:
        transport.add_update(message)
        transport.add_update(_connection("connectionStateReady"))
        return {"@type": "authorizationStateReady"}

    transport.add_response(lambda r: r.get("@type") == "getAuthorizationState", _answer)
    client.send_request({"@type": "getAuthorizationState"})
    assert client.wait_until_synced(5.0)
    kinds = []
    while (event := client.next_update(timeout=0.2)) is not None:
        kinds.append(event["@type"])
    assert kinds == ["updateNewMessage", "updateConnectionState"]


def test_a_flooded_read_sleeps_the_full_hinted_delay(
    client: TelegramClient, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's 27s is slept in full, not capped at five seconds."""
    from tdelegram import client as client_module

    sleeps: list[float] = []
    monkeypatch.setattr(client_module, "sleep_retry", lambda d: sleeps.append(d))
    calls = {"n": 0}

    def _answer(request: dict[str, Any]) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            return {"@type": "error", "code": 429, "message": "FLOOD_WAIT_27"}
        return {"@type": "user", "id": 7}

    transport.add_response(lambda r: r.get("@type") == "getMe", _answer)
    assert client.call("getMe", {})["id"] == 7
    assert sleeps == [27.0]


def test_a_flooded_write_is_never_retried(
    client: TelegramClient, transport: FakeTransport
) -> None:
    transport.add_simple_response(
        "sendMessage", {"@type": "error", "code": 429, "message": "FLOOD_WAIT_9"}
    )
    with pytest.raises(Exception, match="FLOOD_WAIT_9"):  # noqa: B017
        client.call("sendMessage", {"chat_id": 1}, allow_write=True)
    sent = [req for _, req in transport.sent if req.get("@type") == "sendMessage"]
    assert len(sent) == 1


def test_flood_wait_beyond_the_total_budget_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tdelegram import client as client_module
    from tdelegram.errors import FloodWait, RetryPolicy

    transport = FakeTransport()
    tight = TelegramClient(
        transport, retry_policy=RetryPolicy(max_attempts=4, max_total_wait=10.0)
    )
    try:
        monkeypatch.setattr(client_module, "sleep_retry", lambda d: pytest.fail("over budget"))
        transport.add_simple_response(
            "getMe", {"@type": "error", "code": 429, "message": "FLOOD_WAIT_27"}
        )
        with pytest.raises(FloodWait):
            tight.call("getMe", {})
    finally:
        tight.close()


def test_close_does_not_drain_backlog_queue(
    client: TelegramClient, transport: FakeTransport
) -> None:
    """Event-driven close() wakes on authorizationStateClosed without draining 1000 items."""
    for i in range(1000):
        transport.add_update({"@type": "updateNewMessage", "n": i}, client_id=client.client_id)
    deadline = time.monotonic() + 2.0
    while client._subscriber.queue.qsize() < 1000 and time.monotonic() < deadline:
        time.sleep(0.01)
    started = time.monotonic()
    client.close()
    assert time.monotonic() - started < 0.8


def test_wait_for_latest_update_wakes_immediately_and_times_out(
    client: TelegramClient, transport: FakeTransport
) -> None:
    assert client.wait_for_latest_update("updateChatFolders", 0.05) is None
    timer = threading.Timer(
        0.1,
        transport.add_update,
        [{"@type": "updateChatFolders", "chat_folders": []}],
    )
    timer.start()
    try:
        started = time.monotonic()
        event = client.wait_for_latest_update("updateChatFolders", 5.0)
        assert event is not None and event["@type"] == "updateChatFolders"
        assert time.monotonic() - started < 2.0
        # Subsequent call returns cached value immediately.
        assert client.wait_for_latest_update("updateChatFolders", 0.01) is event
    finally:
        timer.cancel()


def test_invalid_read_concurrency_rejected(transport: FakeTransport) -> None:
    with pytest.raises(ValueError, match="positive"):
        TelegramClient(transport, read_concurrency=0)

