"""Who the prompts say Resonant is, and how it writes (PER-359).

The brain's system prompt (``brain.context.BRAIN_SYSTEM``) and the Claude prompts
(``runners.ask``: one-shot asks, the Claude brain session, its tool and shell notes) are
templates. A :class:`Persona` fills them from what core already knows:

- **name**: ``instance.display_name`` ("Resonant" by default).
- **channel**: where the conversation is (``imessage``, ``slack``; ``""`` when unknown or when
  one prompt serves several channels). Its wording comes from one table, :data:`STYLES`.
- **team**: a team config (``Principals.team``, PER-293: an approver or a workspace default).
  An owner-only instance talks to the owner; a team instance talks to the team and names
  who asked.

The default persona (Resonant, iMessage, owner-only) fills every template with exactly the
text these prompts had before PER-359. ``brain.instructions_file`` is still appended after
the filled prompt, unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from resonant.instance import DEFAULT_DISPLAY_NAME

if TYPE_CHECKING:
    from resonant.config import Settings
    from resonant.principals import Principals


@dataclass(frozen=True)
class Style:
    """One channel's wording. ``owner_where``/``team_where``: where the agent is, after "the
    owner's agent" or "the team's agent" (empty: nothing said)."""

    owner_where: str
    team_where: str
    session_where: str  # the Claude session's first line: where the owner talks to it
    brain_style: str  # the local brain's reply style
    reply_style: str  # Claude's: "Answer like a terse coworker: <reply_style>, ..."
    sent_by: str  # how a question arrives: "sent <sent_by> through Resonant"
    text: str  # one message, as a noun
    texts: str  # several
    sent: str  # what Resonant did with a message it sent
    be_told: str  # "report=now only when they ask to <be_told> as soon as it's done"
    host: str  # the machine Resonant runs on, as a reply names it
    owner_of: str  # one-shot asks: "for <owner_of>" (owner-only)
    tell_me: str  # a request quoted in the tool notes: "<tell_me> right away when ..."


# The one per-channel table. Only the iMessage entry names a phone or the owner's Mac.
STYLES: dict[str, Style] = {
    "imessage": Style(
        owner_where=" on their home Mac mini, texting over iMessage",
        team_where=", texting over iMessage",
        session_where=" on this Mac, and the only voice they hear: one long conversation by "
        "text message",
        brain_style="short plain text, no markdown",
        reply_style="plain text for a phone",
        sent_by="by text message",
        text="text",
        texts="texts",
        sent="texted",
        be_told="be texted",
        host="the Mini",
        owner_of="the owner of this Mac",
        tell_me="text me",
    ),
    "slack": Style(
        owner_where=", answering in Slack",
        team_where=", answering in Slack threads in a team workspace",
        session_where=", answering in Slack: one long conversation",
        # PER-362: Slack renders standard Markdown (a markdown block)
        brain_style="short standard Markdown: bold the key fact or number, short - lists, at "
        "most one heading level, a table only when small (6 rows at most)",
        reply_style="short standard Markdown: bold the key fact or number, short - lists, a "
        "table only when small (6 rows at most)",
        sent_by="in Slack",
        text="message",
        texts="messages",
        sent="posted",
        be_told="hear",
        host="this machine",
        owner_of="the owner",
        tell_me="tell me",
    ),
    "": Style(  # an unknown channel, or several: neutral
        owner_where="",
        team_where="",
        session_where=": one long conversation",
        brain_style="short plain text, no markdown",
        reply_style="plain text",
        sent_by="as a message",
        text="message",
        texts="messages",
        sent="sent",
        be_told="hear",
        host="this machine",
        owner_of="the owner",
        tell_me="tell me",
    ),
}

_PLACEHOLDER = re.compile(r"\{p:([a-z_]+)\}")


@dataclass(frozen=True)
class Persona:
    """The instance and channel a prompt is for. ``Persona()``: personal Resonant on
    iMessage, owner-only (the prompts' text before PER-359)."""

    name: str = DEFAULT_DISPLAY_NAME
    channel: str = "imessage"
    team: bool = False

    @classmethod
    def of(cls, name: str, channels: tuple[str, ...] | str, *, team: bool) -> Persona:
        """``channels``: the conversation's channel, or an instance's enabled channels (one:
        that one; none or several: neutral, for a prompt that serves them all; an owner-only
        instance with iMessage among them: iMessage, so personal Resonant reads as before)."""
        if isinstance(channels, str):
            channel = channels
        elif not team and "imessage" in channels:
            channel = "imessage"  # an owner-only instance texts its owner, whatever else it has
        else:
            channel = channels[0] if len(channels) == 1 else ""
        return cls(name=name, channel=channel if channel in STYLES else "", team=team)

    def on(self, channel: str) -> Persona:
        """The same instance in a conversation on ``channel``."""
        return Persona.of(self.name, channel, team=self.team)

    @property
    def style(self) -> Style:
        return STYLES.get(self.channel, STYLES[""])

    def _intro(self) -> str:
        """How the first line names the instance: a renamed one says once what it runs on,
        so the prompt's later "Resonant" (the framework, its tools) still reads right."""
        if self.name == DEFAULT_DISPLAY_NAME:
            return self.name
        return f"{self.name} (built on {DEFAULT_DISPLAY_NAME})"

    def words(self) -> dict[str, str]:
        """Every placeholder's text (``{p:<key>}`` in a template)."""
        s, team = self.style, self.team
        agent = "the team's agent" if team else "the owner's agent"
        where = s.team_where if team else s.owner_where
        several = (
            " Several people write here; each message says who wrote it (from: <Name> "
            "(<role>)): answer that person and name them when it helps."
            if team
            else ""
        )
        if team:
            session_head = (
                f"You are {self._intro()}, the team's agent{s.team_where}: one long "
                f"conversation. Each user message is one {s.text} from someone on the team"
            )
        else:
            session_head = (
                f"You are {self._intro()}, the owner's agent{s.session_where}. Each user "
                f"message is one {s.text} from the owner"
            )
        return {
            "persona": f"You are {self._intro()}, {agent}{where}.{several}",
            "brain_style": s.brain_style,
            "reply_style": s.reply_style,
            "session_head": session_head,
            "session_who": (
                " Its first line says which thread and who wrote it (from: <Name> (<role>)): "
                "answer that person and name them when it helps."
                if team
                else ""
            ),
            "me": self.name,
            "agent_of": "the team's agent" if team else "their agent",
            "ask_for": "someone on the team" if team else s.owner_of,
            "sent_by": s.sent_by,
            "asker": "someone" if team else "the owner",
            "approver": "an approver" if team else "the owner",
            "ask_whom": "anyone" if team else "the owner",
            "reader": "the team" if team else "the owner",
            "request": "The request" if team else "The owner's request",
            "message": "the message" if team else "the owner's message",
            "current": f"the current {s.text}" if team else f"the owner's current {s.text}",
            "since_texts": f"people's {s.texts}" if team else f"the owner's {s.texts}",
            "approvals": "approvals (the owner's or an approver's)"
            if team
            else "the owner's approvals",
            "being_asked": "the owner or an approver is being asked now"
            if team
            else "the owner is being asked now",
            "host": s.host,
            "text": s.text,
            "texts": s.texts,
            "sent": s.sent,
            "be_told": s.be_told,
            "tell_me": s.tell_me,
            "requester": "the person asking" if team else "the owner",
        }

    def fill(self, template: str) -> str:
        """``template`` with every ``{p:<key>}`` replaced (an unknown key is a bug: KeyError)."""
        words = self.words()
        return _PLACEHOLDER.sub(lambda m: words[m.group(1)], template)


PERSONAL = Persona()


def persona_of(settings: Settings, principals: Principals) -> Persona:
    """An instance's persona: its display name, its enabled channels (one: that one;
    several: neutral) and whether its principals are a team config."""
    return Persona.of(
        settings.instance.display_name, settings.channels.enabled(), team=principals.team
    )
