"""Write gate over the generated registry. Lives at TelegramClient.call()."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from tdelegram.errors import ConfirmationRequired


@lru_cache(maxsize=1)
def _registry() -> dict[str, dict[str, str]]:
    path = Path(__file__).with_name("methods.json")
    try:
        return json.loads(path.read_text(encoding="utf-8"))  # type: ignore[no-any-return]
    except (OSError, json.JSONDecodeError):
        return {}


VALID_VERDICTS = frozenset({"read", "write", "destructive"})

# Methods through which a request can itself spend Telegram Stars, as opposed
# to merely naming a price someone else will later pay (the set*PaidMessage
# methods are deliberately absent: setting a price charges nobody yet).
_PAID_STAR_METHODS = frozenset(
    {
        "addOffer",
        "forwardMessages",
        "resendMessages",
        "sendGroupCallMessage",
        "sendInlineQueryResultMessage",
        "sendMessage",
        "sendMessageAlbum",
    }
)
_REFUND_METHODS = frozenset(
    {
        "allowUnpaidMessagesFromUser",
        "toggleDirectMessagesChatTopicCanSendUnpaidMessages",
    }
)


def _nonzero(value: Any) -> bool:
    """TDLib accepts numeric strings and integer flags. Only known zeros are free."""
    if isinstance(value, str):
        return value != "0"
    return value is not None and value != 0


_MAX_SPEND_SCAN_DEPTH = 32


def _spend_trigger(method: str, params: dict[str, Any] | None) -> str | None:
    """Why this particular request spends, or None when it does not.

    Bounded recursive scan: `paid_message_star_count` buried in a send's
    options, a nested paid-media content object, `allow_paid_broadcast`, or a
    refund flag all spend even though the method itself is an ordinary write.
    Zero amounts and absent flags spend nothing and keep the base verdict, so
    an ordinary unpaid message still needs only write approval.
    """
    if not params or (method not in _PAID_STAR_METHODS and method not in _REFUND_METHODS):
        return None

    def walk(value: Any, depth: int) -> str | None:
        if depth > _MAX_SPEND_SCAN_DEPTH:
            return "request nesting exceeds spend-inspection depth"
        if isinstance(value, dict):
            if value.get("@type") == "inputMessagePaidMedia":
                stars = value.get("star_count")
                if _nonzero(stars):
                    return "inputMessagePaidMedia.star_count is nonzero"
            for key, item in value.items():
                if key == "paid_message_star_count" and _nonzero(item):
                    return "paid_message_star_count is nonzero"
                if key == "allow_paid_broadcast" and _nonzero(item):
                    return "allow_paid_broadcast is true"
                if key == "refund_payments" and _nonzero(item) and method in _REFUND_METHODS:
                    return "refund_payments is true"
                found = walk(item, depth + 1)
                if found is not None:
                    return found
            return None
        if isinstance(value, (list, tuple)):
            for item in value:
                found = walk(item, depth + 1)
                if found is not None:
                    return found
        return None

    return walk(params, 0)


def verdict(method: str, params: dict[str, Any] | None = None) -> str:
    """Return read|write|destructive for a TDLib function. Fail closed.

    The verdict is for the exact request being sent: a write whose parameters
    spend Telegram Stars (`paid_message_star_count > 0`, `allow_paid_broadcast`,
    a paid refund) is effective-destructive even though the method alone would
    be a write. Every caller that computes a verdict -- the client gate, the
    CLI raw call, MCP launch policy, `describe` -- must pass the request here
    so authorization, previews and policy can never disagree.
    """
    reg = _registry()
    entry = reg.get(method)
    if entry is None:
        raise RuntimeError(f"Unknown TDLib method {method!r}: no registry verdict (fail closed).")
    base = str(entry["verdict"])
    if base not in VALID_VERDICTS:
        raise RuntimeError(f"Registry verdict for {method!r} is invalid: {base!r} (fail closed).")
    if base != "destructive" and _spend_trigger(method, params) is not None:
        return "destructive"
    return base


def reason(method: str, params: dict[str, Any] | None = None) -> str:
    trigger = _spend_trigger(method, params)
    if trigger is not None and verdict(method) != "destructive":
        return f"this request spends Telegram Stars: {trigger}"
    reg = _registry()
    entry = reg.get(method, {})
    return str(entry.get("reason", ""))


def needs_confirmation(method: str, params: dict[str, Any] | None = None) -> bool:
    return verdict(method, params) in ("write", "destructive")


def is_destructive(method: str, params: dict[str, Any] | None = None) -> bool:
    return verdict(method, params) == "destructive"


def preview_request(method: str, params: dict[str, object]) -> dict[str, object]:
    return {
        "@type": method,
        "verdict": verdict(method, params),
        "reason": reason(method, params),
        "params": redact_preview(params),
    }


_SECRET_KEY_MARKERS = ("password", "secret", "api_hash", "database_encryption_key", "token")
_SECRET_KEYS = frozenset({"code", "recovery_code", "new_hint"})


_URL_USERINFO_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s:@]+(?::[^/\s@]*)?@"
)
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:secret|pass|password|token|api_hash|key)=)[^&\s'\"]+",
    re.IGNORECASE,
)


def _scrub_text(value: str) -> str:
    # URL userinfo and secret-bearing query parameters never belong in a preview.
    value = _URL_USERINFO_RE.sub(r"\1***@", value)
    value = _QUERY_SECRET_RE.sub(r"\1***", value)
    return value


def redact_preview(value: Any) -> Any:
    """A deep copy of a would-be request with credentials removed.

    Confirmation previews are printed to a terminal and handed to an MCP
    agent, so they must never carry proxy passwords, API hashes, database
    keys, account passwords or one-time codes -- at any nesting level.
    Non-secret parts (server, port, chat, ids) stay, so the preview still
    shows what will happen.
    """
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).casefold()
            if lowered in _SECRET_KEYS or any(m in lowered for m in _SECRET_KEY_MARKERS):
                out[key] = "***"
            else:
                out[key] = redact_preview(item)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_preview(item) for item in value]
    if isinstance(value, str):
        return _scrub_text(value)
    return value


def confirmation_body(exc: ConfirmationRequired) -> dict[str, Any]:
    """What a gated call would do, for a person to judge before approving it.

    The CLI prints this to stderr and an MCP tool returns it as its result, so
    both show the same thing. A request that does not match TDLib's schema is
    flagged, because TDLib would run it with the unmatched fields silently
    dropped: approving the preview would approve something other than what it
    shows.
    """
    from tdelegram import schema

    body: dict[str, Any] = {
        "method": exc.method,
        "verdict": exc.verdict,
        "reason": reason(exc.method, exc.preview),
        "preview": redact_preview(exc.preview),
    }
    try:
        problems = schema.validate(exc.preview)
    except RuntimeError:
        problems = []
    if problems:
        body["schema_problems"] = problems
    return body
