"""Resumable export: what is on disk is never fetched twice, and nothing is lost."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tdelegram.api import export
from tdelegram.client import TelegramClient
from tdelegram.transport import FakeTransport

CHAT_ID = -1001234


def _message(mid: int, *, date: int | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "@type": "message",
        "id": mid,
        "chat_id": CHAT_ID,
        "date": date if date is not None else 1_700_000_000 + mid * 60,
        "sender_id": {"@type": "messageSenderUser", "user_id": 7},
        "content": {"@type": "messageText", "text": {"text": f"message {mid}"}},
        **extra,
    }


class History:
    """A chat whose history pages the way TDLib's does: from_message_id is
    inclusive, 0 means the newest, and pages come small."""

    def __init__(self, transport: FakeTransport, count: int, **chat: Any) -> None:
        self.messages = {mid: _message(mid) for mid in range(1, count + 1)}
        transport.add_simple_response(
            "searchPublicChat",
            {
                "@type": "chat",
                "id": CHAT_ID,
                "title": "Archive me",
                "type": {"@type": "chatTypeSupergroup", "supergroup_id": 1234},
                **chat,
            },
        )
        transport.add_response(lambda r: r.get("@type") == "getChatHistory", self._page)

    def add(self, *mids: int, **extra: Any) -> None:
        for mid in mids:
            self.messages[mid] = _message(mid, **extra)

    def _page(self, request: dict[str, Any]) -> dict[str, Any]:
        start = request["from_message_id"]
        ids = sorted((m for m in self.messages if start == 0 or m <= start), reverse=True)
        return {"@type": "messages", "messages": [self.messages[m] for m in ids[:3]]}


def _records(out: Path) -> list[dict[str, Any]]:
    lines = (out / export.MESSAGES).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _ids(out: Path) -> list[int]:
    return [record["message_id"] for record in _records(out)]


def test_a_first_export_takes_the_whole_history(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    History(transport, 7)
    summary = export.export_chat(client, "archive", tmp_path)
    assert summary["written"] == 7 and summary["complete"] is True
    assert sorted(_ids(tmp_path)) == list(range(1, 8))
    state = json.loads((tmp_path / export.STATE).read_text())
    assert (state["newest_id"], state["oldest_id"]) == (7, 1)
    assert json.loads((tmp_path / export.CHAT).read_text())["title"] == "Archive me"
    marking = {"openChat", "viewMessages", "readAllChatMentions", "readAllChatReactions"}
    assert not marking & {req.get("@type") for _, req in transport.sent}, "exporting reads only"


def test_a_rerun_fetches_only_what_is_new(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    history = History(transport, 5)
    export.export_chat(client, "archive", tmp_path)
    history.add(6, 7)
    summary = export.export_chat(client, "archive", tmp_path)
    assert summary["written"] == 2 and summary["exported"] == 7
    assert sorted(_ids(tmp_path)) == list(range(1, 8)), "nothing twice, nothing missing"
    assert export.export_chat(client, "archive", tmp_path)["written"] == 0


def test_a_stopped_export_carries_on_where_it_stopped(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    History(transport, 8)
    first = export.export_chat(client, "archive", tmp_path, maximum=3)
    assert first["written"] == 3 and first["complete"] is False
    second = export.export_chat(client, "archive", tmp_path)
    assert second["written"] == 5 and second["complete"] is True
    assert sorted(_ids(tmp_path)) == list(range(1, 9))


def test_an_interrupted_catch_up_does_not_leave_a_gap(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    """Walking down to what is saved, the gap only closes at the bottom.

    If the run stops halfway, marking the newest message as saved would lose
    everything between it and the old newest for good.
    """
    history = History(transport, 4)
    export.export_chat(client, "archive", tmp_path)
    history.add(5, 6, 7, 8, 9)
    stopped = export.export_chat(client, "archive", tmp_path, maximum=2)
    assert stopped["written"] == 2 and stopped["newest_id"] == 4, "the gap is still open"
    assert stopped["complete"] is False, "a saved gap is not a complete export"
    persisted = json.loads((tmp_path / export.STATE).read_text())
    assert persisted["complete"] is False and persisted["upper"]
    resumed = export.export_chat(client, "archive", tmp_path)
    assert resumed["written"] == 3 and resumed["newest_id"] == 9
    assert sorted(_ids(tmp_path)) == list(range(1, 10))


def test_a_stalled_walk_is_not_the_beginning_of_history(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    """A repeated page ends the walk without proving the beginning was reached."""
    messages = {mid: _message(mid) for mid in range(1, 10)}
    transport.add_simple_response(
        "searchPublicChat",
        {"@type": "chat", "id": CHAT_ID, "title": "Archive me",
         "type": {"@type": "chatTypeSupergroup", "supergroup_id": 1234}},
    )
    stalled = {"on": True}

    def _page(request: dict[str, Any]) -> dict[str, Any]:
        start = request["from_message_id"]
        if stalled["on"] and start == 5:
            # The same page again: nothing fresh, so the walk stops here.
            return {"@type": "messages", "messages": [messages[m] for m in (7, 6, 5)]}
        ids = sorted((m for m in messages if start == 0 or m <= start), reverse=True)
        return {"@type": "messages", "messages": [messages[m] for m in ids[:3]]}

    transport.add_response(lambda r: r.get("@type") == "getChatHistory", _page)
    first = export.export_chat(client, "archive", tmp_path)
    assert first["complete"] is False, "a stall is not the end of the history"
    assert sorted(_ids(tmp_path)) == [5, 6, 7, 8, 9]
    stalled["on"] = False
    second = export.export_chat(client, "archive", tmp_path)
    assert second["complete"] is True
    assert sorted(_ids(tmp_path)) == list(range(1, 10))


def test_since_bounds_the_walk_and_a_wider_window_reopens_it(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    history = History(transport, 0)
    for mid, day in [(5, 30), (4, 20), (3, 10), (2, 5), (1, 1)]:
        history.add(mid, date=day * 86400)
    narrow = export.export_chat(client, "archive", tmp_path, since=15 * 86400)
    assert narrow["complete"] is True and sorted(_ids(tmp_path)) == [4, 5]
    assert export.export_chat(client, "archive", tmp_path, since=25 * 86400)["written"] == 0
    wider = export.export_chat(client, "archive", tmp_path)
    assert wider["written"] == 3 and sorted(_ids(tmp_path)) == [1, 2, 3, 4, 5]


def test_media_is_saved_beside_the_records(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    history = History(transport, 1)
    history.add(
        2,
        content={
            "@type": "messageDocument",
            "document": {"file_name": "../../etc/report.pdf", "document": {"id": 55}},
        },
    )
    cached = tmp_path / "tdlib-cache.bin"
    cached.write_bytes(b"%PDF-1.7")
    local = {"path": str(cached), "is_downloading_completed": True}
    transport.add_simple_response("downloadFile", {"@type": "file", "id": 55, "local": local})
    out = tmp_path / "export"
    summary = export.export_chat(client, "archive", out, media=True)
    assert summary["media_saved"] == 1
    record = next(r for r in _records(out) if r["message_id"] == 2)
    saved = out / record["media_path"]
    assert saved.read_bytes() == b"%PDF-1.7"
    assert saved.parent == out / export.MEDIA, "a file name must not climb out of media/"


@pytest.mark.parametrize(
    "chat,message",
    [({"has_protected_content": True}, {}), ({}, {"can_be_saved": False})],
    ids=["protected chat", "unsaveable message"],
)
def test_media_the_chat_forbids_saving_is_not_saved(
    client: TelegramClient,
    transport: FakeTransport,
    tmp_path: Path,
    chat: dict[str, Any],
    message: dict[str, Any],
) -> None:
    history = History(transport, 0, **chat)
    history.add(
        1,
        content={"@type": "messageVideo", "video": {"file_name": "v.mp4", "video": {"id": 9}}},
        **message,
    )
    summary = export.export_chat(client, "archive", tmp_path, media=True)
    assert summary["media_saved"] == 0 and summary["media_skipped"] == 1
    assert "protected" in _records(tmp_path)[0]["media_skipped"]
    assert not any(req.get("@type") == "downloadFile" for _, req in transport.sent)


def test_one_directory_holds_one_chat(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    History(transport, 2)
    export.export_chat(client, "archive", tmp_path)
    state = json.loads((tmp_path / export.STATE).read_text())
    state["chat_id"] = 42
    (tmp_path / export.STATE).write_text(json.dumps(state))
    with pytest.raises(ValueError, match="its own --out"):
        export.export_chat(client, "archive", tmp_path)


def test_safe_names() -> None:
    assert export.safe_name("../../etc/passwd") == "_.._etc_passwd"
    assert export.safe_name("отчёт 2026.pdf") == "отчёт_2026.pdf"
    assert export.safe_name("") == "file"


def test_a_first_run_that_saved_nothing_still_picks_up_new_messages(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    """Regression: an empty first run marked the export complete with nothing
    saved, and with no newest message to catch up from, no later run fetched
    anything -- ever."""
    history = History(transport, 0)
    assert export.export_chat(client, "archive", tmp_path)["written"] == 0
    history.add(1, 2, 3)
    later = export.export_chat(client, "archive", tmp_path)
    assert later["written"] == 3 and sorted(_ids(tmp_path)) == [1, 2, 3]


def test_a_quiet_chat_under_since_still_picks_up_new_messages(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    """The same trap through --since: everything older than the window, so a
    cron job re-running with the same window saw nothing new forever."""
    history = History(transport, 0)
    history.add(1, date=10 * 86400)
    assert export.export_chat(client, "archive", tmp_path, since=20 * 86400)["written"] == 0
    history.add(2, date=30 * 86400)
    later = export.export_chat(client, "archive", tmp_path, since=20 * 86400)
    assert later["written"] == 1 and _ids(tmp_path) == [2]


@pytest.mark.parametrize("phase", ["older", "newer"])
def test_an_interrupted_write_is_not_skipped_on_resume(
    client: TelegramClient,
    transport: FakeTransport,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    """Regression: the resume point moved past a message before it was written.

    A Ctrl-C during a media download or a sender lookup saved a checkpoint
    beyond a message that was never written, and the next run skipped it.
    """
    history = History(transport, 5)
    if phase == "newer":
        history.messages = {m: v for m, v in history.messages.items() if m <= 2}
        export.export_chat(client, "archive", tmp_path)
        history.add(3, 4, 5)
    original = export._Writer.write
    calls = {"n": 0}

    def _interrupted(self: Any, message: dict[str, Any]) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt
        original(self, message)

    monkeypatch.setattr(export._Writer, "write", _interrupted)
    with pytest.raises(KeyboardInterrupt):
        export.export_chat(client, "archive", tmp_path)
    monkeypatch.setattr(export._Writer, "write", original)
    export.export_chat(client, "archive", tmp_path)
    assert sorted(_ids(tmp_path)) == [1, 2, 3, 4, 5], "a message was lost to the interruption"


def test_resume_catches_arrivals_above_the_interrupted_run(client, transport, tmp_path) -> None:
    history = History(transport, 4)
    export.export_chat(client, "archive", tmp_path)
    history.add(5, 6, 7, 8)
    export.export_chat(client, "archive", tmp_path, maximum=2)
    history.add(9, 10)
    summary = export.export_chat(client, "archive", tmp_path)
    assert summary["complete"] is True and summary["newest_id"] == 10
    assert sorted(_ids(tmp_path)) == list(range(1, 11))


def test_a_stalled_catch_up_does_not_skip_the_gap(client, transport, tmp_path) -> None:
    class StallingHistory(History):
        stalled = False

        def _page(self, request: dict[str, Any]) -> dict[str, Any]:
            if self.stalled and request["from_message_id"] == 7:
                return {"@type": "messages", "messages": [self.messages[i] for i in (9, 8, 7)]}
            return super()._page(request)

    history = StallingHistory(transport, 4)
    export.export_chat(client, "archive", tmp_path)
    history.add(5, 6, 7, 8, 9)
    history.stalled = True
    summary = export.export_chat(client, "archive", tmp_path)
    assert summary["complete"] is False and summary["newest_id"] == 4
    history.stalled = False
    assert export.export_chat(client, "archive", tmp_path)["complete"] is True
    assert sorted(_ids(tmp_path)) == list(range(1, 10))


def test_old_checkpoint_resumes_without_losing_arrivals_or_repeating_the_gap(
    transport, client, tmp_path, monkeypatch
) -> None:
    history = History(transport, 3)
    export.export_chat(client, "archive", tmp_path)
    history.add(4, 5, 6, 7)
    export.export_chat(client, "archive", tmp_path, maximum=2)
    checkpoint = tmp_path / export.STATE
    state = json.loads(checkpoint.read_text())
    state.pop("older_complete")
    state["complete"] = True  # the previous release could set this with an open upper gap
    checkpoint.write_text(json.dumps(state))
    history.add(8)
    monkeypatch.setattr(export, "CHECKPOINT_EVERY", 1)
    summary = export.export_chat(client, "archive", tmp_path)
    assert summary["complete"] and summary["written"] == 3
    assert sorted(_ids(tmp_path)) == list(range(1, 9))


def test_nonpositive_export_limit_does_not_touch_the_destination(client, tmp_path) -> None:
    destination = tmp_path / "export"
    with pytest.raises(ValueError, match="positive"):
        export.export_chat(client, "archive", destination, maximum=0)
    assert not destination.exists()


def test_media_prefetch_downloads_only_eligible_in_range_files(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    history = History(transport, 0)
    cached: dict[int, Path] = {}
    for mid in range(1, 7):
        fid = 100 + mid
        p = tmp_path / f"f{fid}.bin"
        p.write_bytes(f"data-{fid}".encode())
        cached[fid] = p
        history.add(
            mid,
            content={
                "@type": "messageDocument",
                "document": {"file_name": f"d{mid}.bin", "document": {"id": fid}},
            },
            can_be_saved=(mid != 5),
        )
    transport.add_response(
        lambda r: r.get("@type") == "downloadFile",
        lambda r: {
            "@type": "file",
            "id": r["file_id"],
            "local": {
                "path": str(cached[r["file_id"]]),
                "is_downloading_completed": True,
            },
        },
    )
    out = tmp_path / "export"
    summary = export.export_chat(client, "archive", out, media=True, maximum=3, media_prefetch=4)
    assert summary["written"] == 3 and summary["media_saved"] == 2
    assert summary["media_skipped"] == 1
    requested_fids = sorted(
        req["file_id"] for _, req in transport.sent if req.get("@type") == "downloadFile"
    )
    # Newest 3 messages are ids 6, 5, 4 -> fids 106, 105 (can_be_saved=False skipped), 104.
    assert requested_fids == [104, 106]
    # Also ensure resumed export writes compact JSONL and downloads remaining files.
    resumed = export.export_chat(client, "archive", out, media=True, media_prefetch=4)
    assert resumed["written"] == 3 and resumed["media_saved"] == 3
    assert resumed["media_skipped"] == 0
    first_line = (out / export.MESSAGES).read_text(encoding="utf-8").splitlines()[0]
    assert ": " not in first_line


def test_export_chat_with_int_id_fetches_chat_and_enforces_protected_content(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    history = History(transport, 0, has_protected_content=True)
    transport.add_simple_response(
        "getChat",
        {
            "@type": "chat",
            "id": CHAT_ID,
            "title": "Archive me",
            "type": {"@type": "chatTypeSupergroup", "supergroup_id": 1234},
            "has_protected_content": True,
        },
    )
    history.add(
        1,
        content={
            "@type": "messageDocument",
            "document": {"file_name": "secret.pdf", "document": {"id": 99}},
        },
    )
    out = tmp_path / "protected-int"
    summary = export.export_chat(client, CHAT_ID, out, media=True)
    assert summary["media_saved"] == 0 and summary["media_skipped"] == 1
    assert not any(req.get("@type") == "downloadFile" for _, req in transport.sent)
    chat_json = json.loads((out / export.CHAT).read_text(encoding="utf-8"))
    assert chat_json["has_protected_content"] is True
    assert chat_json["title"] == "Archive me"


def test_export_records_media_error_when_copyfile_raises_oserror(
    client: TelegramClient, transport: FakeTransport, tmp_path: Path
) -> None:
    history = History(transport, 0)
    history.add(
        1,
        content={
            "@type": "messageDocument",
            "document": {"file_name": "gone.bin", "document": {"id": 77}},
        },
    )
    transport.add_simple_response(
        "downloadFile",
        {
            "@type": "file",
            "id": 77,
            "local": {
                "path": str(tmp_path / "does-not-exist.bin"),
                "is_downloading_completed": True,
            },
        },
    )
    out = tmp_path / "evicted"
    summary = export.export_chat(client, "archive", out, media=True, media_prefetch=0)
    assert summary["written"] == 1 and summary["media_saved"] == 0
    saved = json.loads((out / export.MESSAGES).read_text(encoding="utf-8").splitlines()[0])
    assert "media_error" in saved


