"""Forum topics and threads, including the careful offset-triple pagination."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from tdelegram.client import TelegramClient


def topic_object(topic_id: int | None, topic_kind: str = "forum") -> dict[str, Any] | None:
    if topic_id is None:
        return None
    if topic_kind == "thread":
        return {"@type": "messageTopicThread", "message_thread_id": topic_id}
    if topic_kind == "direct":
        return {"@type": "messageTopicDirectMessages", "direct_messages_chat_topic_id": topic_id}
    return {"@type": "messageTopicForum", "forum_topic_id": topic_id}


def list_topics(
    client: TelegramClient,
    chat_ref: str,
    *,
    limit: int = 100,
    offset_date: int = 0,
    offset_message_id: int = 0,
    offset_topic_id: int = 0,
) -> dict[str, Any]:
    from tdelegram.api.chats import resolve_id

    if not 1 <= limit <= 100:
        raise ValueError(f"limit must be between 1 and 100, got {limit!r}.")
    return client.call(
        "getForumTopics",
        {
            "chat_id": resolve_id(client, chat_ref),
            "query": "",
            "offset_date": offset_date,
            "offset_message_id": offset_message_id,
            "offset_forum_topic_id": offset_topic_id,
            "limit": limit,
        },
    )


def _topic_key(topic: dict[str, Any]) -> tuple[Any, ...]:
    """A stable identity for dedup.

    Keyed on forum_topic_id when present. The previous fallback was id(topic),
    a fresh object address on every page, so a missing id meant no dedup at
    all rather than a slightly weaker one.
    """
    info = topic.get("info") or {}
    tid = info.get("forum_topic_id")
    if isinstance(tid, int):
        return ("id", tid)
    last_date = (topic.get("last_message") or {}).get("date", 0)
    return ("fallback", str(info.get("name")), int(last_date or 0))


def iter_topics(client: TelegramClient, chat_ref: str) -> Iterator[dict[str, Any]]:
    """Stream a forum's topics, once each.

    The id lives at `info.forum_topic_id`; reading `info.topic_id` returns
    None, so the dedup set stayed empty and every page was emitted twice --
    a caller counting topics saw eight where there were four.
    """
    from tdelegram.api.chats import resolve_id

    chat_id = resolve_id(client, chat_ref)
    seen: set[tuple[Any, ...]] = set()
    offset_date, offset_message_id, offset_topic_id = 0, 0, 0
    while True:
        result = client.call(
            "getForumTopics",
            {
                "chat_id": chat_id,
                "query": "",
                "offset_date": offset_date,
                "offset_message_id": offset_message_id,
                "offset_forum_topic_id": offset_topic_id,
                "limit": 100,
            },
        )
        topics: list[dict[str, Any]] = result.get("topics", [])
        if not topics:
            return
        fresh = []
        for topic in topics:
            key = _topic_key(topic)
            if key not in seen:
                seen.add(key)
                fresh.append(topic)
        if not fresh:
            return
        yield from fresh
        # The server returns the next cursor triple outright; deriving it
        # from the last topic used a field forumTopic does not have
        # (last_message_date), so offset_date was always 0 and pages
        # repeated topics already seen. The derived form (from the real
        # last_message fields) is only a fallback for replies without it.
        if any(
            k in result
            for k in ("next_offset_date", "next_offset_message_id", "next_offset_forum_topic_id")
        ):
            new_triple = (
                int(result.get("next_offset_date", 0) or 0),
                int(result.get("next_offset_message_id", 0) or 0),
                int(result.get("next_offset_forum_topic_id", 0) or 0),
            )
            if new_triple == (0, 0, 0):
                return
        else:
            last = topics[-1]
            info = last.get("info") or {}
            last_message = last.get("last_message") or {}
            new_triple = (
                int(last_message.get("date", 0) or 0),
                int(last_message.get("id", 0) or 0),
                int(info.get("forum_topic_id", 0) or 0),
            )
        # Offset-triple didn't advance -> stop, or this loops forever.
        if new_triple == (offset_date, offset_message_id, offset_topic_id):
            return
        offset_date, offset_message_id, offset_topic_id = new_triple


def create_topic(
    client: TelegramClient, chat_ref: str, name: str, *, allow_write: bool = False
) -> dict[str, Any]:
    from tdelegram.api.chats import resolve_id

    return client.call(
        "createForumTopic",
        {"chat_id": resolve_id(client, chat_ref), "name": name},
        allow_write=allow_write,
    )


def edit_topic(
    client: TelegramClient, chat_ref: str, topic_id: int, name: str, *, allow_write: bool = False
) -> dict[str, Any]:
    from tdelegram.api.chats import resolve_id

    return client.call(
        "editForumTopic",
        {"chat_id": resolve_id(client, chat_ref), "forum_topic_id": topic_id, "name": name},
        allow_write=allow_write,
    )


def close_topic(
    client: TelegramClient,
    chat_ref: str,
    topic_id: int,
    *,
    closed: bool = True,
    allow_write: bool = False,
) -> dict[str, Any]:
    from tdelegram.api.chats import resolve_id

    return client.call(
        "toggleForumTopicIsClosed",
        {"chat_id": resolve_id(client, chat_ref), "forum_topic_id": topic_id, "is_closed": closed},
        allow_write=allow_write,
    )


def delete_topic(
    client: TelegramClient,
    chat_ref: str,
    topic_id: int,
    *,
    allow_write: bool = False,
    allow_destructive: bool = False,
) -> dict[str, Any]:
    from tdelegram.api.chats import resolve_id

    return client.call(
        "deleteForumTopic",
        {"chat_id": resolve_id(client, chat_ref), "forum_topic_id": topic_id},
        allow_write=allow_write,
        allow_destructive=allow_destructive,
    )
