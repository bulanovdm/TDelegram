"""Live update stream."""

from __future__ import annotations

import queue
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from typing import Any

from tdelegram import normalize
from tdelegram.client import TelegramClient
from tdelegram.errors import TelegramError
from tdelegram.loop import _BoundedUpdateQueue

_SEEN_CACHE_SIZE = 4096
_TITLE_CACHE_SIZE = 512


class MessageWatch:
    """New-message updates on their own subscription, from the moment it opens.

    The client's shared update queue has one reader at a time, and anything
    buffered in it dates from before this watch existed. A watch subscribes
    first -- before filters are resolved or chats opened -- so arrivals
    during that setup are captured on its own queue instead of racing the
    shared one, and a backlog update delivered late cannot masquerade as new.
    """

    def __init__(self, client: TelegramClient) -> None:
        self._events = _BoundedUpdateQueue(maxsize=_SEEN_CACHE_SIZE)
        self._seen: OrderedDict[tuple[Any, Any], None] = OrderedDict()
        self._lock = threading.Lock()
        self._subscription = client.on_update(self._offer)

    def _offer(self, event: dict[str, Any]) -> None:
        if event.get("@type") != "updateNewMessage":
            return
        message = event.get("message") or {}
        key = (message.get("chat_id"), message.get("id"))
        with self._lock:
            if key in self._seen:
                return
            self._seen[key] = None
            while len(self._seen) > _SEEN_CACHE_SIZE:
                self._seen.popitem(last=False)
        self._events.put_drop_oldest(event)

    def seed_from_shared_queue(self, client: TelegramClient) -> None:
        """Offer whatever the shared queue already holds (dispatched before
        this subscription existed) without duplicating live arrivals, which
        the handler has already offered from the same dispatch."""
        while True:
            event = client.next_update(timeout=0)
            if event is None:
                return
            self._offer(event)

    def next(self, timeout: float) -> dict[str, Any] | None:
        try:
            return self._events.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        self._subscription.unsubscribe()

    def __enter__(self) -> MessageWatch:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def follow(client: TelegramClient, *, timeout: float = 3600.0) -> Iterator[dict[str, Any]]:
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        event = client.next_update(timeout=min(1.0, remaining))
        if event is None:
            continue
        yield event


def follow_filtered(
    client: TelegramClient, types: list[str], *, timeout: float = 3600.0
) -> Iterator[dict[str, Any]]:
    for event in follow(client, timeout=timeout):
        if not types or event.get("@type") in types:
            yield event


def watch_messages(
    client: TelegramClient,
    *,
    chat_ids: set[int] | None = None,
    terms: list[str] | None = None,
    pattern: str | None = None,
    sender_id: int | None = None,
    include_outgoing: bool = False,
    timeout: float | None = None,
    count: int | None = None,
    watch: MessageWatch | None = None,
) -> Iterator[dict[str, Any]]:
    """New messages as they arrive, as records, filtered.

    `terms` match when any one appears, case-insensitively -- an alert list is
    a set of alternatives -- and `pattern` is a regular expression, also
    case-insensitive. The account's own messages are left out unless asked
    for. Stops after `timeout` seconds or `count` matches, whichever is first.

    Each chat in `chat_ids` is opened for the duration: TDLib receives every
    update of a supergroup or channel only while the chat is open, so an alert
    on a busy channel could otherwise arrive late or not at all. Opening marks
    nothing read -- only viewMessages does.

    Arrival capture runs on a MessageWatch subscribed before any chat is
    opened (pass one in to subscribe even earlier -- before resolving the
    filters -- or one is opened here), so arrivals during setup are kept
    on its own queue rather than racing the client's shared one.
    """
    from tdelegram.api.users import SenderNames

    if count is not None and count <= 0:
        raise ValueError(f"count must be positive, got {count!r}.")
    if timeout is not None and timeout <= 0:
        raise ValueError(f"timeout must be positive, got {timeout!r}.")
    if pattern:
        try:
            regex: re.Pattern[str] | None = re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Invalid match pattern: {exc}") from None
    else:
        regex = None
    folded = [term.casefold() for term in terms or []]
    names = SenderNames(client)
    titles: OrderedDict[int, str | None] = OrderedDict()
    deadline = None if timeout is None else time.monotonic() + timeout
    opened: list[int] = []
    matched = 0
    own_watch = watch is None
    if own_watch:
        # A watch opened here (the CLI's) is the consumer the shared queue
        # backlog was waiting for, so seed from it; a passed-in watch was
        # subscribed before its caller's setup and takes nothing from there.
        watch = MessageWatch(client)
        watch.seed_from_shared_queue(client)
    assert watch is not None
    try:
        # Opened inside the try and recorded only once open, so if one fails
        # to open, the ones opened before it are still closed.
        for watched in sorted(chat_ids or ()):
            client.call("openChat", {"chat_id": watched})
            opened.append(watched)
        while True:
            if deadline is None:
                step = 0.5
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                step = min(0.5, remaining)
            event = watch.next(timeout=step)
            if event is None:
                continue
            message = event.get("message") or {}
            chat_id = message.get("chat_id")
            if message.get("is_outgoing") and not include_outgoing:
                continue
            if chat_ids and chat_id not in chat_ids:
                continue
            sender = (message.get("sender_id") or {}).get("user_id")
            if sender_id is not None and sender != sender_id:
                continue
            text = normalize.message_text(message)
            if folded:
                text_folded = text.casefold()
                if not any(term in text_folded for term in folded):
                    continue
            if regex is not None and not regex.search(text):
                continue
            chat_title: str | None = None
            if isinstance(chat_id, int):
                if chat_id in titles:
                    titles.move_to_end(chat_id)
                else:
                    try:
                        titles[chat_id] = client.call("getChat", {"chat_id": chat_id}).get("title")
                    except TelegramError:
                        titles[chat_id] = None
                    while len(titles) > _TITLE_CACHE_SIZE:
                        titles.popitem(last=False)
                chat_title = titles[chat_id]
                names.seed_chat(chat_id, chat_title)
            record = names.label(normalize.message_record(message))
            record["chat_title"] = chat_title
            yield record
            matched += 1
            if count is not None and matched >= count:
                return
    finally:
        for watched in opened:
            try:
                client.call("closeChat", {"chat_id": watched})
            except TelegramError:
                pass
        if own_watch:
            watch.close()
