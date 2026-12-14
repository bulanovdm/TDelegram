"""Message reactions."""

from __future__ import annotations

from typing import Any

from tdelegram.api.chats import resolve_id
from tdelegram.client import TelegramClient


def add_reaction(
    client: TelegramClient, chat_ref: str, message_id: int, emoji: str, *, allow_write: bool = False
) -> dict[str, Any]:
    return client.call(
        "addMessageReaction",
        {
            "chat_id": resolve_id(client, chat_ref),
            "message_id": message_id,
            "reaction_type": {"@type": "reactionTypeEmoji", "emoji": emoji},
        },
        allow_write=allow_write,
    )


def remove_reaction(
    client: TelegramClient, chat_ref: str, message_id: int, emoji: str, *, allow_write: bool = False
) -> dict[str, Any]:
    return client.call(
        "removeMessageReaction",
        {
            "chat_id": resolve_id(client, chat_ref),
            "message_id": message_id,
            "reaction_type": {"@type": "reactionTypeEmoji", "emoji": emoji},
        },
        allow_write=allow_write,
    )


def added_reactions(
    client: TelegramClient,
    chat_ref: str,
    message_id: int,
    *,
    limit: int = 100,
    offset: str = "",
    reaction_type: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One page of who reacted, with the next page's cursor in the reply.

    `limit` must be 1-100 per TDLib; omitting it sent 0, which the server
    refuses, and without `offset` the walk could never pass the first page.
    """
    if not 1 <= limit <= 100:
        raise ValueError(f"limit must be between 1 and 100, got {limit!r}.")
    return client.call(
        "getMessageAddedReactions",
        {
            "chat_id": resolve_id(client, chat_ref),
            "message_id": message_id,
            "reaction_type": reaction_type,
            "offset": offset,
            "limit": limit,
        },
    )
