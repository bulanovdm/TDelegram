"""Safety gate: every path through TelegramClient.call, including raw call."""

from __future__ import annotations

import json

import pytest

from tdelegram import safety
from tdelegram.errors import DestructiveConfirmationRequired, WriteConfirmationRequired


def test_reads_pass_without_confirmation(client: object) -> None:
    from tdelegram.client import TelegramClient

    assert isinstance(client, TelegramClient)
    result = client.call("getMe", {})
    assert result["@type"] == "ok"


def test_write_requires_confirmation(client: object) -> None:
    from tdelegram.client import TelegramClient

    assert isinstance(client, TelegramClient)
    with pytest.raises(WriteConfirmationRequired):
        client.call("sendMessage", {"chat_id": 1})


def test_destructive_requires_confirmation(client: object) -> None:
    from tdelegram.client import TelegramClient

    assert isinstance(client, TelegramClient)
    with pytest.raises(DestructiveConfirmationRequired):
        client.call("deleteChatHistory", {"chat_id": 1})


def test_raw_call_bypass_closed(client: object) -> None:
    """The raw escape hatch must gate too, or it is a way around the gate."""
    from tdelegram.client import TelegramClient

    assert isinstance(client, TelegramClient)
    with pytest.raises(DestructiveConfirmationRequired):
        client.call("deleteChatHistory", {"chat_id": 1, "remove_from_chat_list": True})


def test_verdicts_match_plan() -> None:
    assert safety.verdict("getMessageLink") == "read"
    assert safety.verdict("searchPublicChat") == "read"
    assert safety.verdict("openChat") == "read"
    assert safety.verdict("downloadFile") == "read"
    assert safety.verdict("loadChats") == "read"
    # Effects another person can see are writes everywhere, not just in MCP.
    for method in (
        "viewMessages",
        "openMessageContent",
        "openStory",
        "openSponsoredChat",
        "viewSponsoredChat",
        "viewVideoMessageAdvertisement",
    ):
        assert safety.verdict(method) == "write", method
    # Irreversible spending is destructive, not a plain write.
    for method in (
        "giftPremiumWithStars",
        "refundStarPayment",
        "buyGiftUpgrade",
        "upgradeGift",
        "launchPrepaidGiveaway",
        "addPendingPaidMessageReaction",
        "commitPendingPaidMessageReactions",
        "sendGiftPurchaseOffer",
    ):
        assert safety.verdict(method) == "destructive", method


def test_a_request_that_spends_is_destructive_however_ordinary_its_method() -> None:
    paid = {"options": {"@type": "messageSendOptions", "paid_message_star_count": 5}}
    assert safety.verdict("sendMessage", paid) == "destructive"
    assert "spends" in safety.reason("sendMessage", paid)
    free = {"options": {"@type": "messageSendOptions", "paid_message_star_count": 0}}
    assert safety.verdict("sendMessage", free) == "write"
    broadcast = {"options": {"@type": "messageSendOptions", "allow_paid_broadcast": True}}
    assert safety.verdict("sendMessage", broadcast) == "destructive"
    assert safety.verdict("forwardMessages", {"paid_message_star_count": 3}) == "destructive"
    assert safety.verdict("resendMessages", {"paid_message_star_count": 3}) == "destructive"
    nested = {
        "input_message_content": {
            "@type": "inputMessagePhoto",
            "photo": {"@type": "inputFileId", "id": 1},
        },
        "options": {"@type": "messageSendOptions"},
    }
    assert safety.verdict("sendMessage", nested) == "write"
    paid_media = {
        "input_message_content": {
            "@type": "inputMessagePaidMedia",
            "star_count": 10,
            "media": [],
        }
    }
    assert safety.verdict("sendMessage", paid_media) == "destructive"
    assert (
        safety.verdict("allowUnpaidMessagesFromUser", {"refund_payments": True})
        == "destructive"
    )
    assert (
        safety.verdict("allowUnpaidMessagesFromUser", {"refund_payments": False}) == "write"
    )
    # Setting a price others will pay is not itself spending.
    assert safety.verdict("setChatPaidMessageStarCount", {"paid_message_star_count": 5}) == "write"


def test_params_cannot_override_the_gated_method(client: object, transport: object) -> None:
    """Regression: params' @type overwrote the gated method on the wire."""
    from tdelegram.client import TelegramClient

    assert isinstance(client, TelegramClient)
    with pytest.raises(ValueError, match="refusing to authorize"):
        client.call(
            "getMe", {"@type": "deleteChatHistory", "chat_id": 1, "remove_from_chat_list": True}
        )
    sent = [req.get("@type") for _, req in transport.sent]  # type: ignore[attr-defined]
    assert "deleteChatHistory" not in sent
    # A matching @type is harmless, and nested @type objects are untouched.
    assert client.call("getMe", {"@type": "getMe"})["@type"] == "ok"
    client.call(
        "sendMessage",
        {
            "chat_id": 1,
            "input_message_content": {
                "@type": "inputMessageText",
                "text": {"@type": "formattedText", "text": "x", "entities": []},
            },
        },
        allow_write=True,
    )


def test_send_request_is_handshake_only(client: object) -> None:
    from tdelegram.client import TelegramClient

    assert isinstance(client, TelegramClient)
    with pytest.raises(ValueError, match="authentication handshake"):
        client.send_request({"@type": "getMe"})
    with pytest.raises(ValueError, match="authentication handshake"):
        client.send_request({"@type": "deleteChatHistory", "chat_id": 1})
    assert client.send_request({"@type": "getAuthorizationState"})["@type"] == "ok"


def test_iter_own_messages_rejects_a_nonpositive_maximum(
    client: object, transport: object
) -> None:
    from tdelegram.api import messages
    from tdelegram.client import TelegramClient

    assert isinstance(client, TelegramClient)
    with pytest.raises(ValueError, match="positive"):
        list(messages.iter_own_messages(client, "5", maximum=0))
    sent = [req.get("@type") for _, req in transport.sent]  # type: ignore[attr-defined]
    assert "searchChatMessages" not in sent and "deleteMessages" not in sent


def test_confirmation_preview_redacts_credentials() -> None:
    from tdelegram.errors import WriteConfirmationRequired

    request = {
        "@type": "addProxy",
        "enable": True,
        "proxy": {
            "@type": "proxy",
            "server": "127.0.0.1",
            "port": 9050,
            "type": {
                "@type": "proxyTypeSocks5",
                "username": "someone",
                "password": "hunter2",
                "secret": "mtproto-secret",
            },
        },
    }
    body = safety.confirmation_body(WriteConfirmationRequired("addProxy", request))
    shown = json.dumps(body)
    assert "hunter2" not in shown and "mtproto-secret" not in shown
    assert "127.0.0.1" in shown and '"***"' in shown
    for method in (
        "logOut",
        "deleteAccount",
        "terminateAllOtherSessions",
        "deleteChatHistory",
        "banChatMember",
    ):
        assert safety.verdict(method) == "destructive"


def test_unknown_method_fails_closed(client: object) -> None:
    from tdelegram.client import TelegramClient

    assert isinstance(client, TelegramClient)
    with pytest.raises(RuntimeError, match="fail closed"):
        client.call("definitelyNotATdlibMethod", {})


def test_cli_raw_call_preview_and_exit_nonzero() -> None:
    """Regression: `call --request deleteChatHistory` without --yes previews, exits != 0."""
    from typer.testing import CliRunner

    from tdelegram.cli.main import app

    runner = CliRunner()
    result = runner.invoke(
        app,
        ["call", "--request", json.dumps({"@type": "deleteChatHistory", "chat_id": 1})],
    )
    assert result.exit_code != 0
    combined = (result.output or "") + (result.stderr or "")
    assert "Preview" in combined or "preview" in combined or "confirmation" in combined.lower()


@pytest.mark.parametrize(
    "method,params",
    [
        (
            "sendMessage",
            {"options": {"@type": "messageSendOptions", "paid_message_star_count": "7"}},
        ),
        (
            "sendMessageAlbum",
            {"options": {"@type": "messageSendOptions", "allow_paid_broadcast": 1}},
        ),
        ("allowUnpaidMessagesFromUser", {"refund_payments": 1}),
        ("resendMessages", {"paid_message_star_count": "25"}),
        ("sellGift", {"received_gift_id": "1"}),
        ("craftGift", {"received_gift_ids": ["1", "2"]}),
    ],
)
def test_spending_cannot_use_ordinary_write_approval(client, transport, method, params) -> None:
    from tdelegram import schema

    assert not schema.validate({"@type": method, **params})
    with pytest.raises(DestructiveConfirmationRequired):
        client.call(method, params, allow_write=True)
    assert not transport.sent


def test_free_string_amount_and_viewer_price_remain_ordinary_writes() -> None:
    assert safety.verdict("sendMessage", {"options": {"paid_message_star_count": "0"}}) == "write"
    assert safety.verdict("startLiveStory", {"paid_message_star_count": 1}) == "write"


def test_recovery_is_not_an_ungated_login_step(client) -> None:
    with pytest.raises(ValueError, match="authentication handshake"):
        client.send_request({"@type": "recoverAuthenticationPassword"})


@pytest.mark.parametrize("request_flags", [{}, {"revoke": False}, {"revoke": 0}])
def test_raw_local_delete_cannot_revoke_in_a_channel(client, transport, request_flags) -> None:
    transport.add_simple_response(
        "getChat",
        {"@type": "chat", "id": 5, "type": {"@type": "chatTypeSupergroup", "is_channel": True}},
    )
    with pytest.raises(ValueError, match="always deleted for everyone"):
        client.call(
            "deleteMessages",
            {"chat_id": 5, "message_ids": [1], **request_flags},
            allow_write=True,
            allow_destructive=True,
        )
    assert all(r["@type"] != "deleteMessages" for _, r in transport.sent)


@pytest.mark.parametrize(
    "chat,properties",
    [
        ({}, {}),
        ({"type": {"@type": "chatTypePrivate"}, "can_be_deleted_only_for_self": False}, {}),
        ({"type": {"@type": "chatTypePrivate"}}, {}),
        (
            {"type": {"@type": "chatTypePrivate"}},
            {"@type": "messageProperties", "can_be_deleted_only_for_self": False},
        ),
    ],
)
def test_missing_or_denied_delete_permissions_fail_closed(client, transport, chat, properties):
    from tdelegram.api import messages

    transport.add_simple_response("getChat", {"@type": "chat", "id": 42, **chat})
    transport.add_simple_response("getMessageProperties", properties)
    with pytest.raises(ValueError):
        messages.delete(client, 42, [10], revoke=False, allow_write=True, allow_destructive=True)
    assert all(r["@type"] != "deleteMessages" for _, r in transport.sent)


def test_preview_does_not_expose_recovery_or_login_credentials() -> None:
    params = {"recovery_code": "123456", "new_password": "sample", "new_hint": "hint text"}
    assert set(safety.preview_request("recoverPassword", params)["params"].values()) == {"***"}


def test_gate_snapshots_nested_payment_options(client, transport, monkeypatch) -> None:
    options = {"@type": "messageSendOptions", "paid_message_star_count": 0}
    original = safety.verdict

    def change_after_check(method, params):
        verdict = original(method, params)
        options["paid_message_star_count"] = 100
        return verdict

    monkeypatch.setattr(safety, "verdict", change_after_check)
    client.call("sendMessage", {"options": options}, allow_write=True)
    assert transport.sent[-1][1]["options"]["paid_message_star_count"] == 0


def test_spend_trigger_fails_closed_past_depth_limit() -> None:
    deep: dict[str, object] = {"paid_message_star_count": 0}
    for _ in range(35):
        deep = {"nested": deep}
    assert safety.verdict("sendMessage", deep) == "destructive"
    assert "depth" in safety.reason("sendMessage", deep)


def test_preview_redacts_url_passwords_containing_colons() -> None:
    redacted = safety.redact_preview({"url": "socks5://alice:p:a:s:s@1.2.3.4:1080"})
    assert "p:a:s:s" not in redacted["url"]
    assert redacted["url"] == "socks5://***@1.2.3.4:1080"


def test_snapshot_rejects_cyclic_and_over_deep_params(client: object) -> None:
    from tdelegram.client import TelegramClient

    assert isinstance(client, TelegramClient)
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    with pytest.raises(ValueError, match="maximum depth"):
        client.call("getMe", cyclic)


@pytest.mark.parametrize(
    "method,params",
    [
        ("getManagedBotToken", {"bot_user_id": 1, "revoke": True}),
        ("upgradeBasicGroupChatToSupergroupChat", {"chat_id": 1}),
        ("setBusinessAccountUsername", {"business_connection_id": "c", "username": "u"}),
    ],
)
def test_newly_promoted_destructive_methods_are_gated(client, transport, method, params) -> None:
    with pytest.raises(DestructiveConfirmationRequired):
        client.call(method, params, allow_write=True)
    assert not transport.sent

