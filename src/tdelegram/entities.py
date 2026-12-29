"""Outbound formatting via td_execute parseTextEntities (pure, testable)."""

from __future__ import annotations

import bisect
import html
import json
import re
from typing import Any

from tdelegram.errors import TelegramError, from_td_error
from tdelegram.transport import Transport

_ASTRAL_RE = re.compile(r"[\U00010000-\U0010FFFF]")


class Utf16Mapper:
    """Map TDLib UTF-16 code-unit offsets to Python indices in O(log k)."""

    __slots__ = ("_len", "_mids")

    def __init__(self, text: str) -> None:
        self._len = len(text)
        if text.isascii() or _ASTRAL_RE.search(text) is None:
            self._mids: list[int] | None = None
        else:
            self._mids = [m.start() + i + 1 for i, m in enumerate(_ASTRAL_RE.finditer(text))]

    def to_python_index(self, utf16_offset: int) -> int | None:
        if utf16_offset < 0:
            return None
        mids = self._mids
        if mids is None:
            return utf16_offset if utf16_offset <= self._len else None
        i = bisect.bisect_right(mids, utf16_offset)
        if i > 0 and mids[i - 1] == utf16_offset:
            return None
        py_idx = utf16_offset - i
        return py_idx if py_idx <= self._len else None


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
    if text.isascii():
        return utf16_offset if utf16_offset <= len(text) else None
    return Utf16Mapper(text).to_python_index(utf16_offset)


# MarkdownV2 delimiters, which is what parse_entities asks TDLib for. Note
# that bold is a single asterisk: `**bold**` is not bold in V2, it parses to
# plain text with the markers stripped and no entity at all. Getting this
# wrong loses formatting silently, so the renderer and the parser must agree.
_MARKUP = {
    "textEntityTypeBold": ("*", "b"),
    "textEntityTypeItalic": ("_", "i"),
    "textEntityTypeUnderline": ("__", "u"),
    "textEntityTypeStrikethrough": ("~", "s"),
    "textEntityTypeSpoiler": ("||", "tg-spoiler"),
    "textEntityTypeCode": ("`", "code"),
    "textEntityTypePre": ("```", "pre"),
}

_MARKDOWN_RESERVED = frozenset("_*[]()~`>#+-=|{}.!\\")
_MARKDOWN_ESCAPE_TABLE = str.maketrans({ch: f"\\{ch}" for ch in _MARKDOWN_RESERVED})


def _escape_markdown(text: str, *, in_code: bool) -> str:
    if in_code:
        return text.replace("\\", "\\\\").replace("`", "\\`")
    return text.translate(_MARKDOWN_ESCAPE_TABLE)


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
    if mode not in ("markdown", "html"):
        raise ValueError(f"Unknown render mode {mode!r}; use markdown|html.")
    text = str(formatted.get("text", ""))
    entities = formatted.get("entities") or []
    if not entities:
        return _escape_plain(text, mode, in_code=False)

    mapper = Utf16Mapper(text)
    nodes: list[dict[str, Any]] = []
    for order, entity in enumerate(entities):
        if not isinstance(entity, dict):
            continue
        try:
            offset = int(entity.get("offset", 0))
            length = int(entity.get("length", 0))
        except (ValueError, TypeError):
            continue
        start = mapper.to_python_index(offset)
        end = mapper.to_python_index(offset + length) if length > 0 else None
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
    total = len(nodes)

    def render_span(start: int, end: int, in_code: bool, idx: int) -> tuple[str, int]:
        parts: list[str] = []
        cursor = start
        last_end = start
        while idx < total:
            node = nodes[idx]
            node_start = node["start"]
            if node_start >= end:
                break
            node_end = node["end"]
            if node_end > end or node_start < last_end:
                idx += 1
                continue
            if node_start > cursor:
                parts.append(_escape_plain(text[cursor:node_start], mode, in_code=in_code))
            idx += 1
            etype = node["type"]
            node_in_code = in_code or etype in (
                "textEntityTypeCode",
                "textEntityTypePre",
                "textEntityTypePreCode",
            )
            inner, idx = render_span(node_start, node_end, node_in_code, idx)
            if etype == "textEntityTypeTextUrl":
                url = str((node["entity"].get("type") or {}).get("url", ""))
                if mode == "markdown":
                    parts.append(f"[{inner}]({_escape_url_markdown(url)})")
                else:
                    parts.append(f'<a href="{html.escape(url, quote=True)}">{inner}</a>')
            elif etype == "textEntityTypePreCode":
                raw_lang = str((node["entity"].get("type") or {}).get("language", ""))
                lang = raw_lang.replace("\r", "").replace("\n", "").replace("`", "")
                if mode == "markdown":
                    body = inner if inner.endswith("\n") else f"{inner}\n"
                    parts.append(f"```{lang}\n{body}```")
                elif lang:
                    parts.append(
                        f'<pre><code class="language-{html.escape(lang, quote=True)}">'
                        f"{inner}</code></pre>"
                    )
                else:
                    parts.append(f"<pre>{inner}</pre>")
            elif etype == "textEntityTypeMention":
                parts.append(inner)
            elif etype in _MARKUP:
                md, tag = _MARKUP[etype]
                if mode == "markdown":
                    parts.append(f"{md}{inner}{md}")
                else:
                    parts.append(f"<{tag}>{inner}</{tag}>")
            else:
                parts.append(inner)
            cursor = node_end
            last_end = node_end
        if cursor < end:
            parts.append(_escape_plain(text[cursor:end], mode, in_code=in_code))
        return "".join(parts), idx

    rendered, _ = render_span(0, len(text), False, 0)
    return rendered


def _escape_plain(text: str, mode: str, *, in_code: bool) -> str:
    if mode == "markdown":
        return _escape_markdown(text, in_code=in_code)
    return html.escape(text, quote=False)
