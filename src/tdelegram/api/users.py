"""Users: lookup, own account, full info, user search."""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Iterable
from typing import Any

from tdelegram import normalize
from tdelegram.client import TelegramClient
from tdelegram.errors import TelegramError

_INT_RE = re.compile(r"-?\d+")

# One entry per distinct sender, evicted oldest-first: an export holds a
# SenderNames for the whole walk, and an uncapped cache made that walk
# O(senders) in memory whatever the page discipline elsewhere.
SENDER_CACHE_SIZE = 512


class SenderNames:
    """Display names for message senders, looked up once each per walk.

    A record's `sender_id` alone leaves every reader -- a person, an agent, a
    screen reader -- to resolve ids by hand. TDLib already holds the sender of
    every message it has loaded, so each lookup is local.
    """

    def __init__(self, client: TelegramClient) -> None:
        self._client = client
        self._cache: OrderedDict[tuple[Any, Any], str | None] = OrderedDict()

    def _store(self, key: tuple[Any, Any], value: str | None) -> None:
        self._cache[key] = value
        self._cache.move_to_end(key)
        while len(self._cache) > SENDER_CACHE_SIZE:
            self._cache.popitem(last=False)

    def seed_chat(self, chat_id: int, title: str | None) -> None:
        """Pre-populate a chat's display title so posts from it avoid a getChat RPC."""
        self._store(("messageSenderChat", chat_id), str(title) if title else None)

    def prefetch(self, messages: Iterable[dict[str, Any]]) -> None:
        """Resolve all uncached senders across `messages` in one pipelined batch."""
        missing_keys: list[tuple[Any, Any]] = []
        missing_set: set[tuple[Any, Any]] = set()
        requests: list[tuple[str, dict[str, Any] | None]] = []
        for message in messages:
            sender = message.get("sender_id")
            if not isinstance(sender, dict):
                continue
            kind = sender.get("@type")
            if kind == "messageSenderUser":
                ident = sender.get("user_id")
                if not isinstance(ident, int) or isinstance(ident, bool):
                    continue
                key = (kind, ident)
                if key in self._cache:
                    self._cache.move_to_end(key)
                    continue
                if key in missing_set:
                    continue
                missing_set.add(key)
                missing_keys.append(key)
                requests.append(("getUser", {"user_id": ident}))
            elif kind == "messageSenderChat":
                ident = sender.get("chat_id")
                if not isinstance(ident, int) or isinstance(ident, bool):
                    continue
                key = (kind, ident)
                if key in self._cache:
                    self._cache.move_to_end(key)
                    continue
                if key in missing_set:
                    continue
                missing_set.add(key)
                missing_keys.append(key)
                requests.append(("getChat", {"chat_id": ident}))
        if not requests:
            return
        results = self._client.call_batch_tolerant(requests)
        for key, res in zip(missing_keys, results, strict=True):
            if res is None:
                value: str | None = None
            elif key[0] == "messageSenderUser":
                value = normalize.display_name(res)
            else:
                value = str(res["title"]) if res.get("title") else None
            self._store(key, value)

    def __call__(self, sender: dict[str, Any] | None) -> str | None:
        if not sender:
            return None
        kind = sender.get("@type")
        key = (kind, sender.get("user_id", sender.get("chat_id")))
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        value = self._lookup(sender)
        self._store(key, value)
        return value

    def _lookup(self, sender: dict[str, Any]) -> str | None:
        try:
            if sender.get("@type") == "messageSenderUser":
                user = self._client.call("getUser", {"user_id": sender.get("user_id")})
                return normalize.display_name(user)
            if sender.get("@type") == "messageSenderChat":
                chat = self._client.call("getChat", {"chat_id": sender.get("chat_id")})
                return str(chat["title"]) if chat.get("title") else None
        except TelegramError:
            return None
        return None

    def label(self, record: dict[str, Any]) -> dict[str, Any]:
        """Add `sender_name` to a message record, in place, and return it."""
        record["sender_name"] = self(record.get("sender_id"))
        return record


def get_user(client: TelegramClient, user_id: int) -> dict[str, Any]:
    return normalize.user_record(client.call("getUser", {"user_id": user_id}))


def resolve_user_id(client: TelegramClient, user_ref: str) -> int:
    """A user id from a numeric id, `@username`, or `me`."""
    from tdelegram.api.chats import resolve

    value = user_ref.strip()
    if _INT_RE.fullmatch(value):
        return int(value)
    chat = resolve(client, value)
    user_id = (chat.get("type") or {}).get("user_id")
    if not isinstance(user_id, int):
        raise ValueError(f"{user_ref!r} is not a user: it names a group or a channel.")
    return user_id


def me(client: TelegramClient) -> dict[str, Any]:
    return normalize.user_record(client.call("getMe", {}))


def full_info(client: TelegramClient, user_id: int) -> dict[str, Any]:
    return client.call("getUserFullInfo", {"user_id": user_id})


def search_users(client: TelegramClient, query: str, *, limit: int = 20) -> dict[str, Any]:
    if limit < 1:
        raise ValueError(f"limit must be positive, got {limit!r}.")
    return client.call("searchContacts", {"query": query, "limit": limit})
