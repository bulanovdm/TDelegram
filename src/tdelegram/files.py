"""File upload/download helpers with honest delivery semantics."""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tdelegram.client import TelegramClient
from tdelegram.errors import TelegramError, TelegramTimeoutError, from_td_error
from tdelegram.normalize import media_of, sending_state_of
from tdelegram.paging import history_pages, paginate


def download(
    client: TelegramClient,
    file_id: int,
    *,
    timeout: float = 300.0,
    wait_for_completion: bool = True,
) -> dict[str, Any]:
    """Download via downloadFile(synchronous=true). Returns the final file object.

    No `allow_write` is passed: downloadFile is a read in the registry, and the
    registry is what decides. Granting permission here would silently survive a
    reclassification.
    """
    if timeout <= 0:
        raise ValueError(f"timeout must be positive, got {timeout!r}.")
    if not wait_for_completion:
        return client.call(
            "downloadFile",
            {"file_id": file_id, "priority": 1, "offset": 0, "limit": 0, "synchronous": True},
            timeout=timeout,
        )
    # Subscribe to updateFile before starting the download so completion wakes
    # immediately without polling getFile. Keep a progressive fallback getFile
    # poll for cases/fakes that do not push updateFile, suppressed whenever
    # updateFile progress events are actively arriving.
    completed_file: dict[str, Any] | None = None
    latest_file: dict[str, Any] | None = None
    done_event = threading.Event()
    progress_event = threading.Event()

    def _on_file(event: dict[str, Any]) -> None:
        nonlocal completed_file, latest_file
        if event.get("@type") != "updateFile":
            return
        file_obj = event.get("file")
        if not isinstance(file_obj, dict) or file_obj.get("id") != file_id:
            return
        latest_file = file_obj
        progress_event.set()
        if (file_obj.get("local") or {}).get("is_downloading_completed"):
            completed_file = file_obj
            done_event.set()

    deadline = time.monotonic() + timeout
    subscription = client.on_update(_on_file)
    try:
        result = client.call(
            "downloadFile",
            {"file_id": file_id, "priority": 1, "offset": 0, "limit": 0, "synchronous": True},
            timeout=timeout,
        )
        # A path is not a completed download: TDLib reports the local path while
        # bytes are still arriving. Wait until TDLib confirms completion, and
        # say so plainly when the deadline passes -- returning a partial file as
        # downloaded is how a truncated export looked complete.
        current = result
        poll_interval = 0.2
        while True:
            if completed_file is not None:
                return completed_file
            local = (current.get("local") or {}) if isinstance(current, dict) else {}
            if local.get("is_downloading_completed"):
                return current
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                diag = (latest_file or current).get("local") or {}
                raise TelegramTimeoutError(
                    f"Downloading file {file_id} did not complete within {timeout:g}s "
                    f"(is_downloading_active={diag.get('is_downloading_active')}, "
                    f"is_downloading_completed={diag.get('is_downloading_completed')}). "
                    "No complete file is available at the reported path."
                )
            done_event.wait(timeout=min(poll_interval, remaining))
            if completed_file is not None:
                return completed_file
            if progress_event.is_set():
                progress_event.clear()
                if latest_file is not None:
                    current = latest_file
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                diag = (latest_file or current).get("local") or {}
                raise TelegramTimeoutError(
                    f"Downloading file {file_id} did not complete within {timeout:g}s "
                    f"(is_downloading_active={diag.get('is_downloading_active')}, "
                    f"is_downloading_completed={diag.get('is_downloading_completed')}). "
                    "No complete file is available at the reported path."
                )
            current = client.call("getFile", {"file_id": file_id}, timeout=max(0.1, remaining))
            poll_interval = min(2.0, poll_interval * 2.0)
    finally:
        subscription.unsubscribe()


def send_file(
    client: TelegramClient,
    chat_id: int,
    path: str | Path,
    *,
    caption: str = "",
    timeout: float | None = None,
    allow_write: bool = False,
) -> dict[str, Any]:
    """Upload a file as a document. Returns the pending message (delivery unconfirmed).

    `timeout` bounds TDLib's answer to sendMessage, which comes at once while the
    upload carries on in the background; left out, it is the client's own. It is
    not how long the upload may take, and a short one is a risk of its own: a
    write that times out may have been made, and a retry would send it twice.

    This used to pass allow_write=True itself, so `media upload` sent the file
    to whatever chat it was pointed at without --yes: the one mutating command
    the gate did not cover.
    """
    local_path = str(Path(path).expanduser())
    content = {
        "@type": "inputMessageDocument",
        "document": {
            "@type": "inputDocument",
            "document": {"@type": "inputFileLocal", "path": local_path},
        },
        "caption": {"@type": "formattedText", "text": caption, "entities": []},
    }
    return client.call(
        "sendMessage",
        {"chat_id": chat_id, "input_message_content": content},
        timeout=timeout,
        allow_write=allow_write,
    )


def uploaded_file_id(pending: dict[str, Any]) -> int | None:
    """The id of the file a just-sent document message carries, if it has one."""
    message = pending.get("message") or pending
    document = (message.get("content") or {}).get("document") or {}
    file_id = (document.get("document") or {}).get("id")
    return file_id if isinstance(file_id, int) else None


class SendWatch:
    """The updates that say how sends end, collected from before a send is made.

    The client's own update queue has one reader at a time: two uploads waiting
    on it take each other's updates, and one reports "pending" for a message
    that was sent. A watch belongs to its caller alone. It is opened before
    sendMessage so that an update arriving ahead of the answer is not missed.
    """

    KINDS = frozenset(
        {
            "updateMessageSendSucceeded",
            "updateMessageSendFailed",
            "updateFile",
            "updateDeleteMessages",
        }
    )
    KINDS_NO_FILES = KINDS - {"updateFile"}

    def __init__(self, client: TelegramClient, *, track_files: bool = True) -> None:
        self._kinds = self.KINDS if track_files else self.KINDS_NO_FILES
        self._events: queue.Queue[dict[str, Any]] = queue.Queue()
        self._subscription = client.on_update(self._offer)

    def _offer(self, event: dict[str, Any]) -> None:
        if event.get("@type") in self._kinds:
            self._events.put(event)

    def next(self, timeout: float) -> dict[str, Any] | None:
        try:
            return self._events.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        self._subscription.unsubscribe()

    def __enter__(self) -> SendWatch:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _is_ours(event: dict[str, Any], pending_message_id: int, chat_id: int) -> bool:
    """Whether a send update is about the message we sent, not another one's.

    Matching on the chat alone reported "sent" for any message that left it
    meanwhile. The local id is the identity; the chat only has to agree when
    the update says which one it is.
    """
    if event.get("old_message_id") != pending_message_id:
        return False
    chat = (event.get("message") or {}).get("chat_id")
    return chat is None or chat == chat_id


def _permanent_deletion(event: dict[str, Any], chat_id: int) -> bool:
    return (
        event.get("@type") == "updateDeleteMessages"
        and event.get("chat_id") == chat_id
        and event.get("is_permanent") is True
        and not event.get("from_cache")
    )


def wait_for_send(
    client: TelegramClient,
    pending_message_id: int,
    chat_id: int,
    *,
    timeout: float = 60.0,
    file_id: int | None = None,
    watch: SendWatch | None = None,
) -> dict[str, Any]:
    """Block until updateMessageSendSucceeded/Failed for a pending send.

    `timeout` is how long to go without news, not a cap on the whole send: a
    large file on a slow link is still being uploaded, and an `updateFile` for
    `file_id` showing more of it gone up starts the clock again.

    Without a `watch` this reads the client's shared update queue, which only
    one waiter at a time can do. Callers that may overlap open a `SendWatch`
    before sending and pass it in.
    """
    next_event = watch.next if watch is not None else client.next_update
    deadline = time.monotonic() + timeout
    uploaded = 0
    while (remaining := deadline - time.monotonic()) > 0:
        event = next_event(min(1.0, remaining))
        if event is None:
            continue
        etype = event.get("@type")
        if etype == "updateMessageSendSucceeded" and _is_ours(event, pending_message_id, chat_id):
            return {"status": "sent", "message": event.get("message") or {}}
        if etype == "updateMessageSendFailed" and _is_ours(event, pending_message_id, chat_id):
            return {"status": "failed", "error": event.get("error")}
        if _permanent_deletion(event, chat_id) and pending_message_id in (
            event.get("message_ids") or []
        ):
            return {
                "status": "failed",
                "error": {"code": 0, "message": "Message permanently deleted before delivery."},
            }
        if etype == "updateFile" and file_id is not None:
            file = event.get("file") or {}
            so_far = (file.get("remote") or {}).get("uploaded_size") or 0
            if file.get("id") == file_id and so_far > uploaded:
                uploaded = so_far
                deadline = time.monotonic() + timeout
    return {"status": "pending", "message_id": pending_message_id}


def wait_for_forwards(
    pending_ids: list[int],
    to_chat_id: int,
    *,
    timeout: float,
    watch: SendWatch,
) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]]]:
    """Correlate each forwarded copy with its own send outcome.

    Returns (confirmed by pending id, failures). A permanent deletion update
    for a pending copy is a failure, not a confirmation: the copy was removed
    before Telegram ever delivered it. Raises TelegramTimeoutError naming
    what is still pending when the deadline passes.
    """
    pending = set(pending_ids)
    confirmed: dict[int, dict[str, Any]] = {}
    failures: list[dict[str, Any]] = []
    deadline = time.monotonic() + timeout
    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        event = watch.next(min(1.0, remaining))
        if event is None:
            continue
        etype = event.get("@type")
        if _permanent_deletion(event, to_chat_id):
            for mid in event.get("message_ids") or []:
                if mid in pending:
                    pending.discard(mid)
                    failures.append(
                        {
                            "old_message_id": mid,
                            "error": {
                                "code": 0,
                                "message": "the forwarded copy was permanently deleted "
                                "before delivery was confirmed",
                            },
                        }
                    )
            continue
        old = event.get("old_message_id")
        if not isinstance(old, int) or old not in pending:
            continue
        if etype == "updateMessageSendSucceeded" and _is_ours(event, old, to_chat_id):
            pending.discard(old)
            confirmed[old] = event.get("message") or {}
        elif etype == "updateMessageSendFailed" and _is_ours(event, old, to_chat_id):
            pending.discard(old)
            raw_error = event.get("error") or {}
            err = from_td_error(raw_error, "forwardMessages")
            failures.append(
                {
                    "old_message_id": old,
                    "error": {"code": err.code, "message": err.message},
                }
            )
    if pending:
        raise TelegramTimeoutError(
            f"Telegram did not confirm {len(pending)} forwarded message(s) "
            f"(pending ids {sorted(pending)}) within {timeout:g}s."
        )
    return confirmed, failures


def send_and_wait(
    client: TelegramClient,
    chat_id: int,
    send: Callable[[], dict[str, Any]],
    *,
    timeout: float,
    track_files: bool = True,
) -> dict[str, Any]:
    """Make a send and wait for how it ends: `status` sent, failed or pending.

    TDLib answers a send at once with a pending message and delivers it in the
    background, so a caller that returns on the answer, and closes the client,
    abandons the send. `send` is the sendMessage call; the watch is open before
    it is made. For `timeout`, see wait_for_send.
    """
    with SendWatch(client, track_files=track_files) as watch:
        pending = send()
        message = pending.get("message") or pending
        return wait_for_send(
            client,
            int(message.get("id") or 0),
            chat_id,
            timeout=timeout,
            file_id=uploaded_file_id(pending) if track_files else None,
            watch=watch,
        )


def confirmed_message(outcome: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    """The sent message, or the error that says why there is none."""
    if outcome["status"] == "sent":
        message: dict[str, Any] = outcome["message"]
        return message
    if outcome["status"] == "failed":
        raise from_td_error(outcome.get("error") or {}, "sendMessage")
    raise TelegramTimeoutError(
        f"Telegram did not confirm the message within {timeout:g}s. It is still pending, "
        "and is abandoned if the client closes now. Wait longer with a larger timeout."
    )


def unsent_in_chat(client: TelegramClient, chat_id: int, *, scan: int = 50) -> list[dict[str, Any]]:
    """Outgoing messages among a chat's newest `scan` that were never delivered.

    Pending ones sit in TDLib's log, and it starts them again the next time it
    runs if they are under a day old, so a client that exited before an upload
    finished leaves one behind, and sending the file again makes two. Failed
    ones are not started again by TDLib. Reads the local history only, a page
    at a time: TDLib may answer with fewer messages than asked for while more
    are there. A courtesy check, so a failure to read it is no news.
    """
    if scan < 1:
        raise ValueError(f"scan must be positive, got {scan!r}.")
    stuck: list[dict[str, Any]] = []
    pages = history_pages(client, chat_id, limit=min(scan, 100), only_local=True)
    try:
        for message in paginate(pages, maximum=scan):
            state = sending_state_of(message)
            if message.get("is_outgoing") and state is not None:
                stuck.append(
                    {
                        "message_id": message.get("id"),
                        "file_name": (media_of(message) or {}).get("file_name"),
                        "sending_state": state,
                    }
                )
    except TelegramError:
        pass
    return stuck
