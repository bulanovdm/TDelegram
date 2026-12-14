"""Stories: posting eligibility, archive listing, deletion."""

from __future__ import annotations

from typing import Any

from tdelegram.api.chats import resolve_id
from tdelegram.client import TelegramClient


def can_post_story(client: TelegramClient, chat_ref: str = "me") -> dict[str, Any]:
    """Whether a story can be posted to a chat -- by default the account's own."""
    return client.call("canPostStory", {"chat_id": resolve_id(client, chat_ref)})


def list_archived_stories(
    client: TelegramClient,
    chat_ref: str,
    *,
    limit: int = 20,
    from_story_id: int = 0,
) -> dict[str, Any]:
    if limit < 1:
        raise ValueError(f"limit must be positive, got {limit!r}.")
    return client.call(
        "getChatArchivedStories",
        {"chat_id": resolve_id(client, chat_ref), "from_story_id": from_story_id, "limit": limit},
    )


def delete_story(
    client: TelegramClient,
    story_id: int,
    *,
    chat_ref: str = "me",
    allow_write: bool = False,
    allow_destructive: bool = False,
) -> dict[str, Any]:
    """Delete a story. Story ids are per poster, so TDLib needs the chat too."""
    return client.call(
        "deleteStory",
        {"story_poster_chat_id": resolve_id(client, chat_ref), "story_id": story_id},
        allow_write=allow_write,
        allow_destructive=allow_destructive,
    )


# -- secret chats -----------------------------------------------------
