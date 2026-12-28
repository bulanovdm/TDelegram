"""Search: in-chat, global, and public chat lookup."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator
from typing import Any

from tdelegram import normalize
from tdelegram.api.chats import resolve_id
from tdelegram.api.users import SenderNames
from tdelegram.client import TelegramClient
from tdelegram.dates import parse_date
from tdelegram.paging import paginate_pages, search_pages

_GLOBAL_SEEN_LIMIT = 10_000


def search_messages(
    client: TelegramClient,
    query: str,
    *,
    chat_ref: str | None = None,
    limit: int = 20,
    from_message_id: int = 0,
    chat_list: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One page of results, in one chat or across all of them.

    The two searches page differently: in a chat by message id, globally by an
    opaque `next_offset` string. Global search used to send `offset: 0` and a
    `from_message_id` it does not have, and TDLib refuses a number where the
    schema says string, so it never returned anything. `chat_list` scopes a
    global search to one list (main/archive); omitted searches all of them.
    """
    if not 1 <= limit <= 100:
        raise ValueError(f"limit must be between 1 and 100, got {limit!r}.")
    if chat_ref is not None:
        return client.call(
            "searchChatMessages",
            {
                "chat_id": resolve_id(client, chat_ref),
                "query": query,
                "from_message_id": from_message_id,
                "limit": limit,
            },
        )
    params: dict[str, Any] = {"query": query, "offset": "", "limit": limit}
    if chat_list is not None:
        params["chat_list"] = chat_list
    return client.call("searchMessages", params)


def search_public_chats(client: TelegramClient, query: str) -> dict[str, Any]:
    return client.call("searchPublicChats", {"query": query})


def iter_global_search(
    client: TelegramClient,
    query: str,
    *,
    maximum: int | None = None,
    since: str | int | None = None,
    until: str | int | None = None,
) -> Iterator[dict[str, Any]]:
    """Normalized results from every chat, newest first, within an optional window."""
    if maximum is not None and maximum <= 0:
        raise ValueError(f"maximum must be positive, got {maximum!r}.")
    params: dict[str, Any] = {"query": query, "limit": 100}
    since_ts = since if isinstance(since, int) else parse_date(since)
    # A date alone means through the end of that day, not its first second.
    until_ts = until if isinstance(until, int) else parse_date(until, end_of_day=True)
    if since_ts is not None:
        params["min_date"] = since_ts
    if until_ts is not None:
        params["max_date"] = until_ts
    names = SenderNames(client)
    offset = ""
    seen: OrderedDict[tuple[Any, Any], None] = OrderedDict()
    yielded = 0
    while True:
        result = client.call("searchMessages", {**params, "offset": offset})
        messages: list[dict[str, Any]] = result.get("messages", [])
        # Message ids are only unique per chat, so dedup on the pair -- added
        # as the fresh list is built, or duplicates within one page pass.
        fresh = []
        for m in messages:
            key = (m.get("chat_id"), m.get("id"))
            if key not in seen:
                seen[key] = None
                while len(seen) > _GLOBAL_SEEN_LIMIT:
                    seen.popitem(last=False)
                fresh.append(m)
        if not fresh:
            return
        if maximum is not None:
            fresh = fresh[: maximum - yielded]
        names.prefetch(fresh)
        for message in fresh:
            yield names.label(normalize.message_record(message))
            yielded += 1
            if maximum is not None and yielded >= maximum:
                return
        nxt = result.get("next_offset")
        if not isinstance(nxt, str) or not nxt or nxt == offset:
            return
        offset = nxt


def iter_chat_search(
    client: TelegramClient,
    chat_ref: str,
    query: str,
    *,
    sender_id: int | None = None,
    topic_id: int | None = None,
    maximum: int | None = None,
) -> Iterator[dict[str, Any]]:
    """Server-side search inside one chat, as the same records `chat history` yields."""
    names = SenderNames(client)
    fetch = search_pages(
        client, resolve_id(client, chat_ref), query, sender_id=sender_id, topic_id=topic_id
    )
    for page in paginate_pages(fetch, maximum=maximum):
        names.prefetch(page)
        for message in page:
            yield names.label(normalize.message_record(message))
