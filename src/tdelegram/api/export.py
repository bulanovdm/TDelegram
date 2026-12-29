"""Resumable chat export: every message as a record, and optionally its file.

An export is a directory. `messages.jsonl` gets one record per message,
`chat.json` the chat itself, and `state.json` the stretch of history already
on disk -- so a re-run fetches only what is missing: first anything newer than
the newest message saved, then anything older than the oldest, until the
chat's beginning or `since`. Stop it at any point, or give it `maximum`, and
the next run carries on from there. Telegram Desktop's export can do neither,
and has no command line.

The walk holds one page at a time, so a chat of any length exports in constant
memory. The price is order: records are written as they are fetched, newest
first within a run, so sort on `message_id` when order matters. A run killed
between writing a page and saving its checkpoint repeats up to that page on
the next run; dedupe on `message_id` if one was.

Media are copied out only where Telegram lets them be saved. A chat with
protected content, or a message that cannot be saved, gets a note in its
record instead of a file: that is the chat owner's call, not ours.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from tdelegram import normalize
from tdelegram.api.chats import detail_of, resolve
from tdelegram.api.users import SenderNames
from tdelegram.client import TelegramClient
from tdelegram.dates import parse_date
from tdelegram.errors import TelegramError
from tdelegram.files import download
from tdelegram.paging import history_pages, paginate_pages

MESSAGES = "messages.jsonl"
STATE = "state.json"
CHAT = "chat.json"
MEDIA = "media"
# How often, in messages, the checkpoint catches up with the file.
CHECKPOINT_EVERY = 100
_SAFE_NAME_RE = re.compile(r"[^\w.\-]+")


def export_chat(
    client: TelegramClient,
    chat_ref: str | int,
    out_dir: str | Path,
    *,
    since: str | int | None = None,
    media: bool = False,
    maximum: int | None = None,
    media_prefetch: int = 4,
) -> dict[str, Any]:
    """Bring the export in `out_dir` up to date. Returns a summary of the run."""
    if maximum is not None and maximum <= 0:
        raise ValueError(f"maximum must be positive, got {maximum!r}.")
    if media_prefetch < 0:
        raise ValueError(f"media_prefetch must be non-negative, got {media_prefetch!r}.")
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    chat = resolve(client, chat_ref)
    chat_id = int(chat["id"])
    state = _load_state(out, chat_id)
    since_ts = since if isinstance(since, int) else parse_date(since)
    if state.get("older_complete") and _widens(state.get("since"), since_ts):
        # A longer window than any run so far has covered: the bottom of the
        # covered stretch is no longer the bottom of the wanted one.
        state["older_complete"] = False
        state["complete"] = False
    if state["newest_id"] is None:
        # Nothing saved yet: an empty chat, or all of it older than --since.
        # With no newest message to catch up from, only a fresh walk from the
        # top can find what arrived since, so such an export is never done --
        # marking it complete left every later run fetching nothing, forever.
        state["complete"] = False

    record = normalize.chat_record(chat, detail=detail_of(client, chat))
    (out / CHAT).write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", "utf-8")
    writer = _Writer(client, out, chat, media=media)
    run = _Run(client, chat_id, state, writer, out, maximum, media_prefetch=media_prefetch)
    try:
        if state["newest_id"] is not None:
            resuming = bool(state.get("upper"))
            run.newer()
            if resuming and not state.get("upper") and not run.exhausted:
                # The resumed walk began below its old high-water mark.
                # Include arrivals since the interrupted run before claiming
                # that the export is up to date.
                run.newer()
        # The two directions complete independently: the bottom of the
        # covered stretch stays covered while a newer gap is still open,
        # and a fresh walk (no newest anchor) always runs.
        if not run.exhausted and (
            state["newest_id"] is None or not state.get("older_complete")
        ):
            run.older(since_ts)
    finally:
        writer.close()
        # Overall completeness is the conjunction, recomputed at every save
        # point that matters: bottom reached, no saved gap still open, and
        # an anchor message saved to resume from.
        state["complete"] = bool(
            state.get("older_complete")
            and not state.get("upper")
            and state["newest_id"] is not None
        )
        _save_state(out, state)
    return {
        "chat_id": chat_id,
        "title": chat.get("title"),
        "written": run.written,
        "exported": state["exported"],
        "newest_id": state["newest_id"],
        "oldest_id": state["oldest_id"],
        "complete": state["complete"],
        "media_saved": writer.media_saved,
        "media_skipped": writer.media_skipped,
        "out": str(out),
    }


def _widens(covered: int | None, wanted: int | None) -> bool:
    """Whether `wanted` reaches further back than the `covered` window did."""
    if covered is None:
        return False  # the whole history was already exported
    return wanted is None or wanted < covered


def _load_state(out: Path, chat_id: int) -> dict[str, Any]:
    path = out / STATE
    if not path.exists():
        return {
            "chat_id": chat_id,
            "newest_id": None,
            "oldest_id": None,
            "complete": False,
            "older_complete": False,
            "since": None,
            "exported": 0,
        }
    state: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if state.get("chat_id") != chat_id:
        raise ValueError(
            f"{out} holds an export of chat {state.get('chat_id')}, not {chat_id}; "
            "give this chat its own --out."
        )
    # Compatibility with checkpoints written before the two directions were
    # tracked separately: the old `complete` was this run's older-direction
    # verdict, and a saved `upper` gap means newer was unfinished however
    # complete the summary claimed to be.
    if "older_complete" not in state:
        state["older_complete"] = bool(state.get("complete"))
    if state.get("upper"):
        state["complete"] = False
    return state


def _save_state(out: Path, state: dict[str, Any]) -> None:
    # Replace rather than rewrite, so a kill mid-write cannot leave half a file.
    scratch = out / f"{STATE}.tmp"
    scratch.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    scratch.replace(out / STATE)


class _Run:
    def __init__(
        self,
        client: TelegramClient,
        chat_id: int,
        state: dict[str, Any],
        writer: _Writer,
        out: Path,
        maximum: int | None,
        *,
        media_prefetch: int = 4,
    ) -> None:
        self._client = client
        self._chat_id = chat_id
        self._state = state
        self._writer = writer
        self._out = out
        self._maximum = maximum
        self._media_prefetch = media_prefetch
        self.written = 0
        self.exhausted = False

    def _walk_pages(self, start: int) -> tuple[Iterator[list[dict[str, Any]]], dict[str, Any]]:
        """Pages from `start` (0: the newest) back towards the beginning.

        The flag says how the walk ended: True only when a fetch came back
        empty -- the beginning of the history, proven. A walk can also end
        on a page with nothing fresh or a cursor that stops advancing;
        treating those stalls as the beginning (as this used to) persisted
        complete=true for a stretch nobody had reached, and a since=None
        checkpoint then made the false bottom permanent.
        """
        ended: dict[str, Any] = {"clean": False, "last_ids": [], "last_cursor": None}
        fetch = history_pages(self._client, self._chat_id)

        def _fetch(cursor: int) -> tuple[list[dict[str, Any]], int | None]:
            items, nxt = fetch(cursor)
            # Remember the last page: how the walk ends is decided from it
            # (see `older`), because paginate stops the same way for a
            # genuine end and for a stalled, repeating page.
            ended["last_ids"] = [int(m.get("id") or 0) for m in items]
            ended["last_cursor"] = cursor
            if not items:
                ended["clean"] = True
            return items, nxt

        return paginate_pages(_fetch, start=start), ended

    def _counted(self) -> bool:
        """Count a message just written; False once this run's budget is spent.

        Called only after the write and the move of the resume point, in that
        order: a write cut short by Ctrl-C, a failed download or a full disk
        must not leave the checkpoint past a message that is not on disk. The
        worst an interruption between the two can do is repeat one message.
        """
        self.written += 1
        self._state["exported"] += 1
        if self.written % CHECKPOINT_EVERY == 0:
            self._checkpoint()
        if self._maximum is not None and self.written >= self._maximum:
            self.exhausted = True
            return False
        return True

    def _checkpoint(self) -> None:
        self._writer.flush()
        _save_state(self._out, self._state)

    def _remaining(self) -> int | None:
        return None if self._maximum is None else max(0, self._maximum - self.written)

    def _write_page(
        self, to_write: list[dict[str, Any]], on_written: Any
    ) -> bool:
        """Prefetch senders and slide media prefetch window over `to_write`.

        Returns True when the run budget is exhausted.
        """
        self._writer.prefetch_senders(to_write)
        media_queue = self._writer.eligible_media_ids(to_write)
        pending_set = set(media_queue)
        next_prefetch = (
            self._writer.kick_media_prefetch(media_queue, 0, self._media_prefetch)
            if self._media_prefetch > 1
            else 0
        )
        try:
            for message in to_write:
                self._writer.write(message)
                if pending_set and self._media_prefetch > 1 and next_prefetch < len(media_queue):
                    found = normalize.media_of(message)
                    fid = found.get("file_id") if found else None
                    if isinstance(fid, int) and fid in pending_set:
                        pending_set.discard(fid)
                        next_prefetch = self._writer.kick_media_prefetch(
                            media_queue, next_prefetch, 1
                        )
                on_written(int(message.get("id") or 0))
                if not self._counted():
                    return True
        finally:
            self._writer.clear_prefetched_media()
        return False

    def newer(self) -> None:
        """Everything above the newest message already saved.

        Walking down from the top, the gap only closes when the walk reaches
        what is saved, so an interrupted walk is kept as its own stretch,
        `upper`, and the next run resumes beneath it instead of starting over.
        """
        state = self._state
        saved = int(state["newest_id"])
        upper: dict[str, int] = dict(state.get("upper") or {})
        if upper:
            state["complete"] = False  # a saved gap is open, whatever older said
        pages, ended = self._walk_pages(upper.get("low", 0))
        reached_saved = False

        def _mark(mid: int) -> None:
            upper.setdefault("high", mid)
            upper["low"] = mid
            state["upper"] = upper

        for page in pages:
            to_write: list[dict[str, Any]] = []
            remaining = self._remaining()
            for message in page:
                mid = int(message.get("id") or 0)
                if mid <= saved:
                    reached_saved = True
                    break
                state["complete"] = False  # newer messages exist above the anchor
                if upper and mid >= upper["low"]:
                    continue  # written by the interrupted run
                to_write.append(message)
                if remaining is not None and len(to_write) >= remaining:
                    break
            if to_write and self._write_page(to_write, _mark):
                return
            if reached_saved:
                break
        if not reached_saved and not ended["clean"]:
            # A repeated page is not proof that we reached the saved range.
            # Keep its checkpoint so the next attempt can still fill the gap.
            return
        # Reaching the saved anchor closed the gap: the newest stretch is
        # current again, so an older-complete export is complete -- and the
        # next run revisits the newest from the top as usual.
        state["newest_id"] = upper.get("high", saved)
        state.pop("upper", None)
        if state.get("older_complete"):
            state["complete"] = True

    def older(self, since_ts: int | None) -> None:
        """Everything below the oldest message saved, back to `since` or the start."""
        state = self._state
        pages, ended = self._walk_pages(state["oldest_id"] or 0)

        def _mark(mid: int) -> None:
            if state["newest_id"] is None:
                state["newest_id"] = mid
            state["oldest_id"] = mid

        for page in pages:
            to_write: list[dict[str, Any]] = []
            hit_since = False
            remaining = self._remaining()
            for message in page:
                mid = int(message.get("id") or 0)
                if state["oldest_id"] is not None and mid >= state["oldest_id"]:
                    continue
                date = message.get("date")
                if since_ts is not None and isinstance(date, int) and date < since_ts:
                    hit_since = True
                    break
                to_write.append(message)
                if remaining is not None and len(to_write) >= remaining:
                    break
            if to_write and self._write_page(to_write, _mark):
                return
            if hit_since:
                state.update(complete=True, older_complete=True, since=since_ts)
                return
        # paginate also stops on a page with nothing fresh -- which is how a
        # walk normally ends: the final fetch starts from the oldest message
        # (cursors are inclusive) and returns only that message, already
        # yielded. That single-boundary-message page is a genuine end. A
        # stalled walk instead repeats a whole page of already-seen items.
        clean = ended["clean"] or (
            ended["last_ids"] == [int(state["oldest_id"] or 0)]
            and ended["last_cursor"] == int(state["oldest_id"] or 0)
            and state["oldest_id"] is not None
        )
        if clean:
            state.update(older_complete=True, since=None)
            if state["newest_id"] is not None and not state.get("upper"):
                state["complete"] = True
        else:
            # The walk stalled (a repeated page, a cursor that stopped
            # advancing) before proving it reached the beginning.
            state["older_complete"] = False
            state["complete"] = False


class _Writer:
    def __init__(
        self, client: TelegramClient, out: Path, chat: dict[str, Any], *, media: bool
    ) -> None:
        self._client = client
        self._out = out
        self._media = media
        self._protected = bool(chat.get("has_protected_content"))
        self._names = SenderNames(client)
        chat_id = chat.get("id")
        if isinstance(chat_id, int):
            self._names.seed_chat(chat_id, chat.get("title"))
        self._file = (out / MESSAGES).open("a", encoding="utf-8")
        self._media_dir_ready = False
        self._prefetched_media: dict[int, dict[str, Any]] = {}
        self.media_saved = 0
        self.media_skipped = 0

    def prefetch_senders(self, messages: list[dict[str, Any]]) -> None:
        self._names.prefetch(messages)

    def eligible_media_ids(self, messages: list[dict[str, Any]]) -> list[int]:
        if not self._media or self._protected:
            return []
        ids: list[int] = []
        seen: set[int] = set()
        for message in messages:
            if message.get("can_be_saved") is False:
                continue
            found = normalize.media_of(message)
            file_id = found.get("file_id") if found else None
            if isinstance(file_id, int) and file_id not in seen:
                seen.add(file_id)
                ids.append(file_id)
        return ids

    def kick_media_prefetch(self, file_ids: list[int], start: int, count: int) -> int:
        if count <= 0 or start >= len(file_ids) or not self._media or self._protected:
            return start
        batch = file_ids[start : start + count]
        if not batch:
            return start
        results = self._client.call_batch_tolerant(
            [
                (
                    "downloadFile",
                    {
                        "file_id": fid,
                        "priority": 1,
                        "offset": 0,
                        "limit": 0,
                        "synchronous": False,
                    },
                )
                for fid in batch
            ],
            concurrency=len(batch),
        )
        for fid, res in zip(batch, results, strict=True):
            if res is not None and (res.get("local") or {}).get("is_downloading_completed"):
                self._prefetched_media[fid] = res
        return start + len(batch)

    def clear_prefetched_media(self) -> None:
        self._prefetched_media.clear()

    def write(self, message: dict[str, Any]) -> None:
        record = self._names.label(normalize.message_record(message))
        if self._media and record.get("media"):
            self._save_media(message, record)
        self._file.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")

    def _save_media(self, message: dict[str, Any], record: dict[str, Any]) -> None:
        if self._protected or message.get("can_be_saved") is False:
            record["media_skipped"] = "protected content: this chat does not allow saving it"
            self.media_skipped += 1
            return
        found = record["media"]
        try:
            fid = int(found["file_id"])
            prefetched = self._prefetched_media.pop(fid, None)
            file = prefetched if prefetched is not None else download(self._client, fid)
        except (TelegramError, KeyError, TypeError, ValueError) as exc:
            record["media_error"] = str(exc)
            return
        local = file.get("local") or {}
        source = local.get("path")
        if not source or not local.get("is_downloading_completed"):
            record["media_error"] = "the download did not complete"
            return
        fallback = f"{found.get('kind', 'file')}{Path(source).suffix}"
        name = safe_name(found.get("file_name") or fallback)
        target = self._out / MEDIA / f"{record['message_id']}-{name}"
        try:
            if not self._media_dir_ready:
                target.parent.mkdir(exist_ok=True)
                self._media_dir_ready = True
            shutil.copyfile(source, target)
        except OSError as exc:
            record["media_error"] = str(exc)
            return
        record["media_path"] = str(target.relative_to(self._out))
        self.media_saved += 1

    def flush(self) -> None:
        self._file.flush()

    def close(self) -> None:
        self._file.close()


def safe_name(name: str) -> str:
    """A file name that cannot climb out of the media directory or break a shell."""
    cleaned = _SAFE_NAME_RE.sub("_", name).lstrip(".")
    return cleaned[:120] or "file"
