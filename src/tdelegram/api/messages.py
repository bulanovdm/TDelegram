"""Message operations: history, send/reply/edit/delete/forward/pin/schedule/react/link/get."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from tdelegram import normalize
from tdelegram.api.chats import resolve_id
from tdelegram.client import TelegramClient
from tdelegram.dates import parse_date
from tdelegram.entities import parse_entities
from tdelegram.files import confirmed_message, send_and_wait
from tdelegram.paging import history_pages, paginate, paginate_pages


def get(
    client: TelegramClient, chat_ref: str | int, message_id: int, *, include_raw: bool = False
) -> dict[str, Any]:
    """Fetch one message as a normalized record.

    `chat history` yields flat records, so returning the raw TDLib object here
    meant the same message had two shapes depending on how it was fetched and
    `.text` was null on one of them. `include_raw=True` keeps the original
    under `raw`, matching `chats.info`.
    """
    from tdelegram.api.users import SenderNames

    chat_id = resolve_id(client, chat_ref)
    message = client.call("getMessage", {"chat_id": chat_id, "message_id": message_id})
    return SenderNames(client).label(normalize.message_record(message, include_raw=include_raw))


def iter_history(
    client: TelegramClient,
    chat_ref: str | int,
    *,
    maximum: int | None = None,
    since: str | int | None = None,
    until: str | int | None = None,
    topic_id: int | None = None,
    sender_id: int | None = None,
    contains: list[str] | None = None,
    include_raw: bool = False,
) -> Iterator[dict[str, Any]]:
    from tdelegram.api.users import SenderNames

    if maximum is not None and maximum <= 0:
        raise ValueError(f"maximum must be positive, got {maximum!r}.")
    names = SenderNames(client)
    chat_id = resolve_id(client, chat_ref)
    since_ts = (
        since if isinstance(since, int) else parse_date(since if isinstance(since, str) else None)
    )
    # A date alone means through the end of that day, not its first second.
    until_ts = (
        until
        if isinstance(until, int)
        else parse_date(until if isinstance(until, str) else None, end_of_day=True)
    )
    # Forum topics page through getForumTopicHistory server-side instead of
    # scanning the whole chat and filtering here (the filter below stays as
    # a belt to that braces).
    _fetch = history_pages(client, chat_id, topic_id=topic_id)
    contains_folded = [term.casefold() for term in contains] if contains else None
    topic_id_of = normalize.topic_id_of

    def _stop(item: dict[str, Any]) -> bool:
        ts = item.get("date")
        return isinstance(ts, int) and since_ts is not None and ts < since_ts

    yielded = 0
    for page in paginate_pages(_fetch, maximum=None, stop_when=_stop):
        matched: list[dict[str, Any]] = []
        for message in page:
            if (
                sender_id is not None
                and (message.get("sender_id") or {}).get("user_id") != sender_id
            ):
                continue
            if topic_id is not None and topic_id_of(message) != topic_id:
                continue
            ts = message.get("date")
            if isinstance(ts, int) and until_ts is not None and ts > until_ts:
                continue
            if contains_folded:
                text = normalize.message_text(message).casefold()
                if any(term not in text for term in contains_folded):
                    continue
            matched.append(message)
            if maximum is not None and yielded + len(matched) >= maximum:
                break
        if not matched:
            continue
        names.prefetch(matched)
        for message in matched:
            yield names.label(normalize.message_record(message, include_raw=include_raw))
            yielded += 1
            if maximum is not None and yielded >= maximum:
                return


def history(client: TelegramClient, chat_ref: str | int, **kwargs: Any) -> list[dict[str, Any]]:
    return list(iter_history(client, chat_ref, **kwargs))


def _input_text(client: TelegramClient, text: str, parse_mode: str | None) -> dict[str, Any]:
    formatted = (
        parse_entities(client.transport, text, parse_mode)
        if parse_mode
        else {"@type": "formattedText", "text": text, "entities": []}
    )
    return {"@type": "inputMessageText", "text": formatted}


def send_options(
    *, schedule_date: int | None = None, silent: bool = False
) -> dict[str, Any] | None:
    """messageSendOptions, or None when every option is at its default.

    Scheduling lives inside this object. It used to be passed at the top level
    of sendMessage, which has no such field, so TDLib ignored it and a message
    meant for later went out at once.
    """
    options: dict[str, Any] = {}
    if silent:
        options["disable_notification"] = True
    if schedule_date is not None:
        options["scheduling_state"] = {
            "@type": "messageSchedulingStateSendAtDate",
            "send_date": schedule_date,
        }
    return {"@type": "messageSendOptions", **options} if options else None


def send(
    client: TelegramClient,
    chat_ref: str | int,
    text: str,
    *,
    parse_mode: str | None = None,
    reply_to: int | None = None,
    schedule_date: int | None = None,
    silent: bool = False,
    topic_id: int | None = None,
    wait: bool = True,
    timeout: float = 30.0,
    allow_write: bool = False,
) -> dict[str, Any]:
    """Send a text message. `topic_id` names a forum topic; without it a forum
    message lands in General.

    TDLib answers at once with a pending message and delivers it in the
    background, so a caller that returns and closes the client straight away can
    abandon the send. With `wait` this returns the message as sent, under its
    final id, once Telegram has it, and raises if it was refused or `timeout`
    seconds passed without word. `wait=False` returns the pending message, for a
    caller whose client stays open.
    """
    from tdelegram.api.topics import topic_object

    if wait and timeout <= 0:
        raise ValueError("The delivery timeout must be positive.")
    chat_id = resolve_id(client, chat_ref)
    content = _input_text(client, text, parse_mode)
    params: dict[str, Any] = {"chat_id": chat_id, "input_message_content": content}
    if topic_id is not None:
        params["topic_id"] = topic_object(topic_id, "forum")
    if reply_to is not None:
        params["reply_to"] = {"@type": "inputMessageReplyToMessage", "message_id": reply_to}
    options = send_options(schedule_date=schedule_date, silent=silent)
    if options is not None:
        params["options"] = options

    def make() -> dict[str, Any]:
        return client.call("sendMessage", params, allow_write=allow_write)

    if not wait:
        return make()
    return confirmed_message(
        send_and_wait(client, chat_id, make, timeout=timeout, track_files=False), timeout=timeout
    )


def reply(
    client: TelegramClient, chat_ref: str, message_id: int, text: str, **kwargs: Any
) -> dict[str, Any]:
    return send(client, chat_ref, text, reply_to=message_id, **kwargs)


def edit(
    client: TelegramClient,
    chat_ref: str | int,
    message_id: int,
    text: str,
    *,
    parse_mode: str | None = None,
    allow_write: bool = False,
) -> dict[str, Any]:
    chat_id = resolve_id(client, chat_ref)
    formatted = (
        parse_entities(client.transport, text, parse_mode)
        if parse_mode
        else {"@type": "formattedText", "text": text, "entities": []}
    )
    return client.call(
        "editMessageText",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "input_message_content": {"@type": "inputMessageText", "text": formatted},
        },
        allow_write=allow_write,
    )


# TDLib's contract for deleteMessages: `revoke` is "always true for
# supergroups, channels and secret chats", whatever the caller passes. A
# delete-only-for-me in one of those chats is therefore a delete-for-everyone
# wearing a safer name, so it is refused before anything is dispatched.
_REVOKE_ALWAYS_CHAT_TYPES = frozenset({"chatTypeSupergroup", "chatTypeSecret"})


def check_delete_only_for_self(
    client: TelegramClient, chat_id: int, message_ids: list[int]
) -> None:
    """Refuse a local-only deletion TDLib would apply to everyone.

    Raises ValueError -- before any deleteMessages call -- when the chat type
    always revokes, when the chat reports it cannot be deleted only for the
    current user, or when a message's properties say it cannot be deleted
    only for the current user. Refuse when eligibility cannot be verified.
    """
    chat = client.call("getChat", {"chat_id": chat_id})
    chat_type = (chat.get("type") or {}).get("@type")
    if chat_type in _REVOKE_ALWAYS_CHAT_TYPES:
        raise ValueError(
            f"Messages are always deleted for everyone in a {chat_type} chat, "
            "so a delete-only-for-you there would delete them for all members. "
            "Refusing; pass revoke (--only-for-me off) if that is intended."
        )
    if chat_type not in {"chatTypePrivate", "chatTypeBasicGroup"}:
        raise ValueError("Cannot verify that this chat supports local-only deletion.")
    if chat.get("can_be_deleted_only_for_self") is False:
        raise ValueError(
            "This chat cannot be deleted only for the current user; "
            "a local-only deletion would not stay local. Refusing."
        )
    if not message_ids:
        return
    props_list = client.call_batch(
        [
            ("getMessageProperties", {"chat_id": chat_id, "message_id": message_id})
            for message_id in message_ids
        ]
    )
    for message_id, props in zip(message_ids, props_list, strict=True):
        if props.get("can_be_deleted_only_for_self") is not True:
            raise ValueError(
                f"Message {message_id} cannot be deleted only for the current "
                "user while other users keep seeing it. Refusing."
            )


def delete(
    client: TelegramClient,
    chat_ref: str | int,
    message_ids: list[int],
    *,
    revoke: bool = True,
    allow_write: bool = False,
    allow_destructive: bool = False,
) -> dict[str, Any]:
    chat_id = resolve_id(client, chat_ref)
    if not revoke and not (allow_write and allow_destructive):
        # Refuse an impossible preview. The gate checks approved calls,
        # including raw requests, just before sending.
        check_delete_only_for_self(client, chat_id, list(message_ids))
    return client.call(
        "deleteMessages",
        {"chat_id": chat_id, "message_ids": message_ids, "revoke": revoke},
        allow_write=allow_write,
        allow_destructive=allow_destructive,
    )


def iter_own_messages(
    client: TelegramClient,
    chat_ref: str | int,
    *,
    since: str | int | None = None,
    until: str | int | None = None,
    maximum: int | None = None,
) -> Iterator[dict[str, Any]]:
    """The account's own messages in a chat, newest first, found server-side.

    Only messages sent as the user: posts made as a channel belong to the
    channel, and removing those is an admin's job, not a clean-up of one's own.
    """
    from tdelegram.paging import search_pages

    if maximum is not None and maximum <= 0:
        raise ValueError(f"maximum must be positive, got {maximum!r}.")
    chat_id = resolve_id(client, chat_ref)
    own_id = client.call("getMe", {}).get("id")
    if not isinstance(own_id, int):
        raise ValueError("Could not determine the current account's user id.")
    since_ts = since if isinstance(since, int) else parse_date(since)
    until_ts = until if isinstance(until, int) else parse_date(until, end_of_day=True)

    def _too_old(item: dict[str, Any]) -> bool:
        date = item.get("date")
        return isinstance(date, int) and since_ts is not None and date < since_ts

    found = 0
    mine = search_pages(client, chat_id, "", sender_id=own_id)
    for message in paginate(mine, stop_when=_too_old):
        date = message.get("date")
        if until_ts is not None and isinstance(date, int) and date > until_ts:
            continue
        if (message.get("sender_id") or {}).get("user_id") != own_id:
            continue
        yield normalize.message_record(message)
        found += 1
        if maximum is not None and found >= maximum:
            return


BATCH = 100


def delete_in_batches(
    client: TelegramClient,
    chat_id: int,
    message_ids: list[int],
    *,
    revoke: bool = True,
    allow_write: bool = False,
    allow_destructive: bool = False,
    on_batch: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Delete many messages, a hundred at a time, reporting each batch.

    A batch TDLib refuses as a whole -- with a 400, or the 403 Telegram gives a
    message it will not delete -- is retried one message at a time, so a single
    such message is skipped instead of blocking every message behind it. If
    nothing at all could be deleted by then, the chat is refusing, not one
    message, and the error is raised rather than tried on every other batch.
    A FloodWait still raises: writes never retry on their own, and a re-run
    picks up whatever is left.
    """
    from tdelegram.errors import InvalidRequest, TelegramPermissionError

    if not revoke and not (allow_write and allow_destructive):
        check_delete_only_for_self(client, chat_id, list(message_ids))
    refusals = (InvalidRequest, TelegramPermissionError)
    deleted, skipped = 0, []
    for start in range(0, len(message_ids), BATCH):
        batch = message_ids[start : start + BATCH]
        try:
            client.call(
                "deleteMessages",
                {"chat_id": chat_id, "message_ids": batch, "revoke": revoke},
                allow_write=allow_write,
                allow_destructive=allow_destructive,
            )
            deleted += len(batch)
        except refusals as refused:
            for mid in batch:
                try:
                    client.call(
                        "deleteMessages",
                        {"chat_id": chat_id, "message_ids": [mid], "revoke": revoke},
                        allow_write=allow_write,
                        allow_destructive=allow_destructive,
                    )
                    deleted += 1
                except refusals:
                    skipped.append(mid)
            if deleted == 0:
                raise refused from None
        if on_batch is not None:
            on_batch({"chat_id": chat_id, "deleted": deleted, "of": len(message_ids)})
    return {"chat_id": chat_id, "deleted": deleted, "skipped": skipped, "revoked": revoke}


def forward(
    client: TelegramClient,
    from_chat: str | int,
    to_chat: str | int,
    message_ids: list[int],
    *,
    allow_write: bool = False,
    wait: bool = True,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Forward messages, waiting until Telegram confirms each copy by default.

    TDLib answers at once with pending copies; returning then (as this used
    to) reported success for a forward that later failed, or was deleted
    before delivery. With `wait` each pending id is correlated with its own
    send outcome through a SendWatch opened before the call: confirmed
    copies come back under `messages` in request order, and any that failed
    are reported under `failures` -- a partial forward is visible as such,
    never as plain success. A forward TDLib answers with no messages at all
    is an error, not an empty success. `wait=False` returns the pending
    result at once, for a caller whose client stays open (the MCP server).
    """
    from tdelegram.errors import TelegramError
    from tdelegram.files import SendWatch, wait_for_forwards

    if not 1 <= len(message_ids) <= BATCH or any(
        left >= right for left, right in zip(message_ids, message_ids[1:], strict=False)
    ):
        raise ValueError("Forward 1 to 100 message ids in strictly increasing order.")
    if wait and timeout <= 0:
        raise ValueError("The delivery timeout must be positive.")
    to_chat_id = resolve_id(client, to_chat)
    from_chat_id = resolve_id(client, from_chat)
    params = {
        "chat_id": to_chat_id,
        "from_chat_id": from_chat_id,
        "message_ids": message_ids,
    }
    if not wait:
        return client.call("forwardMessages", params, allow_write=allow_write)
    with SendWatch(client, track_files=False) as watch:
        result = client.call("forwardMessages", params, allow_write=allow_write)
        pending = result.get("messages")
        if not isinstance(pending, list):
            raise TelegramError(
                0,
                "forwardMessages returned no messages; the forward was not confirmed",
                "forwardMessages",
            )
        if not pending:
            raise TelegramError(
                0,
                "forwardMessages returned an empty message list; "
                "the forward was not confirmed",
                "forwardMessages",
            )
        # TDLib returns a null slot for each source it couldn't forward.
        # Preserve its index so even mixed outcomes identify every source.
        sources: dict[int, int] = {}
        failures: list[dict[str, Any]] = []
        for index, source_id in enumerate(message_ids):
            copy = pending[index] if index < len(pending) else None
            mid = copy.get("id") if isinstance(copy, dict) else None
            if not isinstance(mid, int) or mid in sources:
                failures.append(
                    {
                        "source_message_id": source_id,
                        "error": {"code": 0, "message": "No forwarded copy was returned."},
                    }
                )
            else:
                sources[mid] = source_id
        confirmed, delivery_failures = wait_for_forwards(
            list(sources), to_chat_id, timeout=timeout, watch=watch
        )
        for failure in delivery_failures:
            failure["source_message_id"] = sources[failure["old_message_id"]]
            failures.append(failure)
    ordered = [confirmed[mid] for mid in sources if mid in confirmed]
    outcome: dict[str, Any] = {"@type": "messages", "messages": ordered}
    if failures:
        outcome["failures"] = sorted(failures, key=lambda failure: failure["source_message_id"])
    return outcome


def pin(
    client: TelegramClient,
    chat_ref: str | int,
    message_id: int,
    *,
    disable_notification: bool = False,
    allow_write: bool = False,
) -> dict[str, Any]:
    return client.call(
        "pinChatMessage",
        {
            "chat_id": resolve_id(client, chat_ref),
            "message_id": message_id,
            "disable_notification": disable_notification,
        },
        allow_write=allow_write,
    )


def unpin(
    client: TelegramClient,
    chat_ref: str | int,
    message_id: int | None = None,
    *,
    allow_write: bool = False,
    allow_destructive: bool = False,
) -> dict[str, Any]:
    """Unpin one message, or every pinned message when no id is given.

    Unpinning everything is destructive -- the previous set is not recorded.
    This used to send unpinChatMessage without the message_id it requires.
    """
    chat_id = resolve_id(client, chat_ref)
    if message_id is None:
        return client.call(
            "unpinAllChatMessages",
            {"chat_id": chat_id},
            allow_write=allow_write,
            allow_destructive=allow_destructive,
        )
    return client.call(
        "unpinChatMessage", {"chat_id": chat_id, "message_id": message_id}, allow_write=allow_write
    )


def link(client: TelegramClient, chat_ref: str | int, message_id: int) -> dict[str, Any]:
    return client.call(
        "getMessageLink",
        {"chat_id": resolve_id(client, chat_ref), "message_id": message_id},
    )


def react(
    client: TelegramClient,
    chat_ref: str | int,
    message_id: int,
    emoji: str,
    *,
    allow_write: bool = False,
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
