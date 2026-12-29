"""Chat operations: list, resolve, info, create, join/leave, archive, mute, pin, read."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from tdelegram import normalize
from tdelegram.client import TelegramClient
from tdelegram.errors import TelegramError
from tdelegram.paging import paginate

_INT_RE = re.compile(r"-?\d+")


_CHAT_LIST_SCOPES = frozenset({"main", "archive", "all"})


def chat_list_object(scope: str) -> dict[str, str]:
    if scope == "archive":
        return {"@type": "chatListArchive"}
    if scope == "main":
        return {"@type": "chatListMain"}
    raise ValueError(f"Unknown chat scope {scope!r}; use main, archive, or all.")


SELF_REFS = frozenset({"me", "self", "saved"})


def iter_chat_ids(client: TelegramClient, scope: str, *, first: int = 1000) -> Iterator[int]:
    """Every chat id in a chat list, in order, loading more as the walk goes on.

    getChats returns a prefix of the list, so a walk that must see all of it --
    looking for unread chats, say -- asks for a prefix twice as long each time,
    until TDLib returns fewer than asked for.
    """
    seen: set[int] = set()
    limit = first
    while True:
        found = client.call("getChats", {"chat_list": chat_list_object(scope), "limit": limit})
        ids = found.get("chat_ids", [])
        for chat_id in ids:
            if isinstance(chat_id, int) and chat_id not in seen:
                seen.add(chat_id)
                yield chat_id
        if len(ids) < limit:
            return
        limit *= 2


def resolve(client: TelegramClient, chat_ref: str | int) -> dict[str, Any]:
    """Resolve @handle, a bare handle, a numeric id, or `me` to a chat object.

    `me` is the usual way to name Saved Messages, which is simply the private
    chat with yourself. Without it the reference goes to searchPublicChat and
    comes back USERNAME_INVALID, which is a confusing answer to a reasonable
    request.

    Always returns a real TDLib chat object (including `type`, `title`, and
    `has_protected_content`), even when given a numeric `int`. Callers that
    only need the numeric ID without an extra `getChat` lookup use
    `resolve_id()`, which accepts an `int` as-is so confirmation flows can
    freeze targets before the gate.
    """
    if isinstance(chat_ref, int):
        return client.call("getChat", {"chat_id": chat_ref})
    value = chat_ref.strip()
    if value.startswith("@"):
        value = value[1:]
    if not value:
        raise ValueError("A Telegram chat username or numeric chat ID is required.")
    if value.casefold() in SELF_REFS:
        own_id = client.call("getMe", {}).get("id")
        if not isinstance(own_id, int):
            raise ValueError("Could not determine the current account's user id.")
        return client.call("getChat", {"chat_id": own_id})
    if _INT_RE.fullmatch(value):
        return client.call("getChat", {"chat_id": int(value)})
    return client.call("searchPublicChat", {"username": value})


def resolve_id(client: TelegramClient, chat_ref: str | int) -> int:
    if isinstance(chat_ref, int):
        return chat_ref
    chat = resolve(client, chat_ref)
    cid = chat.get("id")
    if not isinstance(cid, int):
        raise ValueError(f"Could not resolve chat {chat_ref!r}.")
    return cid


def _detail_request(chat: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    chat_type = chat.get("type") or {}
    kind = chat_type.get("@type")
    if kind == "chatTypeSupergroup":
        return ("getSupergroup", {"supergroup_id": chat_type.get("supergroup_id")})
    if kind == "chatTypeBasicGroup":
        return ("getBasicGroup", {"basic_group_id": chat_type.get("basic_group_id")})
    if kind in ("chatTypePrivate", "chatTypeSecret"):
        return ("getUser", {"user_id": chat_type.get("user_id")})
    return None


def detail_of(client: TelegramClient, chat: dict[str, Any]) -> dict[str, Any] | None:
    """The user, supergroup or basic group behind a chat.

    That is where TDLib keeps usernames, member counts and the forum flag; the
    chat object has none of them.
    """
    req = _detail_request(chat)
    if req is None:
        return None
    method, params = req
    try:
        return client.call(method, params)
    except TelegramError:
        return None


def _details_for_chats(
    client: TelegramClient, chats: list[dict[str, Any]]
) -> list[dict[str, Any] | None]:
    details: list[dict[str, Any] | None] = [None] * len(chats)
    indices: list[int] = []
    requests: list[tuple[str, dict[str, Any] | None]] = []
    for idx, chat in enumerate(chats):
        req = _detail_request(chat)
        if req is not None:
            indices.append(idx)
            requests.append(req)
    if requests:
        fetched = client.call_batch_tolerant(requests)
        for idx, item in zip(indices, fetched, strict=True):
            details[idx] = item
    return details


def info(
    client: TelegramClient, chat_ref: str | int, *, include_raw: bool = False
) -> dict[str, Any]:
    chat = resolve(client, chat_ref)
    return normalize.chat_record(chat, detail=detail_of(client, chat), include_raw=include_raw)


def iter_list(
    client: TelegramClient,
    *,
    scope: str = "main",
    maximum: int | None = None,
    unread_only: bool = False,
) -> Iterator[dict[str, Any]]:
    if scope not in _CHAT_LIST_SCOPES:
        raise ValueError(f"Unknown chat scope {scope!r}; use main, archive, or all.")
    if maximum is not None and maximum <= 0:
        raise ValueError(f"maximum must be positive, got {maximum!r}.")
    scopes = ("main", "archive") if scope == "all" else (scope,)
    seen: set[int] = set()
    yielded = 0
    max_chunk = client.read_concurrency

    def _emit_chunk(current: str, chunk: list[int]) -> Iterator[dict[str, Any]]:
        nonlocal yielded
        fetched = client.call_batch([("getChat", {"chat_id": cid}) for cid in chunk])
        matched = (
            [c for c in fetched if c.get("unread_count") or c.get("is_marked_as_unread")]
            if unread_only
            else fetched
        )
        if maximum is not None:
            matched = matched[: maximum - yielded]
        for chat, detail in zip(matched, _details_for_chats(client, matched), strict=True):
            record = normalize.chat_record(chat, detail=detail)
            record["chat_list"] = current
            yield record
            yielded += 1
            if maximum is not None and yielded >= maximum:
                return

    for current in scopes:
        # getChats returns a prefix of at most 1000, so both paths walk it
        # with a doubling prefix (iter_chat_ids) -- a single 1000-call here
        # silently truncated accounts with more chats than that.
        # For unread scans, start at 1000 so a small --limit doesn't thrash
        # doubling prefixes (e.g. 2, 4, 8, 16, ...).
        first = 1000 if (maximum is None or unread_only) else min(1000, maximum)
        window = min(4, max_chunk) if unread_only else max_chunk
        chunk: list[int] = []
        for chat_id in iter_chat_ids(client, current, first=first):
            if not isinstance(chat_id, int) or chat_id in seen:
                continue
            seen.add(chat_id)
            chunk.append(chat_id)
            target = (
                window
                if (unread_only or maximum is None)
                else min(max_chunk, maximum - yielded)
            )
            if len(chunk) < target:
                continue
            yield from _emit_chunk(current, chunk)
            chunk = []
            if maximum is not None and yielded >= maximum:
                return
            if unread_only:
                window = min(max_chunk, window * 2)
        if chunk:
            yield from _emit_chunk(current, chunk)
            if maximum is not None and yielded >= maximum:
                return


def list_all(
    client: TelegramClient, *, scope: str = "main", maximum: int | None = None
) -> list[dict[str, Any]]:
    return list(iter_list(client, scope=scope, maximum=maximum))


def create_supergroup(
    client: TelegramClient, title: str, *, description: str = "", allow_write: bool = False
) -> dict[str, Any]:
    return client.call(
        "createNewSupergroupChat",
        {"title": title, "description": description},
        allow_write=allow_write,
    )


def create_basic_group(
    client: TelegramClient, user_ids: list[int], title: str, *, allow_write: bool = False
) -> dict[str, Any]:
    return client.call(
        "createNewBasicGroupChat",
        {"user_ids": user_ids, "title": title},
        allow_write=allow_write,
    )


def join(
    client: TelegramClient, chat_ref: str | int, *, allow_write: bool = False
) -> dict[str, Any]:
    return client.call(
        "joinChat", {"chat_id": resolve_id(client, chat_ref)}, allow_write=allow_write
    )


def join_by_invite(
    client: TelegramClient, invite_link: str, *, allow_write: bool = False
) -> dict[str, Any]:
    return client.call(
        "joinChatByInviteLink", {"invite_link": invite_link}, allow_write=allow_write
    )


def leave(
    client: TelegramClient,
    chat_ref: str | int,
    *,
    allow_write: bool = False,
    allow_destructive: bool = False,
) -> dict[str, Any]:
    """Leave a chat. A private chat cannot be rejoined without a new invite."""
    return client.call(
        "leaveChat",
        {"chat_id": resolve_id(client, chat_ref)},
        allow_write=allow_write,
        allow_destructive=allow_destructive,
    )


def archive(
    client: TelegramClient, chat_ref: str | int, *, archived: bool = True, allow_write: bool = False
) -> dict[str, Any]:
    return client.call(
        "addChatToList",
        {
            "chat_id": resolve_id(client, chat_ref),
            "chat_list": chat_list_object("archive" if archived else "main"),
        },
        allow_write=allow_write,
    )


def set_pinned(
    client: TelegramClient, chat_ref: str | int, *, pinned: bool = True, allow_write: bool = False
) -> dict[str, Any]:
    return client.call(
        "toggleChatIsPinned",
        {
            "chat_list": chat_list_object("main"),
            "chat_id": resolve_id(client, chat_ref),
            "is_pinned": pinned,
        },
        allow_write=allow_write,
    )


def plan_mark_read(
    client: TelegramClient, chat_ref: str | int
) -> tuple[int, dict[str, Any] | None]:
    """The exact viewMessages request marking this chat read would send, or None.

    Reads only -- no openChat, no viewMessages -- so a confirmation preview
    can show the actual message ids being approved. A chat with no local
    messages plans nothing (None): there is nothing to mark.
    """
    chat_id = resolve_id(client, chat_ref)
    history = client.call(
        "getChatHistory",
        {"chat_id": chat_id, "from_message_id": 0, "offset": 0, "limit": 1, "only_local": True},
    )
    messages = history.get("messages", [])
    if messages and isinstance(messages[0].get("id"), int):
        return chat_id, {
            "@type": "viewMessages",
            "chat_id": chat_id,
            "message_ids": [messages[0]["id"]],
            "force_read": True,
        }
    return chat_id, None


def mark_read(
    client: TelegramClient, chat_ref: str | int, *, allow_write: bool = False
) -> dict[str, Any]:
    chat_id, plan = plan_mark_read(client, chat_ref)
    ids = list(plan["message_ids"]) if plan else []
    return mark_read_ids(client, chat_id, ids, allow_write=allow_write)


def mark_read_ids(
    client: TelegramClient, chat_id: int, message_ids: list[int], *, allow_write: bool = False
) -> dict[str, Any]:
    """Apply the same read boundary that was shown in the preview."""
    if message_ids:
        opened = False
        if allow_write:
            client.call("openChat", {"chat_id": chat_id})
            opened = True
        try:
            client.call(
                "viewMessages",
                {"chat_id": chat_id, "message_ids": message_ids, "force_read": True},
                allow_write=allow_write,
            )
        finally:
            if opened:
                try:
                    client.call("closeChat", {"chat_id": chat_id})
                except TelegramError:
                    pass
    return {
        "@type": "ok",
        "chat_id": chat_id,
        "marked": bool(message_ids),
        "message_ids": message_ids,
    }


def set_notification_mute(
    client: TelegramClient, chat_ref: str | int, *, muted: bool = True, allow_write: bool = False
) -> dict[str, Any]:
    # Start from the chat's existing settings and change only the mute
    # fields: sending a bare {mute_for} reset every omitted use_default_*
    # flag to false in TDLib, silently disabling the chat's sound, preview
    # and story settings along with its notifications.
    chat = resolve(client, chat_ref)
    settings: dict[str, Any] = dict(chat.get("notification_settings") or {})
    settings["@type"] = "chatNotificationSettings"
    settings["use_default_mute_for"] = False
    settings["mute_for"] = 365 * 86400 if muted else 0
    raw_id = chat.get("id")
    chat_id = int(raw_id) if isinstance(raw_id, int) else resolve_id(client, chat_ref)
    return client.call(
        "setChatNotificationSettings",
        {
            "chat_id": chat_id,
            "notification_settings": settings,
        },
        allow_write=allow_write,
    )


def invite_link(
    client: TelegramClient, chat_ref: str | int, *, allow_write: bool = False
) -> dict[str, Any]:
    return client.call(
        "createChatInviteLink",
        {"chat_id": resolve_id(client, chat_ref)},
        allow_write=allow_write,
    )


def members(
    client: TelegramClient, chat_ref: str | int, *, limit: int = 100, offset: int = 0
) -> dict[str, Any]:
    """One bounded page of a group's members, most recently active first.

    getSupergroupMembers takes the supergroup id from the chat's type, not the
    chat id: -1001234567890 is supergroup 1234567890. Passing the chat id asked
    for a supergroup that does not exist. A basic group lists its members in
    its full info instead.
    """
    if not 1 <= limit <= 200:
        raise ValueError(f"limit must be between 1 and 200, got {limit!r}.")
    if offset < 0:
        raise ValueError(f"offset must be non-negative, got {offset!r}.")
    chat = resolve(client, chat_ref)
    chat_type = chat.get("type") or {}
    kind = chat_type.get("@type")
    if kind == "chatTypeSupergroup":
        return client.call(
            "getSupergroupMembers",
            {
                "supergroup_id": chat_type.get("supergroup_id"),
                "filter": {"@type": "supergroupMembersFilterRecent"},
                "offset": offset,
                "limit": limit,
            },
        )
    if kind == "chatTypeBasicGroup":
        info = client.call(
            "getBasicGroupFullInfo", {"basic_group_id": chat_type.get("basic_group_id")}
        )
        found = info.get("members") or []
        return {
            "@type": "chatMembers",
            "total_count": len(found),
            "members": found[offset : offset + limit],
        }
    raise ValueError(f"{chat_ref!r} is not a group or channel, so it has no member list.")


def iter_all(client: TelegramClient, *, scope: str = "main") -> Iterator[dict[str, Any]]:
    yield from iter_list(client, scope=scope, maximum=None)


def paginated(client: TelegramClient, *, scope: str = "main") -> Any:
    def _fetch(cursor: int) -> tuple[list[dict[str, Any]], int | None]:
        items = list(iter_list(client, scope=scope, maximum=100))
        return items, None

    return paginate(_fetch)
