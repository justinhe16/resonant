"""Pure parsing of Socket Mode envelopes (PER-295). No I/O: ``SlackChannel`` does the rest.

:func:`parse_message` reads an ``events_api`` payload into a :class:`Message`, or a
:class:`Dropped` with a short reason (never text):

- ``other_team``: the payload's ``team_id`` is missing or isn't ``channels.slack.team_id``, or
  the sender's ``user_team``/``team`` (when present) isn't. Only same-team senders are vouched
  for, and the check fails closed.
- ``self``: the bot's own message (``user`` is the bot, or its own ``bot_id``).
- ``bot``: another app's or bot's message (any ``bot_id``, or subtype ``bot_message``) in a
  channel where no active watcher lists it in ``from_apps`` (PER-370). One that is listed
  (its ``username``, ``bot_profile.name``, ``app_id`` or ``bot_id``, case-insensitive, in
  ``apps[channel]``) is a ``Message`` with ``app`` set (the name shown) whose ``text`` is the
  alert text (:func:`alert_text`); it only ever reaches the watchers. Never the instance's
  own bot, never an edit or delete (plain app posts and ``bot_message`` pass).
- ``subtype``: an edit, delete, join or any other subtype (only plain messages,
  ``thread_broadcast`` and ``file_share`` pass; files themselves are ignored in v1).
- ``untagged``: a channel message that neither tags the bot nor is a thread reply, with
  ``channel_messages=False`` (the default). With ``channel_messages=True`` (PER-299: the
  channel has watchers) it is a ``Message`` of kind ``channel`` instead, which never routes:
  only watchers see it. The channel keeps a thread reply only if the thread is followed (else
  only watchers with ``include_replies`` see it).
- ``malformed``: a required field is missing or the wrong type (a truncated payload is never
  replied from).
- ``unsupported``: any other event type.

:func:`parse_click` reads an ``interactive`` ``block_actions`` payload into a
:class:`Click` on one of our approval buttons (``action_id`` ``resonant_approve`` or
``resonant_deny``; ``value`` is ``{"a": approval_id, "c": code}``), or None.

:func:`clean_text` strips the bot's own ``<@BOT>`` and unescapes Slack's ``&lt; &gt; &amp;``;
:func:`mentions` lists the other ``<@U…>`` users, which the channel renders as names.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast

APPROVE_ACTION = "resonant_approve"
DENY_ACTION = "resonant_deny"
ACTIONS = (APPROVE_ACTION, DENY_ACTION)

_PASS_SUBTYPES = frozenset({"thread_broadcast", "file_share"})
_TS = re.compile(r"^\d{1,12}\.\d{1,9}$")
_ID = re.compile(r"^[A-Z0-9]{2,32}$")
_MENTION = re.compile(r"<@([UW][A-Z0-9]{2,31})(?:\|[^>]*)?>")

Kind = Literal["mention", "im", "reply", "channel"]


@dataclass(frozen=True)
class Message:
    """A message that may route. ``kind``: it tags the bot (``mention``), it's a DM
    (``im``), it's an untagged reply in a thread (``reply``: routes only if followed), or an
    untagged top-level channel message (``channel``: never routes; watchers only, PER-299).
    ``thread_ts`` is the thread's root (the message's own ``ts`` when it starts one)."""

    kind: Kind
    user: str
    channel: str
    ts: str
    thread_ts: str
    text: str  # raw Slack text (escaped, with <@U…> mentions); an app's: the alert text
    app: str | None = None  # PER-370: an app's message (its name), for the watchers only
    app_ids: tuple[str, ...] = ()  # PER-370: all of the app's identities, casefolded

    @property
    def thread(self) -> str:
        return f"{self.channel}:{self.thread_ts}"

    @property
    def ref(self) -> str:
        return f"{self.channel}:{self.ts}"


@dataclass(frozen=True)
class Dropped:
    reason: str


@dataclass(frozen=True)
class Click:
    """A click on an approval button. ``channel``/``ts``: the message clicked."""

    user: str
    channel: str
    ts: str
    thread_ts: str | None
    approval_id: str
    code: str
    decision: Literal["approve", "deny"]
    action_ts: str


def _s(d: dict[str, Any], key: str) -> str | None:
    v = d.get(key)
    return v if isinstance(v, str) and v else None


def _dict(v: object) -> dict[str, Any] | None:
    return cast(dict[str, Any], v) if isinstance(v, dict) else None


def parse_message(
    payload: dict[str, Any],
    *,
    team_id: str,
    bot_user_id: str,
    channel_messages: bool = False,
    bot_id: str | None = None,
    apps: Mapping[str, frozenset[str]] | None = None,
) -> Message | Dropped:
    """An ``events_api`` envelope's payload as a :class:`Message`, or why it's dropped.
    ``bot_id``: this instance's own bot id (``auth.test``), never accepted. ``apps``
    (PER-370): per channel, the app identities its active watchers list (casefolded)."""
    event = _dict(payload.get("event"))
    if event is None:
        return Dropped("malformed")
    if _s(payload, "team_id") != team_id:  # fails closed: the vouch rests on it
        return Dropped("other_team")
    for key in ("user_team", "team"):
        if _s(event, key) not in (None, team_id):
            return Dropped("other_team")
    etype = _s(event, "type")
    if etype not in ("app_mention", "message"):
        return Dropped("unsupported")
    sender_bot = event.get("bot_id")
    if _s(event, "user") == bot_user_id or (bot_id is not None and sender_bot == bot_id):
        return Dropped("self")
    if sender_bot is not None or event.get("subtype") == "bot_message":
        return _app_message(event, apps or {})
    subtype = event.get("subtype")
    if subtype is not None and subtype not in _PASS_SUBTYPES:
        return Dropped("subtype")
    user, channel, ts = _s(event, "user"), _s(event, "channel"), _s(event, "ts")
    text = event.get("text")
    thread_ts = event.get("thread_ts")
    if (
        user is None
        or channel is None
        or ts is None
        or not _ID.match(user)
        or not _ID.match(channel)
        or not _TS.match(ts)
        or not isinstance(text, str)
        or (thread_ts is not None and not (isinstance(thread_ts, str) and _TS.match(thread_ts)))
    ):
        return Dropped("malformed")
    root = thread_ts if isinstance(thread_ts, str) else ts
    if etype == "app_mention":
        kind: Kind = "mention"
    elif _s(event, "channel_type") == "im":
        kind = "im"
    elif f"<@{bot_user_id}" in text:
        kind = "mention"  # the message twin of an app_mention (same dedupe key)
    elif isinstance(thread_ts, str) and thread_ts != ts:
        kind = "reply"
    elif channel_messages and _s(event, "channel_type") in ("channel", "group"):
        kind = "channel"
    else:
        return Dropped("untagged")
    return Message(kind=kind, user=user, channel=channel, ts=ts, thread_ts=root, text=text)


def app_names(event: dict[str, Any]) -> list[str]:
    """An app message's identities, most readable first: ``bot_profile.name``, ``username``,
    ``app_id``, ``bot_id`` (each once)."""
    profile = _dict(event.get("bot_profile")) or {}
    raw = [_s(profile, "name"), _s(event, "username"), _s(event, "app_id"),
           _s(profile, "app_id"), _s(event, "bot_id")]  # fmt: skip
    out: list[str] = []
    for n in raw:
        if n is not None and n.strip() and n.strip() not in out:
            out.append(n.strip()[:80])
    return out


def _app_message(event: dict[str, Any], apps: Mapping[str, frozenset[str]]) -> Message | Dropped:
    """PER-370: another app's message, kept only when a watcher of its channel lists it."""
    subtype = event.get("subtype")
    if subtype is not None and subtype not in ("bot_message", *_PASS_SUBTYPES):
        return Dropped("subtype")  # an app's edit or delete never starts anything
    channel, ts = _s(event, "channel"), _s(event, "ts")
    names = app_names(event)
    if channel is None or not names:
        return Dropped("bot")
    listed = apps.get(channel, frozenset())
    if not any(n.casefold() in listed for n in names):
        return Dropped("bot")
    thread_ts = event.get("thread_ts")
    sender = _s(event, "bot_id") or _s(event, "user")
    if (
        sender is None
        or ts is None
        or not _ID.match(sender)
        or not _ID.match(channel)
        or not _TS.match(ts)
        or (thread_ts is not None and not (isinstance(thread_ts, str) and _TS.match(thread_ts)))
        or _s(event, "channel_type") not in (None, "channel", "group")
    ):
        return Dropped("malformed")
    reply = isinstance(thread_ts, str) and thread_ts != ts
    root = thread_ts if isinstance(thread_ts, str) else ts
    return Message(kind="reply" if reply else "channel", user=sender, channel=channel, ts=ts,
                   thread_ts=root, text=alert_text(event), app=names[0],
                   app_ids=tuple(n.casefold() for n in names))  # fmt: skip


# --- alert text (PER-370) ------------------------------------------------------------------

ALERT_MAX = 12000  # characters gathered before the caller's own cap
_LINK = re.compile(r"<((?:https?|mailto):[^|>\s]+)(?:\|([^>]*))?>")
_CHANNEL_LINK = re.compile(r"<#([CG][A-Z0-9]+)(?:\|([^>]*))?>")
_RICH_NESTED = frozenset(
    {"rich_text_section", "rich_text_preformatted", "rich_text_quote", "rich_text_list"}
)
_SPECIAL = re.compile(r"<!(here|channel|everyone)(?:\|[^>]*)?>")


def _mrkdwn(text: str) -> str:
    """Slack mrkdwn as plain words: links as ``label (url)`` (a bare one as its url),
    channels as ``#name``, ``<!here>`` as ``@here``; ``<@U…>`` stays (rendered later)."""

    def link(m: re.Match[str]) -> str:
        url, label = m.group(1), (m.group(2) or "").strip()
        return f"{label} ({url})" if label and label != url else url

    text = _LINK.sub(link, text)
    text = _CHANNEL_LINK.sub(lambda m: f"#{m.group(2) or m.group(1)}", text)
    return _SPECIAL.sub(lambda m: f"@{m.group(1)}", text)


def _obj_text(v: object) -> str | None:
    """A text object's (``{type, text}``) or a plain string's text."""
    if isinstance(v, str):
        return v
    d = _dict(v)
    return _s(d, "text") if d is not None else None


def _rich(elements: object, out: list[str]) -> None:
    """A rich_text block's elements, flattened (sections, lists, quotes, code)."""
    if not isinstance(elements, list):
        return
    line: list[str] = []
    for raw in cast(list[object], elements):
        e = _dict(raw)
        if e is None:
            continue
        kind = _s(e, "type")
        if kind in _RICH_NESTED:
            _rich(e.get("elements"), out)
        elif kind == "text":
            line.append(_s(e, "text") or "")
        elif kind == "link":
            url, label = _s(e, "url") or "", (_s(e, "text") or "").strip()
            line.append(f"{label} ({url})" if label and label != url else url)
        elif kind == "user" and (uid := _s(e, "user_id")):
            line.append(f"<@{uid}>")
        elif kind == "channel" and (cid := _s(e, "channel_id")):
            line.append(f"#{cid}")
        elif kind == "emoji" and (name := _s(e, "name")):
            line.append(f":{name}:")
    if joined := "".join(line).strip():
        out.append(joined)


def _blocks(blocks: object, out: list[str]) -> None:
    if not isinstance(blocks, list):
        return
    for raw in cast(list[object], blocks):
        b = _dict(raw)
        if b is None:
            continue
        kind = _s(b, "type")
        if kind in ("header", "section"):
            if t := _obj_text(b.get("text")):
                out.append(t)
            fields: object = b.get("fields")
            if isinstance(fields, list):
                out.extend(t for f in cast(list[object], fields) if (t := _obj_text(f)))
        elif kind == "context":
            elements: object = b.get("elements")
            if isinstance(elements, list):
                parts = [t for e in cast(list[object], elements) if (t := _obj_text(e))]
                if parts:
                    out.append(" · ".join(parts))
        elif kind == "rich_text":
            _rich(b.get("elements"), out)


def _attachments(attachments: object, out: list[str]) -> None:
    if not isinstance(attachments, list):
        return
    for raw in cast(list[object], attachments):
        a = _dict(raw)
        if a is None:
            continue
        if pretext := _s(a, "pretext"):
            out.append(pretext)
        if title := _s(a, "title"):
            link = _s(a, "title_link")
            out.append(f"{title} ({link})" if link else title)
        if text := _s(a, "text"):
            out.append(text)
        fields: object = a.get("fields")
        if isinstance(fields, list):
            for rf in cast(list[object], fields):
                f = _dict(rf)
                if f is None:
                    continue
                name, value = _s(f, "title"), _s(f, "value")
                if name and value:
                    out.append(f"{name}: {value}")
                elif name or value:
                    out.append(cast(str, name or value))
        _blocks(a.get("blocks"), out)
        if footer := _s(a, "footer"):
            out.append(footer)
        if not (title or text) and (fallback := _s(a, "fallback")):
            out.append(fallback)


def alert_text(event: dict[str, Any], limit: int = ALERT_MAX) -> str:
    """PER-370: an app message's text for the watchers: ``text``, then its ``blocks``
    (header, section and its fields, context, rich_text), then legacy ``attachments``
    (pretext, title, text, fields as ``title: value``, blocks, footer), as plain lines,
    links kept as ``label (url)``. A line seen before (the fallback ``text`` repeating a
    block) is said once. Still Slack-escaped (``&lt;``) for :func:`clean_text`."""
    lines: list[str] = []
    if isinstance(t := event.get("text"), str) and t.strip():
        lines.append(t)
    _blocks(event.get("blocks"), lines)
    _attachments(event.get("attachments"), lines)
    out: list[str] = []
    seen: set[str] = set()
    for raw in lines:
        for line in _mrkdwn(raw).splitlines():
            line = line.rstrip()
            key = " ".join(line.split()).casefold()
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(line)
    return "\n".join(out)[:limit]


def parse_click(payload: dict[str, Any], *, team_id: str) -> Click | Dropped:
    """A ``block_actions`` payload as a :class:`Click` on our approval button, or why not."""
    if payload.get("type") != "block_actions":
        return Dropped("unsupported")
    team = _dict(payload.get("team"))
    user = _dict(payload.get("user"))
    if team is None or user is None:
        return Dropped("malformed")
    if _s(team, "id") != team_id or _s(user, "team_id") not in (None, team_id):
        return Dropped("other_team")
    container = _dict(payload.get("container")) or {}
    channel = _s(container, "channel_id") or _s(_dict(payload.get("channel")) or {}, "id")
    message = _dict(payload.get("message")) or {}
    ts = _s(container, "message_ts") or _s(message, "ts")
    actions: object = payload.get("actions")
    uid = _s(user, "id")
    if (
        uid is None
        or channel is None
        or ts is None
        or not _ID.match(uid)
        or not isinstance(actions, list)
        or not actions
    ):
        return Dropped("malformed")
    action = _dict(cast(list[object], actions)[0])
    if action is None or _s(action, "action_id") not in ACTIONS:
        return Dropped("unsupported")
    try:
        value: object = json.loads(_s(action, "value") or "")
    except ValueError:
        return Dropped("malformed")
    v = _dict(value)
    approval_id = _s(v, "a") if v is not None else None
    code = _s(v, "c") if v is not None else None
    action_ts = _s(action, "action_ts") or ts
    if approval_id is None or code is None:
        return Dropped("malformed")
    return Click(
        user=uid,
        channel=channel,
        ts=ts,
        thread_ts=_s(message, "thread_ts"),
        approval_id=approval_id,
        code=code,
        decision="approve" if _s(action, "action_id") == APPROVE_ACTION else "deny",
        action_ts=action_ts,
    )


def clean_text(text: str, bot_user_id: str) -> str:
    """Strip the bot's ``<@BOT>`` and unescape ``&lt; &gt; &amp;``; whitespace trimmed."""
    out = re.sub(rf"<@{re.escape(bot_user_id)}(?:\|[^>]*)?>", "", text)
    return out.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").strip()


def mentions(text: str) -> list[str]:
    """The ``<@U…>`` users ``text`` mentions, in order, once each."""
    seen: list[str] = []
    for m in _MENTION.finditer(text):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def render_mentions(text: str, names: dict[str, str]) -> str:
    """``<@U123>`` -> ``@Name`` for every user in ``names``; others become ``@U123``."""
    return _MENTION.sub(lambda m: "@" + names.get(m.group(1), m.group(1)), text)


def ts_time(ts: str) -> datetime | None:
    """A Slack ``ts`` (``"1700000000.000100"``) as an aware datetime, or None."""
    try:
        return datetime.fromtimestamp(float(ts), UTC)
    except (ValueError, OverflowError, OSError):
        return None
