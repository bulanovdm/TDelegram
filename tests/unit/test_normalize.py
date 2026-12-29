"""Normalization, entities, dates, paging, errors."""

from __future__ import annotations


def test_message_record_links_and_entities() -> None:
    from tdelegram import normalize

    message = {
        "chat_id": 1,
        "id": 2,
        "date": 1700000000,
        "sender_id": {"@type": "messageSenderUser", "user_id": 3},
        "content": {
            "@type": "messageText",
            "text": {
                "@type": "formattedText",
                "text": "hi link",
                "entities": [
                    {
                        "offset": 3,
                        "length": 4,
                        "type": {"@type": "textEntityTypeTextUrl", "url": "https://example.com"},
                    }
                ],
            },
        },
    }
    record = normalize.message_record(message)
    assert record["text"] == "hi link"
    assert record["links"] == ["https://example.com"]
    assert record["date"] is not None
    # include_raw pressure valve
    record_raw = normalize.message_record(message, include_raw=True)
    assert record_raw["raw"] == message
    assert "raw" not in record


def test_chat_record_takes_names_and_counts_from_the_detail() -> None:
    from tdelegram import normalize

    chat = {"id": 5, "title": "t", "type": {"@type": "chatTypeSupergroup", "supergroup_id": 5}}
    supergroup = {
        "@type": "supergroup",
        "usernames": {"active_usernames": ["durov"]},
        "member_count": 0,
        "is_forum": False,
    }
    record = normalize.chat_record(chat, detail=supergroup)
    assert record["username"] == "durov"
    assert record["member_count"] is None, "0 means unknown for a supergroup, not empty"
    bare = normalize.chat_record(chat)
    assert bare["username"] is None and bare["usernames"] == []


def _message(**fields: object) -> dict:
    base: dict = {"@type": "message", "id": 9, "chat_id": -100, "date": 1700000000}
    base.update(fields)
    return base


def test_media_records_carry_the_file_id_download_needs() -> None:
    """Regression: records had no file id, so `media download` had nothing to take."""
    from tdelegram import normalize

    photo = _message(
        content={
            "@type": "messagePhoto",
            "photo": {
                "sizes": [
                    {"type": "s", "width": 90, "height": 90, "photo": {"id": 1, "size": 900}},
                    {"type": "y", "width": 1280, "height": 960, "photo": {"id": 2, "size": 90000}},
                ]
            },
            "caption": {"text": "sunset"},
        }
    )
    media = normalize.message_record(photo)["media"]
    assert media == {"kind": "photo", "file_id": 2, "size": 90000, "width": 1280, "height": 960}

    document = _message(
        content={
            "@type": "messageDocument",
            "document": {
                "file_name": "cv.pdf",
                "mime_type": "application/pdf",
                "document": {"id": 7, "size": 0, "expected_size": 1234},
            },
        }
    )
    record = normalize.message_record(document)
    assert record["media"]["file_id"] == 7 and record["media"]["size"] == 1234
    assert record["file_name"] == "cv.pdf", "the old top-level field still works"


def test_a_voice_note_file_is_found_and_its_transcript_kept() -> None:
    """A voice note keeps its file under `voice`, which the old walk never looked at."""
    from tdelegram import normalize

    voice = _message(
        content={
            "@type": "messageVoiceNote",
            "voice_note": {
                "duration": 14,
                "mime_type": "audio/ogg",
                "voice": {"id": 31, "size": 2048},
                "speech_recognition_result": {
                    "@type": "speechRecognitionResultText",
                    "text": "running ten minutes late",
                },
            },
        }
    )
    media = normalize.message_record(voice)["media"]
    assert media["kind"] == "voice_note" and media["file_id"] == 31
    assert media["transcript"] == "running ten minutes late"


def test_engagement_and_provenance_for_research() -> None:
    from tdelegram import normalize

    post = _message(
        is_channel_post=True,
        edit_date=1700000500,
        media_album_id="6012345678",
        author_signature="Desk",
        interaction_info={
            "view_count": 15000,
            "forward_count": 42,
            "reply_info": {"reply_count": 7},
            "reactions": {
                "reactions": [
                    {"type": {"@type": "reactionTypeEmoji", "emoji": "👍"}, "total_count": 90},
                    {"type": {"@type": "reactionTypeCustomEmoji", "custom_emoji_id": "55"},
                     "total_count": 3},
                    {"type": {"@type": "reactionTypePaid"}, "total_count": 1},
                ]
            },
        },
        forward_info={
            "date": 1690000000,
            "origin": {"@type": "messageOriginChannel", "chat_id": -1009, "message_id": 77},
        },
        content={"@type": "messageText", "text": {"text": "news"}},
    )
    record = normalize.message_record(post)
    assert (record["views"], record["forwards"], record["replies"]) == (15000, 42, 7)
    assert record["reactions"] == [
        {"reaction": "👍", "count": 90},
        {"reaction": "custom:55", "count": 3},
        {"reaction": "paid", "count": 1},
    ]
    origin = record["forwarded_from"]
    assert origin["type"] == "channel" and origin["message_id"] == 77
    assert origin["date"].startswith("2023-")
    assert record["album_id"] == "6012345678" and record["author_signature"] == "Desk"
    assert record["edit_date"] is not None
    plain = normalize.message_record(_message(content={"@type": "messageText"}))
    assert plain["views"] is None and plain["reactions"] == [] and plain["album_id"] is None


def test_inline_buttons_are_listed() -> None:
    from tdelegram import normalize

    message = _message(
        reply_markup={
            "@type": "replyMarkupInlineKeyboard",
            "rows": [
                [
                    {"text": "Yes", "type": {"@type": "inlineKeyboardButtonTypeCallback",
                                             "data": "eWVz"}},
                    {"text": "Site", "type": {"@type": "inlineKeyboardButtonTypeUrl",
                                              "url": "https://example.org"}},
                ]
            ],
        }
    )
    assert normalize.message_record(message)["buttons"] == [
        {"text": "Yes", "type": "callback"},
        {"text": "Site", "type": "url", "url": "https://example.org"},
    ]


def test_display_names() -> None:
    from tdelegram import normalize

    assert normalize.display_name({"first_name": "Ada", "last_name": "Lovelace"}) == "Ada Lovelace"
    assert normalize.display_name({"usernames": {"active_usernames": ["ada"]}}) == "@ada"
    assert normalize.display_name({"type": {"@type": "userTypeDeleted"}}) == "Deleted Account"
    assert normalize.display_name({}) is None


def test_parse_entities_via_execute() -> None:
    from tdelegram.entities import parse_entities
    from tdelegram.transport import FakeTransport

    transport = FakeTransport()
    formatted = parse_entities(transport, "**hi**", "markdown")
    assert formatted["@type"] == "formattedText"
    assert "**" not in formatted["text"]


def test_render_entities_uses_markdown_v2() -> None:
    """parse_entities asks TDLib for MarkdownV2, so the renderer must match it.

    This previously asserted `**hello**`, which V2 parses as plain text with
    no entity at all -- the renderer's output could not be read back.
    """
    from tdelegram.entities import render_entities

    def rendered(etype: str, mode: str = "markdown") -> str:
        return render_entities(
            {"text": "hello", "entities": [{"offset": 0, "length": 5, "type": {"@type": etype}}]},
            mode,
        )

    assert rendered("textEntityTypeBold") == "*hello*"
    assert rendered("textEntityTypeItalic") == "_hello_"
    assert rendered("textEntityTypeUnderline") == "__hello__"
    assert rendered("textEntityTypeStrikethrough") == "~hello~"
    assert rendered("textEntityTypeCode") == "`hello`"
    assert rendered("textEntityTypeBold", "html") == "<b>hello</b>"
    assert rendered("textEntityTypeUnderline", "html") == "<u>hello</u>"


def test_render_entities_utf16_offsets_and_nesting() -> None:
    """Emoji before an entity, and entities inside entities, render whole."""
    from tdelegram.entities import render_entities

    # 😀 is two UTF-16 code units: bold "ab" starts at unit offset 2.
    out = render_entities(
        {
            "text": "\U0001f600ab",
            "entities": [{"offset": 2, "length": 2, "type": {"@type": "textEntityTypeBold"}}],
        }
    )
    assert out == "\U0001f600*ab*"
    # An entity ending at the string end after an emoji is not dropped.
    out = render_entities(
        {
            "text": "a\U0001f600b",
            "entities": [{"offset": 3, "length": 1, "type": {"@type": "textEntityTypeItalic"}}],
        }
    )
    assert out == "a\U0001f600_b_"
    # Nested: bold containing italic renders both, uncrossed.
    out = render_entities(
        {
            "text": "hello world",
            "entities": [
                {"offset": 0, "length": 5, "type": {"@type": "textEntityTypeBold"}},
                {"offset": 1, "length": 3, "type": {"@type": "textEntityTypeItalic"}},
            ],
        }
    )
    assert out == "*h_ell_o* world"
    # Same span: stable nesting, no character eaten.
    out = render_entities(
        {
            "text": "hello",
            "entities": [
                {"offset": 0, "length": 5, "type": {"@type": "textEntityTypeBold"}},
                {"offset": 0, "length": 5, "type": {"@type": "textEntityTypeItalic"}},
            ],
        }
    )
    assert out == "*_hello_*"


def test_render_entities_escapes_for_its_syntax() -> None:
    from tdelegram.entities import render_entities

    bold = [{"offset": 0, "length": 5, "type": {"@type": "textEntityTypeBold"}}]
    assert render_entities({"text": "a*b_c", "entities": bold}) == r"*a\*b\_c*"
    assert render_entities({"text": "a*b_c", "entities": []}) == r"a\*b\_c"
    code = [{"offset": 0, "length": 3, "type": {"@type": "textEntityTypeCode"}}]
    assert render_entities({"text": "a*b", "entities": code}) == "`a*b`"
    link = [
        {
            "offset": 0,
            "length": 1,
            "type": {"@type": "textEntityTypeTextUrl", "url": "https://e.com/a)b c"},
        }
    ]
    assert render_entities({"text": "x", "entities": link}) == r"[x](https://e.com/a\)b%20c)"
    assert render_entities({"text": 'a < b & "q"', "entities": [
        {"offset": 0, "length": 11, "type": {"@type": "textEntityTypeBold"}}
    ]}, "html") == '<b>a &lt; b &amp; "q"</b>'
    link_html = [
        {
            "offset": 0,
            "length": 1,
            "type": {"@type": "textEntityTypeTextUrl", "url": 'https://e.com/?a="1"'},
        }
    ]
    assert render_entities({"text": "x", "entities": link_html}, "html") == (
        '<a href="https://e.com/?a=&quot;1&quot;">x</a>'
    )


def test_links_of_uses_utf16_offsets() -> None:
    from tdelegram import normalize

    formatted = {
        "text": "\U0001f600ping example.com now",
        "entities": [
            {"offset": 7, "length": 11, "type": {"@type": "textEntityTypeUrl"}}
        ],
    }
    assert normalize.links_of(formatted) == ["example.com"]


def test_entities_edge_cases() -> None:
    import json as _json

    import pytest

    from tdelegram.entities import parse_entities, render_entities, utf16_to_python_index
    from tdelegram.errors import TelegramError
    from tdelegram.transport import FakeTransport

    assert utf16_to_python_index("\U0001f600a", 1) is None, "inside a surrogate pair"
    assert utf16_to_python_index("ab", 99) is None
    assert utf16_to_python_index("ab", 2) == 2

    class NumberExec(FakeTransport):
        def execute(self, request: str) -> str | None:
            return _json.dumps(5)

    with pytest.raises(TelegramError):
        parse_entities(NumberExec(), "hi", "markdown")
    # A non-dict entity in the list is skipped, not fatal.
    out = render_entities(
        {"text": "hello", "entities": ["junk", {"offset": 0, "length": 5,
         "type": {"@type": "textEntityTypeBold"}}]}
    )
    assert out == "*hello*"


def test_parse_entities_html_sends_no_version_field() -> None:
    from tdelegram.entities import parse_entities
    from tdelegram.transport import FakeTransport

    transport = FakeTransport()
    formatted = parse_entities(transport, "<b>x</b>", "html")
    assert formatted["@type"] == "formattedText"
    assert transport.schema_violations == []


def test_parse_date_relative_and_iso() -> None:
    from tdelegram.dates import parse_date

    assert parse_date(None) is None
    assert isinstance(parse_date("7d"), int)
    assert parse_date("2024-01-02") == parse_date("2024-01-02T00:00:00+00:00")


def test_paginate_dedup_and_stop() -> None:
    from tdelegram.paging import paginate

    pages = [[{"id": 3}, {"id": 2}], [{"id": 2}, {"id": 1}]]

    def _fetch(cursor: int) -> tuple[list[dict], int | None]:
        if cursor >= len(pages):
            return [], None
        nxt = cursor + 1 if cursor + 1 < len(pages) else None
        return pages[cursor], nxt

    assert [i["id"] for i in paginate(_fetch)] == [3, 2, 1]


def test_forum_offset_triple_stops() -> None:
    from tdelegram.api import topics
    from tdelegram.client import TelegramClient
    from tdelegram.transport import FakeTransport

    transport = FakeTransport()

    def _topics(req: dict) -> dict:
        return {
            "@type": "forumTopics",
            "topics": [
                {"info": {"forum_topic_id": 7}, "last_message_date": 1, "last_message": {"id": 9}}
            ],
        }

    transport.add_response(lambda r: r.get("@type") == "getForumTopics", _topics)
    transport.add_simple_response("searchPublicChat", {"@type": "chat", "id": 10})
    transport.add_simple_response("getChat", {"@type": "chat", "id": 10, "title": "t"})
    client = TelegramClient(transport)
    try:
        seen = list(topics.iter_topics(client, "10"))
        assert len(seen) == 1  # second page repeats triple -> stop
    finally:
        client.close()


def test_paginate_dedupes_within_a_page() -> None:
    from tdelegram.paging import paginate

    pages = [[{"id": 3}, {"id": 3}, {"id": 2}], [{"id": 2}, {"id": 1}]]

    def _fetch(cursor: int) -> tuple[list[dict], int | None]:
        if cursor >= len(pages):
            return [], None
        return pages[cursor], (cursor + 1 if cursor + 1 < len(pages) else None)

    assert [i["id"] for i in paginate(_fetch)] == [3, 2, 1]


def test_iter_topics_uses_the_servers_offset_triple() -> None:
    """The next cursor comes from the reply, not derived from the last topic."""
    from tdelegram.api import topics
    from tdelegram.client import TelegramClient
    from tdelegram.loop import reset_loops
    from tdelegram.transport import FakeTransport

    transport = FakeTransport()
    offsets_seen: list[tuple[int, int, int]] = []

    def _page(req: dict) -> dict:
        triple = (req["offset_date"], req["offset_message_id"], req["offset_forum_topic_id"])
        offsets_seen.append(triple)
        if triple == (0, 0, 0):
            return {
                "@type": "forumTopics",
                "topics": [
                    {"info": {"forum_topic_id": 1}, "last_message": {"id": 90, "date": 5}},
                    {"info": {"forum_topic_id": 2}, "last_message": {"id": 80, "date": 4}},
                ],
                "next_offset_date": 100,
                "next_offset_message_id": 55,
                "next_offset_forum_topic_id": 2,
            }
        return {
            "@type": "forumTopics",
            "topics": [{"info": {"forum_topic_id": 3}, "last_message": {"id": 70, "date": 3}}],
            "next_offset_date": 0,
            "next_offset_message_id": 0,
            "next_offset_forum_topic_id": 0,
        }

    transport.add_simple_response("searchPublicChat", {"@type": "chat", "id": 10})
    transport.add_response(lambda r: r.get("@type") == "getForumTopics", _page)
    client = TelegramClient(transport)
    try:
        got = [t["info"]["forum_topic_id"] for t in topics.iter_topics(client, "somechat")]
    finally:
        client.close()
        reset_loops()
    assert got == [1, 2, 3]
    assert offsets_seen == [(0, 0, 0), (100, 55, 2)]


def test_a_zero_search_cursor_ends_the_walk() -> None:
    """next_from_message_id 0 is the server's end-of-results, not a suggestion."""
    from tdelegram.client import TelegramClient
    from tdelegram.loop import reset_loops
    from tdelegram.paging import paginate, search_pages
    from tdelegram.transport import FakeTransport

    transport = FakeTransport()
    transport.add_simple_response(
        "searchChatMessages",
        {
            "@type": "foundChatMessages",
            "messages": [{"id": 9, "chat_id": 5}],
            "next_from_message_id": 0,
        },
    )
    client = TelegramClient(transport)
    try:
        got = [m["id"] for m in paginate(search_pages(client, 5, ""))]
    finally:
        client.close()
        reset_loops()
    assert got == [9]
    asked = [r for _, r in transport.sent if r.get("@type") == "searchChatMessages"]
    assert len(asked) == 1


def test_topic_history_uses_the_forum_topic_endpoint() -> None:
    from tdelegram.api import messages
    from tdelegram.client import TelegramClient
    from tdelegram.loop import reset_loops
    from tdelegram.transport import FakeTransport

    transport = FakeTransport()
    transport.add_simple_response(
        "getChat", {"@type": "chat", "id": 5, "type": {"@type": "chatTypeSupergroup"}}
    )
    transport.add_simple_response(
        "getForumTopicHistory",
        {
            "@type": "messages",
            "messages": [
                {
                    "@type": "message",
                    "id": 3,
                    "chat_id": 5,
                    "date": 1_700_000_000,
                    "topic_id": {"@type": "messageTopicForum", "forum_topic_id": 7},
                    "sender_id": {"@type": "messageSenderUser", "user_id": 7},
                    "content": {
                        "@type": "messageText",
                        "text": {"@type": "formattedText", "text": "in topic", "entities": []},
                    },
                }
            ],
        },
    )
    transport.add_simple_response("getUser", {"@type": "user", "id": 7, "first_name": "Ada"})
    transport.add_simple_response("getChatHistory", {"@type": "messages", "messages": []})
    client = TelegramClient(transport)
    try:
        got = list(messages.iter_history(client, "5", topic_id=7, maximum=5))
    finally:
        client.close()
        reset_loops()
    assert [r["message_id"] for r in got] == [3]
    methods = [r.get("@type") for _, r in transport.sent]
    assert "getForumTopicHistory" in methods
    topic_request = next(r for _, r in transport.sent if r.get("@type") == "getForumTopicHistory")
    assert topic_request["forum_topic_id"] == 7


def test_flood_retry_reads_only() -> None:
    from tdelegram.client import TelegramClient
    from tdelegram.transport import FakeTransport

    transport = FakeTransport()
    calls = {"n": 0}

    def _flaky(req: dict) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            return {"@type": "error", "code": 429, "message": "FLOOD_WAIT retry after 0"}
        return {"@type": "user", "id": 1}

    transport.add_response(lambda r: r.get("@type") == "getMe", _flaky)
    client = TelegramClient(transport)
    try:
        assert client.call("getMe", {})["@type"] == "user"
        assert calls["n"] == 2
    finally:
        client.close()


def test_flood_never_retries_writes() -> None:
    import pytest

    from tdelegram.client import TelegramClient
    from tdelegram.errors import FloodWait
    from tdelegram.transport import FakeTransport

    transport = FakeTransport()
    transport.add_response(
        lambda r: r.get("@type") == "sendMessage",
        {"@type": "error", "code": 429, "message": "FLOOD_WAIT retry after 5"},
    )
    client = TelegramClient(transport)
    try:
        with pytest.raises(FloodWait):
            client.call("sendMessage", {"chat_id": 1}, allow_write=True)
    finally:
        client.close()


def test_rich_message_text_is_not_lost() -> None:
    """Regression: instant-view posts flattened to an empty string.

    `messageRichMessage` keeps its words in nested page blocks, so a sweep
    filtering on `text` dropped whole posts with no sign anything was skipped.
    """
    from tdelegram import normalize

    message = {
        "content": {
            "@type": "messageRichMessage",
            "message": {
                "@type": "richMessage",
                "blocks": [
                    {"@type": "pageBlockTitle", "text": {"@type": "richTextPlain",
                                                         "text": "Senior Go Engineer"}},
                    {"@type": "pageBlockParagraph", "text": {
                        "@type": "richTexts",
                        "texts": [
                            {"@type": "richTextPlain", "text": "Remote,"},
                            {"@type": "richTextBold", "text": {"@type": "richTextPlain",
                                                               "text": "$5000"}},
                        ],
                    }},
                ],
            },
        }
    }
    text = normalize.message_text(message)
    assert "Senior Go Engineer" in text
    assert "$5000" in text, "nested rich text must be reached, not just the top level"


def test_text_bearing_contents_are_not_lost() -> None:
    """Gift, premium-code and poll-option contents carry their own `text`."""
    from tdelegram import normalize

    for content_type in ("messageGift", "messageGiftedPremium", "messagePollOptionAdded"):
        message = {
            "content": {
                "@type": content_type,
                "text": {"@type": "formattedText", "text": "happy birthday", "entities": []},
            }
        }
        assert normalize.message_text(message) == "happy birthday", content_type


def test_captions_still_win_when_there_is_no_text() -> None:
    from tdelegram import normalize

    message = {
        "content": {
            "@type": "messageDocument",
            "caption": {"@type": "formattedText", "text": "see attached", "entities": []},
        }
    }
    assert normalize.message_text(message) == "see attached"


def test_an_undelivered_message_says_so() -> None:
    """A record without sending_state reads a stuck message as a sent one."""
    from tdelegram import normalize

    pending = {"id": 4242, "sending_state": {"@type": "messageSendingStatePending"}}
    assert normalize.message_record(pending)["sending_state"] == {"state": "pending"}

    failed = {
        "id": 4000,
        "sending_state": {
            "@type": "messageSendingStateFailed",
            "error": {"@type": "error", "code": 400, "message": "Message is too old"},
            "can_retry": True,
            "retry_after": 0.0,
        },
    }
    assert normalize.message_record(failed)["sending_state"] == {
        "state": "failed",
        "error": {"code": 400, "message": "Message is too old"},
        "can_retry": True,
        "retry_after": 0.0,
    }


def test_a_delivered_message_has_no_sending_state() -> None:
    from tdelegram import normalize

    assert normalize.message_record({"id": 5})["sending_state"] is None
    assert normalize.message_record({"id": 5, "sending_state": None})["sending_state"] is None


def test_utf16_mapper_matches_reference_across_unicode_and_surrogates() -> None:
    from tdelegram.entities import Utf16Mapper, utf16_to_python_index

    samples = [
        "",
        "plain ascii text",
        "a\U0001f600b",
        "\U0001f600\U0001f600\U0001f680end",
        "привет 🌍 мир 🚀!",
    ]
    for sample in samples:
        mapper = Utf16Mapper(sample)
        max_u = len(sample.encode("utf-16-le")) // 2 + 2
        for u in range(-2, max_u):
            # Brute-force reference calculation.
            expected: int | None
            if u < 0:
                expected = None
            else:
                units = 0
                expected = None
                for i, ch in enumerate(sample):
                    if units == u:
                        expected = i
                        break
                    units += 2 if ord(ch) > 0xFFFF else 1
                    if units > u:
                        break
                else:
                    if units == u:
                        expected = len(sample)
            assert mapper.to_python_index(u) == expected
            assert utf16_to_python_index(sample, u) == expected


def test_render_entities_deep_nesting_and_partial_overlap() -> None:
    from tdelegram.entities import render_entities

    # Deep nesting + sibling after nested + partially overlapping span (skipped)
    formatted = {
        "text": "a😀bcdef",
        "entities": [
            {"offset": 0, "length": 7, "type": {"@type": "textEntityTypeBold"}},
            {"offset": 3, "length": 2, "type": {"@type": "textEntityTypeItalic"}},
            {"offset": 4, "length": 3, "type": {"@type": "textEntityTypeUnderline"}},
            {"offset": 5, "length": 2, "type": {"@type": "textEntityTypeStrikethrough"}},
        ],
    }
    # offset 0..7 covers "a😀bcde" (python 0..6); italic is "bc" (py 2..4);
    # underline overlaps (py 3..6) so skipped; strikethrough is "de" (py 4..6).
    assert render_entities(formatted) == "*a😀_bc_~de~*f"


def test_render_entities_supports_pre_code_and_spoiler_and_validates_mode() -> None:
    import pytest

    from tdelegram.entities import render_entities

    code_block = {
        "text": "x_1 = a*b",
        "entities": [
            {
                "offset": 0,
                "length": 9,
                "type": {"@type": "textEntityTypePreCode", "language": "python"},
            }
        ],
    }
    assert render_entities(code_block, "markdown") == "```python\nx_1 = a*b\n```"
    assert (
        render_entities(code_block, "html")
        == '<pre><code class="language-python">x_1 = a*b</code></pre>'
    )
    bare_code = {
        "text": "a < b",
        "entities": [
            {
                "offset": 0,
                "length": 5,
                "type": {"@type": "textEntityTypePreCode", "language": ""},
            }
        ],
    }
    assert render_entities(bare_code, "html") == "<pre>a &lt; b</pre>"
    spoiler = {
        "text": "secret",
        "entities": [{"offset": 0, "length": 6, "type": {"@type": "textEntityTypeSpoiler"}}],
    }
    assert render_entities(spoiler, "markdown") == "||secret||"
    assert render_entities(spoiler, "html") == "<tg-spoiler>secret</tg-spoiler>"
    with pytest.raises(ValueError, match="Unknown render mode"):
        render_entities(spoiler, "rst")


def test_formatted_text_and_reactions_handle_unexpected_shapes() -> None:
    from tdelegram import normalize

    assert normalize.formatted_text("raw string") == ""
    assert normalize.entities_of("raw string") == []
    msg = {
        "interaction_info": {
            "reactions": {
                "reactions": [
                    {"type": {"@type": "reactionTypePaid"}, "total_count": 2},
                    {"type": {"@type": "reactionTypeFuture"}, "total_count": 1},
                ]
            }
        }
    }
    assert normalize.reactions_of(msg) == [
        {"reaction": "paid", "count": 2},
        {"reaction": "reactionTypeFuture", "count": 1},
    ]


