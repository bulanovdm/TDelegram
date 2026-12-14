"""Outbound formatting via td_execute parseTextEntities (pure, testable)."""

from __future__ import annotations

import html
import json
from typing import Any

from tdelegram.errors import TelegramError, from_td_error
from tdelegram.transport import Transport


def parse_entities(transport: Transport, text: str, parse_mode: str | None) -> dict[str, Any]:
    """Parse markdown|html -> formattedText via synchronous td_execute.

    A parse that TDLib refuses raises rather than degrading to plain text:
    the caller asked for formatting, and quietly sending the markup source
    as a literal message is worse than failing before anything is sent.
    """
    if not parse_mode:
        return {"@type": "formattedText", "text": text, "entities": []}
    mode = parse_mode.lower()
    if mode not in ("markdown", "html"):
        raise ValueError(f"Unknown parse mode {parse_mode!r}; use markdown|html.")
    td_mode = {"markdown": "textParseModeMarkdown", "html": "textParseModeHTML"}[mode]
    mode_obj: dict[str, Any] = {"@type": td_mode}
    if mode == "markdown":
        # Only the Markdown parse mode takes a version; textParseModeHTML has
        # no fields, and TDLib silently ignores the bogus key this used to send.
        mode_obj["version"] = 2
    request = {
        "@type": "parseTextEntities",
        "text": text,
        "parse_mode": mode_obj,
    }
    raw = transport.execute(json.dumps(request, separators=(",", ":")))
    if not raw:
        raise TelegramError(
            0, "td_execute returned no data for parseTextEntities", "parseTextEntities"
        )
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TelegramError(
            0, "td_execute returned invalid JSON for parseTextEntities", "parseTextEntities"
        ) from exc
    if not isinstance(obj, dict):
        raise TelegramError(
            0, "td_execute returned a non-object for parseTextEntities", "parseTextEntities"
        )
    if obj.get("@type") == "error":
        raise from_td_error(obj, "parseTextEntities")
    return obj


def utf16_to_python_index(text: str, utf16_offset: int) -> int | None:
    """Map a TDLib UTF-16 code-unit offset to a Python string index.

    Entity offsets are in UTF-16 code units, so an astral character (most
    emoji) before an entity shifts every later offset by one extra unit.
    An offset landing inside a surrogate pair has no Python index: None.
    """
    if utf16_offset < 0:
        return None
    units = 0
    for index, ch in enumerate(text):
        if units == utf16_offset:
            return index
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > utf16_offset:
            return None
    return len(text) if units == utf16_offset else None


# MarkdownV2 delimiters, which is what parse_entities asks TDLib for. Note
# that bold is a single asterisk: `**bold**` is not bold in V2, it parses to
# plain text with the markers stripped and no entity at all. Getting this
# wrong loses formatting silently, so the renderer and the parser must agree.
_MARKUP = {
    "textEntityTypeBold": ("*", "b"),
    "textEntityTypeItalic": ("_", "i"),
    "textEntityTypeUnderline": ("__", "u"),
    "textEntityTypeStrikethrough": ("~", "s"),
    "textEntityTypeCode": ("`", "code"),
    "textEntityTypePre": ("```", "pre"),
}

_MARKDOWN_RESERVED = frozenset("_*[]()~`>#+-=|{}.!\\")


def _escape_markdown(text: str, *, in_code: bool) -> str:
    if in_code:
        return text.replace("\\", "\\\\").replace("`", "\\`")
    return "".join(f"\\{ch}" if ch in _MARKDOWN_RESERVED else ch for ch in text)


def _escape_url_markdown(url: str) -> str:
    return url.replace("\\", "\\\\").replace(")", "\\)").replace(" ", "%20")


def render_entities(formatted: dict[str, Any], mode: str = "markdown") -> str:
    """Reverse renderer: formattedText -> markdown|html (best effort).

    Output is MarkdownV2, so it round-trips back through parse_entities --
    which means reserved characters are escaped per context (plain text and
    styled spans alike; inside code only backslash and backtick), URLs are
    escaped for their syntax, and HTML text/attributes are escaped for theirs.

    Entities are rendered as a nesting tree (TDLib entities nest, and
    same-span entities nest in a stable order) over UTF-16 offsets converted
    to Python indices, so an emoji before an entity no longer shifts or
    eats the markup around it.
    """
    text = str(formatted.get("text", ""))
    entities = formatted.get("entities") or []
    if not entities:
        return _escape_plain(text, mode, in_code=False)

    nodes: list[dict[str, Any]] = []
    for order, entity in enumerate(entities):
        if not isinstance(entity, dict):
            continue
        try:
            offset = int(entity.get("offset", 0))
            length = int(entity.get("length", 0))
        except (ValueError, TypeError):
            continue
        start = utf16_to_python_index(text, offset)
        end = utf16_to_python_index(text, offset + length) if length > 0 else None
        if start is None or end is None or start >= end:
            continue
        nodes.append(
            {
                "start": start,
                "end": end,
                "order": order,
                "type": (entity.get("type") or {}).get("@type", ""),
                "entity": entity,
            }
        )
    nodes.sort(key=lambda n: (n["start"], -n["end"], n["order"]))

    def render_span(
        start: int, end: int, in_code: bool, ancestors: frozenset[int] = frozenset()
    ) -> str:
        parts: list[str] = []
        cursor = start
        last_end = start
        for node in nodes:
            if node["order"] in ancestors:
                continue
            if node["start"] < start or node["end"] > end or node["start"] < last_end:
                continue
            if node["start"] > cursor:
                parts.append(_escape_plain(text[cursor : node["start"]], mode, in_code=in_code))
            parts.append(render_node(node, in_code, ancestors))
            cursor = node["end"]
            last_end = node["end"]
        if cursor < end:
            parts.append(_escape_plain(text[cursor:end], mode, in_code=in_code))
        return "".join(parts)

    def render_node(node: dict[str, Any], in_code: bool, ancestors: frozenset[int]) -> str:
        etype = node["type"]
        node_in_code = in_code or etype in ("textEntityTypeCode", "textEntityTypePre")
        inner = render_span(
            node["start"], node["end"], node_in_code, ancestors | {node["order"]}
        )
        if etype == "textEntityTypeTextUrl":
            url = str((node["entity"].get("type") or {}).get("url", ""))
            if mode == "markdown":
                return f"[{inner}]({_escape_url_markdown(url)})"
            return f'<a href="{html.escape(url, quote=True)}">{inner}</a>'
        if etype == "textEntityTypeMention":
            return inner
        if etype in _MARKUP:
            md, tag = _MARKUP[etype]
            if mode == "markdown":
                return f"{md}{inner}{md}"
            return f"<{tag}>{inner}</{tag}>"
        return inner

    return render_span(0, len(text), False)


def _escape_plain(text: str, mode: str, *, in_code: bool) -> str:
    if mode == "markdown":
        return _escape_markdown(text, in_code=in_code)
    return html.escape(text, quote=False)
