"""Sending text: the command returns once Telegram has the message.

Same shape as a file upload, only quicker. TDLib answers sendMessage with a
pending message and delivers it in the background, so a client that returns on
the answer and closes can take the message down with it.
"""

from __future__ import annotations

from typing import Any

import pytest

from tdelegram.api import messages
from tdelegram.client import TelegramClient
from tdelegram.errors import InvalidRequest, TelegramTimeoutError, WriteConfirmationRequired
from tdelegram.transport import FakeTransport

CHAT_ID = 1
PENDING_ID = 9


def script_text_send(
    transport: FakeTransport, client: TelegramClient, *later: dict[str, Any]
) -> None:
    """Answer sendMessage with a pending text message, and have `later` follow it."""

    def _answer(request: dict[str, Any]) -> dict[str, Any]:
        for update in later:
            transport.add_update(update, client_id=client.client_id)
        return {
            "@type": "message",
            "id": PENDING_ID,
            "chat_id": CHAT_ID,
            "sending_state": {"@type": "messageSendingStatePending"},
        }

    transport.add_simple_response("getChat", {"@type": "chat", "id": CHAT_ID})
    transport.add_response(lambda r: r.get("@type") == "sendMessage", _answer)


def sent(old_id: int = PENDING_ID, new_id: int = 10) -> dict[str, Any]:
    return {
        "@type": "updateMessageSendSucceeded",
        "old_message_id": old_id,
        "message": {"@type": "message", "id": new_id, "chat_id": CHAT_ID},
    }


def refused(code: int = 400, text: str = "CHAT_WRITE_FORBIDDEN") -> dict[str, Any]:
    return {
        "@type": "updateMessageSendFailed",
        "old_message_id": PENDING_ID,
        "message": {"@type": "message", "id": PENDING_ID, "chat_id": CHAT_ID},
        "error": {"@type": "error", "code": code, "message": text},
    }


def test_send_returns_the_message_as_sent(client: TelegramClient, transport: FakeTransport) -> None:
    script_text_send(transport, client, sent())
    message = messages.send(client, "1", "hi", allow_write=True)
    assert message["id"] == 10, "the pending id is a local one and stops meaning anything"


def test_send_raises_what_telegram_refused(
    client: TelegramClient, transport: FakeTransport
) -> None:
    script_text_send(transport, client, refused())
    with pytest.raises(InvalidRequest) as caught:
        messages.send(client, "1", "hi", allow_write=True)
    assert caught.value.code == 400
    assert caught.value.message == "CHAT_WRITE_FORBIDDEN"
    assert caught.value.method == "sendMessage"


def test_send_raises_when_nothing_confirms_it(
    client: TelegramClient, transport: FakeTransport
) -> None:
    script_text_send(transport, client)
    with pytest.raises(TelegramTimeoutError, match="did not confirm"):
        messages.send(client, "1", "hi", timeout=0.3, allow_write=True)


def test_send_without_waiting_returns_the_pending_message(
    client: TelegramClient, transport: FakeTransport
) -> None:
    script_text_send(transport, client)
    assert messages.send(client, "1", "hi", wait=False, allow_write=True)["id"] == PENDING_ID


def test_a_reply_waits_too(client: TelegramClient, transport: FakeTransport) -> None:
    script_text_send(transport, client, sent())
    assert messages.reply(client, "1", 5, "yo", allow_write=True)["id"] == 10


def _script_forward(
    transport: FakeTransport, client: TelegramClient, *later: dict[str, Any]
) -> None:
    def _answer(request: dict[str, Any]) -> dict[str, Any]:
        for update in later:
            transport.add_update(update, client_id=client.client_id)
        return {
            "@type": "messages",
            "messages": [
                {"@type": "message", "id": 50, "chat_id": 2},
                {"@type": "message", "id": 51, "chat_id": 2},
            ],
        }

    transport.add_simple_response("getChat", {"@type": "chat", "id": 2})
    transport.add_response(lambda r: r.get("@type") == "forwardMessages", _answer)


def _forward_sent(old_id: int, new_id: int) -> dict[str, Any]:
    return {
        "@type": "updateMessageSendSucceeded",
        "old_message_id": old_id,
        "message": {"@type": "message", "id": new_id, "chat_id": 2},
    }


def test_forward_returns_each_copy_as_delivered(
    client: TelegramClient, transport: FakeTransport
) -> None:
    _script_forward(
        transport, client, _forward_sent(50, 60), _forward_sent(51, 61)
    )
    result = messages.forward(client, "2", "2", [5, 6], allow_write=True)
    assert [m["id"] for m in result["messages"]] == [60, 61]
    assert "failures" not in result


def test_forward_reports_partial_failures_instead_of_success(
    client: TelegramClient, transport: FakeTransport
) -> None:
    failed = {
        "@type": "updateMessageSendFailed",
        "old_message_id": 51,
        "message": {"@type": "message", "id": 51, "chat_id": 2},
        "error": {"@type": "error", "code": 403, "message": "CHAT_WRITE_FORBIDDEN"},
    }
    _script_forward(transport, client, _forward_sent(50, 60), failed)
    result = messages.forward(client, "2", "2", [5, 6], allow_write=True)
    assert [m["id"] for m in result["messages"]] == [60]
    assert result["failures"][0]["old_message_id"] == 51
    assert result["failures"][0]["error"]["code"] == 403


def test_forward_treats_a_permanent_deletion_as_a_failure(
    client: TelegramClient, transport: FakeTransport
) -> None:
    deleted = {
        "@type": "updateDeleteMessages",
        "chat_id": 2,
        "message_ids": [50, 51],
        "is_permanent": True,
    }
    _script_forward(transport, client, deleted)
    result = messages.forward(client, "2", "2", [5, 6], allow_write=True)
    assert result["messages"] == []
    assert {f["old_message_id"] for f in result["failures"]} == {50, 51}


def test_forward_raises_when_delivery_is_never_confirmed(
    client: TelegramClient, transport: FakeTransport
) -> None:
    _script_forward(transport, client)
    with pytest.raises(TelegramTimeoutError, match="did not confirm"):
        messages.forward(client, "2", "2", [5, 6], allow_write=True, timeout=0.3)


def test_forward_without_waiting_returns_the_pending_result(
    client: TelegramClient, transport: FakeTransport
) -> None:
    _script_forward(transport, client)
    result = messages.forward(client, "2", "2", [5, 6], allow_write=True, wait=False)
    assert [m["id"] for m in result["messages"]] == [50, 51]


def test_forward_with_no_result_is_not_a_success(
    client: TelegramClient, transport: FakeTransport
) -> None:
    """A null/empty forwarding result used to be reported as success."""
    from tdelegram.errors import TelegramError

    transport.add_simple_response("getChat", {"@type": "chat", "id": 2})
    transport.add_simple_response("forwardMessages", {"@type": "ok"})
    with pytest.raises(TelegramError, match="no messages"):
        messages.forward(client, "2", "2", [5], allow_write=True)
    transport._rules.clear()
    transport.add_simple_response("getChat", {"@type": "chat", "id": 2})
    transport.add_simple_response(
        "forwardMessages", {"@type": "messages", "messages": []}
    )
    with pytest.raises(TelegramError, match="empty message list"):
        messages.forward(client, "2", "2", [5], allow_write=True)


def test_an_unconfirmed_write_leaves_nothing_listening(
    client: TelegramClient, transport: FakeTransport
) -> None:
    """The watch comes off when the gate refuses, so a long-lived client does not
    pile up a handler for every send that was only previewed."""
    script_text_send(transport, client)
    before = len(client._subscriber.handlers)
    with pytest.raises(WriteConfirmationRequired):
        messages.send(client, "1", "hi")
    assert len(client._subscriber.handlers) == before
    with pytest.raises(TelegramTimeoutError):
        messages.send(client, "1", "hi", timeout=0.2, allow_write=True)
    assert len(client._subscriber.handlers) == before


def test_forward_null_slot_reports_the_original_source_id(client, transport) -> None:
    def answer(request: dict[str, Any]) -> dict[str, Any]:
        transport.add_update(_forward_sent(50, 60), client_id=client.client_id)
        return {"@type": "messages", "messages": [None, {"@type": "message", "id": 50}]}

    transport.add_response(lambda r: r["@type"] == "forwardMessages", answer)
    result = messages.forward(client, 1, 2, [5, 6], allow_write=True, timeout=1)
    assert [m["id"] for m in result["messages"]] == [60]
    assert [f["source_message_id"] for f in result["failures"]] == [5]


def test_cache_eviction_does_not_fail_a_forward(client, transport) -> None:
    deleted = {
        "@type": "updateDeleteMessages",
        "chat_id": 2,
        "message_ids": [50],
        "is_permanent": False,
        "from_cache": True,
    }
    _script_forward(transport, client, deleted, _forward_sent(50, 60), _forward_sent(51, 61))
    result = messages.forward(client, 1, 2, [5, 6], allow_write=True, timeout=1)
    assert [m["id"] for m in result["messages"]] == [60, 61]


@pytest.mark.parametrize("ids", [[], [6, 5], [5, 5], list(range(101))])
def test_forward_refuses_bad_batches_before_dispatch(client, transport, ids) -> None:
    with pytest.raises(ValueError, match="strictly increasing"):
        messages.forward(client, 1, 2, ids, allow_write=True)
    assert not transport.sent


def test_permanent_deletion_fails_a_send_without_waiting_for_timeout(client, transport) -> None:
    script_text_send(
        transport,
        client,
        {
            "@type": "updateDeleteMessages",
            "chat_id": CHAT_ID,
            "message_ids": [PENDING_ID],
            "is_permanent": True,
        },
    )
    from tdelegram.errors import TelegramError

    with pytest.raises(TelegramError, match="permanently deleted"):
        messages.send(client, "1", "hi", allow_write=True, timeout=1)
