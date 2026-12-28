"""Pagination discipline for TDLib's cursor-based history endpoints.

Per-page dedup sets, "no fresh items -> stop", stop_after_page so an
out-of-window item ends the walk after finishing its page, and
cursor-didn't-advance guards. Generator streaming end to end keeps
`--all` constant-memory.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from tdelegram.client import TelegramClient

PageFn = Callable[[int], tuple[list[dict[str, Any]], int | None]]
"""Fetch one page from a cursor. Returns (items, next_cursor)."""


def paginate_pages(
    fetch: PageFn,
    *,
    maximum: int | None = None,
    stop_when: Callable[[dict[str, Any]], bool] | None = None,
    start: int = 0,
) -> Iterator[list[dict[str, Any]]]:
    """Walk pages from `start` (0: the newest end), yielding each deduplicated page slice.

    Dedup is in-page plus against the previous page only, so a walk holds
    O(page) identities no matter how long it runs -- the seen-set used to
    grow by one entry per item for the whole walk (and duplicates within a
    single page slipped through, because identities were only added to the
    set after the fresh list was built). Real cursors are monotonic and
    pages overlap only at the boundary, which the previous-page set covers;
    the cursor-advance guard below stops a walk whose pages stop moving.
    """
    if maximum is not None and maximum <= 0:
        raise ValueError(f"maximum must be positive, got {maximum!r}.")
    previous: set[Any] = set()
    yielded = 0
    cursor = start
    while True:
        items, next_cursor = fetch(cursor)
        if not items:
            return
        fresh: list[dict[str, Any]] = []
        current_page: set[Any] = set()
        for item in items:
            identity = _identity(item)
            if identity in current_page:
                continue
            current_page.add(identity)
            if identity not in previous:
                fresh.append(item)
        if not fresh:
            return
        stop_after_page = False
        batch: list[dict[str, Any]] = []
        for item in fresh:
            if stop_when is not None and stop_when(item):
                stop_after_page = True
                continue
            batch.append(item)
            yielded += 1
            if maximum is not None and yielded >= maximum:
                yield batch
                return
        if batch:
            yield batch
        previous = current_page
        if stop_after_page:
            return
        if next_cursor is None or next_cursor == cursor or next_cursor == 0:
            return
        cursor = next_cursor


def paginate(
    fetch: PageFn,
    *,
    maximum: int | None = None,
    stop_when: Callable[[dict[str, Any]], bool] | None = None,
    start: int = 0,
) -> Iterator[dict[str, Any]]:
    """Walk pages from `start` (0: the newest end) until the cursor gives out."""
    for page in paginate_pages(fetch, maximum=maximum, stop_when=stop_when, start=start):
        yield from page


def _identity(item: dict[str, Any]) -> Any:
    return item.get("id", id(item))


def history_pages(
    client: TelegramClient,
    chat_id: int,
    *,
    limit: int = 100,
    topic_id: int | None = None,
    topic_kind: str = "forum",
    only_local: bool = False,
) -> PageFn:
    """PageFn over a chat's history, or over one forum topic's.

    A forum `topic_id` goes to getForumTopicHistory server-side -- fetching
    the whole chat and filtering locally (the only alternative through
    getChatHistory, which has no topic parameter) scans every message in
    every topic to find a sparse topic's. With `only_local` there is no
    topic endpoint to ask, so the plain history walk is used and the
    caller filters; that limitation is the caller's to know about.
    """
    if not 1 <= limit <= 100:
        raise ValueError(f"limit must be between 1 and 100, got {limit!r}.")
    if topic_id is not None and topic_kind != "forum":
        raise ValueError(f"history_pages pages forum topics only, not {topic_kind!r} topics.")

    def _fetch(cursor: int) -> tuple[list[dict[str, Any]], int | None]:
        if topic_id is not None and topic_kind == "forum" and not only_local:
            result = client.call(
                "getForumTopicHistory",
                {
                    "chat_id": chat_id,
                    "forum_topic_id": topic_id,
                    "from_message_id": cursor,
                    "offset": 0,
                    "limit": limit,
                },
            )
        else:
            result = client.call(
                "getChatHistory",
                {
                    "chat_id": chat_id,
                    "from_message_id": cursor,
                    "offset": 0,
                    "limit": limit,
                    "only_local": only_local,
                },
            )
        messages = result.get("messages", [])
        if not messages:
            return [], None
        last = messages[-1].get("id")
        nxt = last if isinstance(last, int) and last != cursor else None
        return messages, nxt

    return _fetch


def search_pages(
    client: TelegramClient,
    chat_id: int,
    query: str,
    *,
    limit: int = 100,
    sender_id: int | None = None,
    topic_id: int | None = None,
    topic_kind: str = "forum",
) -> PageFn:
    from tdelegram.api.topics import topic_object

    def _fetch(cursor: int) -> tuple[list[dict[str, Any]], int | None]:
        sender = {"@type": "messageSenderUser", "user_id": sender_id} if sender_id else None
        result = client.call(
            "searchChatMessages",
            {
                "chat_id": chat_id,
                "topic_id": topic_object(topic_id, topic_kind),
                "query": query,
                "sender_id": sender,
                "from_message_id": cursor,
                "offset": 0,
                "limit": limit,
                "filter": None,
            },
        )
        messages = result.get("messages", [])
        if not messages:
            return [], None
        nxt = result.get("next_from_message_id")
        if not isinstance(nxt, int) or nxt == 0 or nxt == cursor:
            # 0 (or a missing/non-int cursor) is the server's "no more
            # results" sentinel. Inventing a cursor from the last item --
            # as this used to -- kept fetching past the end of the result
            # set it had just been handed.
            return messages, None
        return messages, nxt

    return _fetch
