"""Media: download / upload / send photo/file/voice/video/sticker/gif."""

from __future__ import annotations

import queue
import time
from pathlib import Path
from typing import Any

from tdelegram import normalize
from tdelegram.api.chats import resolve_id
from tdelegram.client import TelegramClient
from tdelegram.errors import TelegramError, TelegramTimeoutError, from_td_error
from tdelegram.files import download as _download
from tdelegram.files import send_and_wait, unsent_in_chat
from tdelegram.files import send_file as _send_file


def _get_message_media(client: TelegramClient, chat_id: int, message_id: int) -> dict[str, Any]:
    message = client.call("getMessage", {"chat_id": chat_id, "message_id": message_id})
    return normalize.media_of(message) or {}


def download(client: TelegramClient, file_id: int, *, timeout: float = 300.0) -> dict[str, Any]:
    return _download(client, file_id, timeout=timeout)


def download_message_file(
    client: TelegramClient, chat_ref: str | int, message_id: int, *, timeout: float = 300.0
) -> dict[str, Any]:
    """Download the file a message carries, whatever kind of media it is."""
    chat_id = resolve_id(client, chat_ref)
    media = _get_message_media(client, chat_id, message_id)
    file_id = media.get("file_id")
    if not isinstance(file_id, int):
        raise ValueError(f"Message {message_id} has no downloadable file.")
    return _download(client, file_id, timeout=timeout)


def upload(
    client: TelegramClient,
    chat_ref: str | int,
    path: str | Path,
    *,
    caption: str = "",
    wait: bool = True,
    timeout: float = 60.0,
    allow_write: bool = False,
) -> dict[str, Any]:
    """Send a file as a document.

    TDLib answers `sendMessage` at once with a pending message and uploads in
    the background, so a caller that returns and closes the client straight
    away abandons the upload and the message never leaves. `wait` holds until
    TDLib reports the message sent or failed; `timeout` is how long that may
    go without the upload advancing. `wait=False` is for a caller whose client
    stays open to see the outcome.
    """
    if wait and timeout <= 0:
        raise ValueError("The upload timeout must be positive.")
    chat_id = resolve_id(client, chat_ref)

    def send() -> dict[str, Any]:
        return _send_file(client, chat_id, path, caption=caption, allow_write=allow_write)

    if not wait:
        return {
            "status": "pending",
            "pending_message": send(),
            "note": "delivery not confirmed; the upload is abandoned if the client closes now",
        }
    return send_and_wait(client, chat_id, send, timeout=timeout)


def unsent(client: TelegramClient, chat_ref: str | int) -> list[dict[str, Any]]:
    """Earlier sends to a chat that never went out, for a caller about to send again.

    TDLib starts such a send again itself the next time it runs, so the same file
    sent now may arrive twice. Empty when there is none, or the chat cannot be read.
    """
    try:
        return unsent_in_chat(client, resolve_id(client, chat_ref))
    except (TelegramError, ValueError):
        return []


def local_file(path: str | Path) -> dict[str, Any]:
    """An InputFile for a path on this machine.

    TDLib wraps it once more per media kind, in an input object that also
    carries the thumbnail and dimensions: inputMessagePhoto takes an
    inputPhoto, not an InputFile. The bare file is what older TDLib wanted,
    and the pinned one refuses every media send built that way.
    """
    return {"@type": "inputFileLocal", "path": str(Path(path).expanduser())}


def send_photo(
    client: TelegramClient,
    chat_ref: str | int,
    path: str | Path,
    *,
    caption: str = "",
    allow_write: bool = False,
) -> dict[str, Any]:
    return client.call(
        "sendMessage",
        {
            "chat_id": resolve_id(client, chat_ref),
            "input_message_content": {
                "@type": "inputMessagePhoto",
                "photo": {"@type": "inputPhoto", "photo": local_file(path)},
                "caption": {"@type": "formattedText", "text": caption, "entities": []},
            },
        },
        allow_write=allow_write,
    )


def send_video(
    client: TelegramClient,
    chat_ref: str | int,
    path: str | Path,
    *,
    caption: str = "",
    allow_write: bool = False,
) -> dict[str, Any]:
    return client.call(
        "sendMessage",
        {
            "chat_id": resolve_id(client, chat_ref),
            "input_message_content": {
                "@type": "inputMessageVideo",
                "video": {"@type": "inputVideo", "video": local_file(path)},
                "caption": {"@type": "formattedText", "text": caption, "entities": []},
            },
        },
        allow_write=allow_write,
    )


def send_voice(
    client: TelegramClient,
    chat_ref: str | int,
    path: str | Path,
    *,
    caption: str = "",
    allow_write: bool = False,
) -> dict[str, Any]:
    return client.call(
        "sendMessage",
        {
            "chat_id": resolve_id(client, chat_ref),
            "input_message_content": {
                "@type": "inputMessageVoiceNote",
                "voice_note": {"@type": "inputVoiceNote", "voice_note": local_file(path)},
                "caption": {"@type": "formattedText", "text": caption, "entities": []},
            },
        },
        allow_write=allow_write,
    )


def send_sticker(
    client: TelegramClient,
    chat_ref: str | int,
    sticker_file_id: int,
    *,
    allow_write: bool = False,
) -> dict[str, Any]:
    return client.call(
        "sendMessage",
        {
            "chat_id": resolve_id(client, chat_ref),
            "input_message_content": {
                "@type": "inputMessageSticker",
                # A numeric file id is a local one; inputFileRemote takes the
                # string remote id.
                "sticker": {
                    "@type": "inputSticker",
                    "sticker": {"@type": "inputFileId", "id": sticker_file_id},
                },
            },
        },
        allow_write=allow_write,
    )


def transcribe(
    client: TelegramClient,
    chat_ref: str | int,
    message_id: int,
    *,
    allow_write: bool = False,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """The words of a voice or video message.

    A transcript anyone has already asked for is kept on the message and comes
    back free. Otherwise recognizeSpeech is a write: Telegram counts it against
    the account's quota -- a few a week without Premium -- and the text arrives
    later, as an update, which this waits for.
    """
    if timeout <= 0:
        raise ValueError(f"timeout must be positive, got {timeout!r}.")
    chat_id = resolve_id(client, chat_ref)
    media = _get_message_media(client, chat_id, message_id)
    if media.get("kind") not in ("voice_note", "video_note"):
        raise ValueError(f"Message {message_id} is not a voice or video message.")
    found = {"chat_id": chat_id, "message_id": message_id}
    if media.get("transcript") is not None:
        return {**found, "transcript": media["transcript"], "cached": True}

    events: queue.Queue[dict[str, Any]] = queue.Queue()

    def _on_content(event: dict[str, Any]) -> None:
        if (
            event.get("@type") == "updateMessageContent"
            and event.get("chat_id") == chat_id
            and event.get("message_id") == message_id
        ):
            events.put(event)

    subscription = client.on_update(_on_content)
    try:
        client.call(
            "recognizeSpeech",
            {"chat_id": chat_id, "message_id": message_id},
            allow_write=allow_write,
        )
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                event = events.get(timeout=min(0.5, remaining))
            except queue.Empty:
                continue
            content = event.get("new_content") or {}
            holder = content.get("voice_note") or content.get("video_note") or {}
            result = holder.get("speech_recognition_result") or {}
            if result.get("@type") == "speechRecognitionResultText":
                trial = client.latest_update("updateSpeechRecognitionTrial") or {}
                left = trial.get("left_count")
                return {
                    **found,
                    "transcript": result.get("text"),
                    "cached": False,
                    "free_left": left,
                }
            if result.get("@type") == "speechRecognitionResultError":
                error = result.get("error") or {}
                raise from_td_error(
                    {
                        "code": int(error.get("code") or 400),
                        "message": str(error.get("message") or "speech recognition failed"),
                    },
                    "recognizeSpeech",
                )
        raise TelegramTimeoutError(f"No transcript arrived within {timeout:g}s.")
    finally:
        subscription.unsubscribe()
