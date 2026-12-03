"""Slack message building (PER-295): outbound text, approval buttons, resolved prompts.

- PER-362: replies and room posts go as a ``markdown`` block (:func:`markdown_block`): the
  brain's standard Markdown, with :func:`format_markdown`'s links (PR URLs as
  ``[PR #12](url)``, run codes as ``[R12](link_base#/runs/R12)``; plain without a
  ``link_base``), and :func:`fallback` (Markdown stripped, at most ``FALLBACK_MAX``) as the
  ``text`` notifications show. ``<@U…>``, ``<#C…>`` and ``<!here>`` tokens are kept as they
  are: Slack renders them inside a markdown block as real mentions (checked live 2026-12-02).
  Core's posts never unfurl (``unfurl_links``/``unfurl_media`` false).
- :func:`to_mrkdwn`: standard Markdown as legacy Slack mrkdwn, wherever a markdown block isn't
  used (approval prompts and their edits, a block-error retry). :func:`format_text` is
  :func:`format_markdown` then :func:`to_mrkdwn`.
- :func:`approval_blocks`: the prompt's text in sections (one unless it is long: PER-300's
  ``detail`` block; split at line ends, a code fence closed and reopened across a split), then
  Approve and Deny buttons whose
  ``value`` is ``{"a": approval_id, "c": code}`` (``events.parse_click`` reads it back).
  An L1 (destructive) prompt is one click too (the owner's call); its text carries the "This
  can't be undone" wording and its Approve button is red. A pay prompt gets no buttons
  (``SlackChannel`` sends it as text: only a typed ``yes <code>`` approves pay).
- :func:`resolved_blocks`: the prompt's text with the outcome line and no buttons:
  ``Approved by Bob``, ``Denied by Alice``, ``Expired, not done``.
- :func:`valid_blocks` (PER-332): a room post's caller-built Block Kit ``blocks``, checked
  defensively (a list of 1..``MAX_BLOCKS`` display-only blocks: ``BLOCK_TYPES`` holding only
  ``INNER_TYPES``, no ``<!…>``/``<@…>`` ping anywhere), else None (post the text alone).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any, cast

from resonant.gateway.channel import ApprovalPrompt
from resonant.gateway.slack.events import APPROVE_ACTION, DENY_ACTION
from resonant_sdk import Level

MAX_CHUNK = 3000  # a message is split into parts of at most this many characters
MD_MAX = 12000  # a markdown block's text (Slack: 12,000 characters per payload, cumulative)
FALLBACK_MAX = 3000  # the notification ``text`` beside a markdown block
SECTION_MAX = 3000  # Slack's limit for a section's text
SECTIONS_MAX = 20  # a long prompt's sections (Slack allows 50 blocks a message)
MAX_BLOCKS = 50  # Slack's limit for one message's blocks
# Caller blocks (PER-332) are display-only: these block types, and these types anywhere inside
# (text objects, rich text and table cells). No buttons, inputs, images, or user, usergroup or
# broadcast mention elements.
BLOCK_TYPES = frozenset({"header", "section", "divider", "context", "table", "rich_text"})
INNER_TYPES = frozenset(
    {"plain_text", "mrkdwn", "raw_text", "rich_text", "rich_text_section", "rich_text_list",
     "rich_text_preformatted", "rich_text_quote", "text", "link", "emoji", "date", "color"}
)  # fmt: skip
# <!channel>, <!here>, <!everyone>, <!subteam^…>, <@U…>: no pings from caller blocks
_PINGS = ("<!", "<@")
_ENTITY_TAIL = re.compile(r"&[a-z]{0,3}$")  # a cut inside &amp; &lt; &gt; moves before it
_FENCE = "```"

_PR = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/(\d+)(?![\w/])")
_RUN = re.compile(r"(?<![A-Za-z0-9/#|])R([1-9]\d{0,8})(?![A-Za-z0-9])")


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# --- Markdown (PER-362) ----------------------------------------------------------------------

# A fence line: ``` (any indent), an optional info string, nothing after it
FENCE_LINE = re.compile(r"^(\s*)```[^`]*$")
# Inline spans no rewriting touches: code, a Markdown link or image, and the Slack tokens
# kept as they are: a user or channel mention (<@U…>, <#C…|name>), <!here>, and a Slack link
# (<https://…>, <https://…|text>). Any other <…> is escaped (mrkdwn) or left as text.
_INLINE = re.compile(
    r"(?P<code>(?<!`)(?P<ticks>`+)(?!`)(?P<code_body>.+?)(?<!`)(?P=ticks)(?!`))"
    r"|(?P<link>!?\[(?P<lt>[^\]\n]*)\]\((?P<lu>(?:[^()\s]|\([^()\s]*\))*)\))"
    r"|(?P<token><(?:@[UW][A-Z0-9]+|#C[A-Z0-9]+|!here|(?:https?|mailto):[^<>\s|]+)"
    r"(?:\|[^<>\n]*)?>)"
)
# A broadcast or user-group ping the brain must not send (<!channel>, <!everyone>,
# <!subteam^S1|@devs>): :func:`format_markdown` writes it as plain text (``@channel``)
_BROADCAST = re.compile(r"<!(?!here[|>])([^<>\s|]+)(?:\|([^<>\n]*))?>")
LINE_MAX = 4000  # a longer line is only escaped: the inline rules would take quadratic time
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)(?:\s+#+)?\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_QUOTE = re.compile(r"^\s*(?:>\s?)+(.*)$")
_RULE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
_BOLD_ITALIC = re.compile(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)")
_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
# *x* as italic only around words: "scope=*, action=*" and "2 * 3 * 4" stay as they are
_ITALIC_STAR = re.compile(r"(?<![\w*\\])\*(?=[\w])(.+?)(?<=[\w.!?)])\*(?![\w*])")
_ITALIC_UNDER = re.compile(r"(?<![\w\\])_(?=[\w])(.+?)(?<=[\w.!?)])_(?!\w)")
_STRONG = "\x01"  # stands for mrkdwn's bold * while *x* italics are converted
_HOLD = ("\ue000", "\ue001")  # an inline span's placeholder: \ue000<n>\ue001
_HELD = re.compile("\ue000(\\d+)\ue001")


def _inline(
    text: str,
    prose: Callable[[str], str],
    span: Callable[[re.Match[str]], str],
    long: Callable[[str], str] = escape,
) -> str:
    """``text`` with ``prose`` applied to everything but the inline spans (``_INLINE``) and
    ``span`` applied to each. ``prose`` sees the whole line, each span a placeholder
    (``_HOLD``), so ``**[t](u)**`` is one bold. A line over ``LINE_MAX`` gets ``long``."""
    if len(text) > LINE_MAX:
        return long(text)
    held: list[str] = []

    def hold(m: re.Match[str]) -> str:
        held.append(span(m))
        return f"{_HOLD[0]}{len(held) - 1}{_HOLD[1]}"

    out = prose(_INLINE.sub(hold, text.replace(_HOLD[0], "").replace(_HOLD[1], "")))
    return _HELD.sub(lambda m: held[int(m.group(1))], out)


def _outside_fences(text: str, fn: Callable[[str], str]) -> str:
    """``fn`` applied to every line outside a fenced code block."""
    out: list[str] = []
    fenced = False
    for line in text.split("\n"):
        if FENCE_LINE.match(line):
            fenced = not fenced
            out.append(line)
        else:
            out.append(line if fenced else fn(line))
    return "\n".join(out)


def format_markdown(text: str, link_base: str | None = None) -> str:
    """The brain's Markdown with PR URLs as ``[PR #12](url)`` and (given ``link_base``) run
    codes as ``[R12](link_base#/runs/R12)``; code, links and Slack tokens left alone. A
    broadcast ping (``<!channel>``, ``<!everyone>``, ``<!subteam^…>``) becomes plain text."""

    def prose(s: str) -> str:
        s = _BROADCAST.sub(lambda m: m.group(2) or f"@{m.group(1).partition('^')[0]}", s)
        parts: list[str] = []
        last = 0
        for m in _PR.finditer(s):
            parts.append(_runs(s[last : m.start()], link_base))
            parts.append(f"[PR #{m.group(1)}]({m.group(0)})")
            last = m.end()
        parts.append(_runs(s[last:], link_base))
        return "".join(parts)

    return _outside_fences(text, lambda line: _inline(line, prose, lambda m: m.group(0), prose))


def _runs(text: str, link_base: str | None) -> str:
    if link_base is None:
        return text
    return _RUN.sub(lambda m: f"[R{m.group(1)}]({link_base}#/runs/R{m.group(1)})", text)


def format_text(text: str, link_base: str | None = None) -> str:
    """``text`` (the brain's Markdown) as Slack mrkdwn: escaped and converted
    (:func:`to_mrkdwn`), with PR URLs and (given ``link_base``) run codes as links."""
    return to_mrkdwn(format_markdown(text, link_base))


def markdown_block(md: str) -> dict[str, Any]:
    return {"type": "markdown", "text": md}


def _mrkdwn_prose(s: str) -> str:
    s = _BOLD_ITALIC.sub(lambda m: f"{_STRONG}_{m.group(1)}_{_STRONG}", escape(s))
    s = _BOLD.sub(lambda m: f"{_STRONG}{m.group(1) or m.group(2)}{_STRONG}", s)
    s = _STRIKE.sub(r"~\1~", s)
    s = _ITALIC_STAR.sub(r"_\1_", s)
    return s.replace(_STRONG, "*")


def _plain_prose(s: str) -> str:
    s = _BOLD_ITALIC.sub(r"\1", escape(s))
    s = _BOLD.sub(lambda m: m.group(1) or m.group(2), s)
    s = _STRIKE.sub(r"\1", s)
    s = _ITALIC_STAR.sub(r"\1", s)
    return _ITALIC_UNDER.sub(r"\1", s)


def _mrkdwn_span(m: re.Match[str]) -> str:
    if m.group("code"):
        return m.group("ticks") + escape(m.group("code_body")) + m.group("ticks")
    if m.group("link"):
        url, label = m.group("lu"), _plain_inline(m.group("lt")).replace("|", "/")
        if not url:
            return escape(m.group(0))
        url = escape(url).replace("|", "%7C")
        return f"<{url}|{label}>" if label else f"<{url}>"
    return m.group("token")


def _plain_span(m: re.Match[str]) -> str:
    if m.group("code"):
        return escape(m.group("code_body"))
    if m.group("link"):
        return _plain_inline(m.group("lt")) or escape(m.group("lu"))
    return m.group("token")


def _plain_inline(text: str) -> str:
    return _inline(text, _plain_prose, _plain_span)


def _mrkdwn_inline(text: str) -> str:
    return _inline(text, _mrkdwn_prose, _mrkdwn_span)


def _table_at(lines: list[str], i: int) -> int:
    """The end (exclusive) of the Markdown table starting at ``lines[i]``, else ``i``."""
    if not ("|" in lines[i] and i + 1 < len(lines) and "|" in lines[i + 1]):
        return i
    if not _TABLE_SEP.match(lines[i + 1]) or "-" not in lines[i + 1]:
        return i
    j = i + 2
    while j < len(lines) and "|" in lines[j] and lines[j].strip():
        j += 1
    return j


def _table(rows: list[str]) -> list[str]:
    """A Markdown table's rows as aligned plain text (the separator row redrawn)."""
    cells = [
        [_plain_inline(c.strip()) for c in r.strip().removeprefix("|").removesuffix("|").split("|")]
        for k, r in enumerate(rows)
        if k != 1
    ]
    width = max(len(r) for r in cells)
    cells = [r + [""] * (width - len(r)) for r in cells]
    sizes = [max(len(r[c]) for r in cells) for c in range(width)]
    lines = [" | ".join(v.ljust(sizes[c]) for c, v in enumerate(r)).rstrip() for r in cells]
    return [lines[0], "-+-".join("-" * n for n in sizes), *lines[1:]]


def _convert(md: str, line: Callable[[str], str], *, fences: bool) -> str:
    """``md`` line by line: fenced code escaped (its fence lines kept, the info string
    dropped, when ``fences``), a table as a code block (``fences``) or aligned lines, every
    other line through ``line``."""
    lines = md.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        if m := FENCE_LINE.match(lines[i]):
            if fences:
                out.append(m.group(1) + _FENCE)
            i += 1
            while i < len(lines) and not FENCE_LINE.match(lines[i]):
                out.append(escape(lines[i]))
                i += 1
            if fences:
                out.append(m.group(1) + _FENCE)  # closed even when the Markdown left it open
            i += 1
            continue
        if (end := _table_at(lines, i)) > i:
            rows = _table(lines[i:end])
            out.extend([_FENCE, *rows, _FENCE] if fences else rows)
            i = end
            continue
        out.append(line(lines[i]))
        i += 1
    return "\n".join(out)


def _mrkdwn_line(line: str) -> str:
    if len(line) > LINE_MAX:  # the line rules (a heading's) would take quadratic time too
        return escape(line)
    if _RULE.match(line):
        return "———"
    if m := _HEADING.match(line):
        # the whole line is bold: the title's own bold markers go, links and code stay
        title = _mrkdwn_inline(_BOLD.sub(lambda b: b.group(1) or b.group(2), m.group(1)))
        return f"*{title}*" if title else ""
    if m := _QUOTE.match(line):
        return "> " + _mrkdwn_inline(m.group(1))  # mrkdwn's quote: a raw > at the start
    if m := _BULLET.match(line):
        return f"{m.group(1)}• {_mrkdwn_inline(m.group(2))}"
    return _mrkdwn_inline(line)


def _plain_line(line: str) -> str:
    if len(line) > LINE_MAX:  # the line rules (a heading's) would take quadratic time too
        return escape(line)
    if _RULE.match(line):
        return "———"
    if m := _HEADING.match(line):
        return _plain_inline(m.group(1))
    if m := _QUOTE.match(line):
        return _plain_inline(m.group(1))
    if m := _BULLET.match(line):
        return f"{m.group(1)}• {_plain_inline(m.group(2))}"
    return _plain_inline(line)


def to_mrkdwn(md: str) -> str:
    """Standard Markdown as Slack mrkdwn: ``**x**``/``__x__`` → ``*x*``, ``*x*`` → ``_x_``
    (``_x_`` kept), ``~~x~~`` → ``~x~``, ``[t](u)`` → ``<u|t>``, a heading → a ``*bold*``
    line, ``-``/``*``/``+`` bullets → ``•`` (indent kept), numbered lists as they are, a
    table → an aligned code block, a quote → ``>``. Code spans and fences are only escaped;
    ``& < >`` are escaped everywhere but in Slack's own tokens (``<@U…>``, ``<#C…>``,
    ``<!here>``, ``<https://…|t>``)."""
    return _convert(md, _mrkdwn_line, fences=True)


def fallback(md: str, limit: int = FALLBACK_MAX) -> str:
    """``md`` as the plain notification ``text`` beside a markdown block: no emphasis
    markers, links as their text, bullets as ``•``, code without its fences; escaped
    (Slack tokens kept); at most ``limit`` characters (``…`` at a cut)."""
    text = _convert(md, _plain_line, fences=False).strip()
    if len(text) <= limit:
        return text
    cut = limit - 1
    if m := _ENTITY_TAIL.search(text[:cut]):
        cut = m.start()
    if (open_ := text.rfind("<", 0, cut)) > text.rfind(">", 0, cut):
        cut = open_  # never cut inside a <@U…> token
    return text[:cut].rstrip() + "…"


def _section(text: str) -> dict[str, Any]:
    shown = text if len(text) <= SECTION_MAX else text[: SECTION_MAX - 1] + "…"
    return {"type": "section", "text": {"type": "mrkdwn", "text": shown}}


def split_sections(text: str) -> list[str]:
    """``text`` as section texts of at most ``SECTION_MAX`` characters: whole lines where
    they fit (a longer line is cut), a code fence open at a split closed there and reopened
    in the next part, at most ``SECTIONS_MAX`` parts (the last then ends with ``…``)."""
    if len(text) <= SECTION_MAX:
        return [text]
    room = SECTION_MAX - 2 * (len(_FENCE) + 1) - 1  # a reopened and a closed fence, and "…"
    lines: list[str] = []
    for line in text.split("\n"):
        while len(line) > room:
            cut = room
            if m := _ENTITY_TAIL.search(line[:cut]):
                cut = m.start() or room
            lines.append(line[:cut])
            line = line[cut:]
        lines.append(line)
    packed: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        if current and size + 1 + len(line) > room:
            packed.append("\n".join(current))
            current, size = [], 0
        size += (1 if current else 0) + len(line)
        current.append(line)
    packed.append("\n".join(current))
    out: list[str] = []
    fenced = False
    for part in packed:
        head = f"{_FENCE}\n" if fenced else ""
        fenced ^= part.count(_FENCE) % 2 == 1
        out.append(head + part + (f"\n{_FENCE}" if fenced else ""))
    if len(out) > SECTIONS_MAX:
        out = [*out[: SECTIONS_MAX - 1], out[SECTIONS_MAX - 1] + "…"]
    return out


def _sections(text: str) -> list[dict[str, Any]]:
    return [_section(part) for part in split_sections(text)]


def _display_only(value: object, *, top: bool = False) -> bool:
    """Every object's ``type`` allowed (``BLOCK_TYPES`` at the top, ``INNER_TYPES`` inside)
    and no ping (``<!…>``, ``<@…>``) in any string, keys included."""
    if isinstance(value, str):
        return not any(p in value for p in _PINGS)
    if isinstance(value, list):
        return all(_display_only(v) for v in cast(list[Any], value))
    if isinstance(value, dict):
        obj = cast(dict[Any, Any], value)
        kind: object = obj.get("type")
        if top and not (isinstance(kind, str) and kind in BLOCK_TYPES):
            return False
        if not top and "type" in obj and not (isinstance(kind, str) and kind in INNER_TYPES):
            return False
        return all(_display_only(k) and _display_only(v) for k, v in obj.items())
    return True


def valid_blocks(raw: object) -> list[dict[str, Any]] | None:
    """``raw`` as a message's Block Kit blocks, or None when it can't be: not a list, empty,
    over ``MAX_BLOCKS``, an item that isn't an object with an allowed ``type``
    (``BLOCK_TYPES``), anything inside of a type not in ``INNER_TYPES`` (no buttons, inputs,
    images or mention elements), or a ping (``<!channel>``, ``<!here>``, ``<@U…>``) in any
    string. Slack checks the rest (it answers ``invalid_blocks``; the caller then posts the
    text alone)."""
    if not isinstance(raw, list):
        return None
    items = cast(list[Any], raw)
    if not 1 <= len(items) <= MAX_BLOCKS:
        return None
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            return None
        block = cast(dict[str, Any], item)
        if not _display_only(block, top=True):
            return None
        out.append(block)
    return out


def button_value(approval_id: str, code: str) -> str:
    return json.dumps({"a": approval_id, "c": code}, separators=(",", ":"))


def destructive(prompt: ApprovalPrompt) -> bool:
    return prompt.destructive or prompt.level == Level.L1.value


def approval_blocks(prompt: ApprovalPrompt, text: str) -> list[dict[str, Any]]:
    """The prompt (``text``: ``prompt.text()`` formatted) with Approve and Deny buttons."""
    value = button_value(prompt.approval_id, prompt.code)
    approve: dict[str, Any] = {
        "type": "button",
        "action_id": APPROVE_ACTION,
        "text": {"type": "plain_text", "text": "Approve"},
        "style": "primary",
        "value": value,
    }
    if destructive(prompt):
        approve["style"] = "danger"  # the text says "This can't be undone"; still one click
    deny: dict[str, Any] = {
        "type": "button",
        "action_id": DENY_ACTION,
        "text": {"type": "plain_text", "text": "Deny"},
        "value": value,
    }
    return [
        *_sections(text),
        {"type": "actions", "block_id": f"approval:{prompt.code}", "elements": [approve, deny]},
    ]


def resolved_blocks(text: str, outcome: str) -> list[dict[str, Any]]:
    """The prompt's ``text`` and the ``outcome`` line, buttons removed."""
    return [
        *_sections(text),
        {"type": "context", "elements": [{"type": "mrkdwn", "text": escape(outcome)}]},
    ]


def outcome_text(status: str, by: str | None) -> str:
    """``Approved by Bob`` / ``Denied by Alice`` / ``Expired, not done``."""
    if status == "approved":
        return f"Approved by {by}" if by else "Approved"
    if status == "rejected":
        return f"Denied by {by}" if by else "Denied"
    return "Expired, not done"
