"""PER-359: the persona prompts are built from the instance and the channel (``persona.py``).

Golden texts (``tests/fixtures/persona``): personal Resonant on iMessage, owner-only, is the
text these prompts had before PER-359 with only the example nouns made generic; a team
instance on Slack gets the team wording. Regenerate one only on purpose, and read its diff.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from resonant.brain import BRAIN_SYSTEM, brain_system, build_context, stable_prefix
from resonant.config import load_settings
from resonant.persona import PERSONAL, STYLES, Persona, persona_of
from resonant.principals import Principal, Principals, WorkspaceDefault
from resonant.runners import ask
from resonant.runners.ask_tools import McpSetup
from resonant.store.db import utcnow

GOLDEN = Path(__file__).parent / "fixtures" / "persona"
TEAM = Persona(name="Team", channel="slack", team=True)
OWNER_ONLY = Principals(principals={"alice": Principal(role="owner", identities=())})
TEAM_PRINCIPALS = Principals(
    principals={
        "alice": Principal(role="owner", identities=()),
        "bob": Principal(role="approver", identities=()),
    }
)


# Words only the iMessage entry of the style table may put in a prompt
IMESSAGE_ONLY = (
    "iMessage", "phone", "Mac mini", "this Mac", "the Mini", "texted", "text message",
    "text me", " texts", "one text from",
)  # fmt: skip


def _golden(name: str) -> str:
    return (GOLDEN / name).read_text().removesuffix("\n")


def _prompts(persona: Persona) -> dict[str, str]:
    return {
        "brain": brain_system(persona),
        "ask": ask.ask_prompt(persona),
        "tools": ask.ask_prompt(persona, tools=True),
        "session": ask.session_prompt(persona),
    }


@pytest.mark.parametrize("part", ["brain", "ask", "tools", "session"])
def test_personal_imessage_owner_only_golden(part: str) -> None:
    assert _prompts(PERSONAL)[part] == _golden(f"personal_imessage.{part}.txt")


@pytest.mark.parametrize("part", ["brain", "ask", "tools", "session"])
def test_team_slack_golden(part: str) -> None:
    assert _prompts(TEAM)[part] == _golden(f"team_slack.{part}.txt")


def test_constants_are_personal() -> None:
    """The exported constants stay personal Resonant's, so existing callers read the same."""
    assert BRAIN_SYSTEM == brain_system(PERSONAL) == brain_system()
    assert ask.ask_prompt() == ask.ASK_PROMPT
    assert ask.ask_prompt(tools=True) == ask.TOOLS_PROMPT
    assert ask.session_prompt() == f"{ask.SESSION_PROMPT} {ask.TOOL_NOTES} {ask.SHELL_PROMPT}"


def test_personal_wording_kept() -> None:
    assert BRAIN_SYSTEM.startswith(
        "You are Resonant, the owner's agent on their home Mac mini, texting over iMessage. "
    )
    assert "programs an extension adds" in BRAIN_SYSTEM
    assert "plain text for a phone" in ask.SESSION_PROMPT
    assert "Each user message is one text from the owner" in ask.SESSION_PROMPT
    assert "allow_trust_rule(scope=staging, action=deploy)" in ask.TOOL_NOTES


@pytest.mark.parametrize(
    "persona",
    [
        TEAM,
        Persona(channel="slack"),  # owner-only on Slack
        Persona(name="Team", channel="", team=True),  # unknown channel
        Persona(channel=""),
    ],
)
def test_no_imessage_wording_off_imessage(persona: Persona) -> None:
    """Only the iMessage entry of the style table names a phone, iMessage or the Mac mini."""
    for part, text in _prompts(persona).items():
        for phrase in IMESSAGE_ONLY:
            assert phrase not in text, (persona, part, phrase)


def test_team_names_the_team_and_the_requester() -> None:
    text = ask.session_prompt(TEAM)
    assert text.startswith("You are Team (built on Resonant), the team's agent, answering in")
    assert "from: <Name> (<role>)" in text
    assert "answer that person and name them" in text
    assert "short standard Markdown: bold the key fact or number" in text
    assert "the team" in brain_system(TEAM)


def test_every_placeholder_filled() -> None:
    for persona in (PERSONAL, TEAM, Persona(channel=""), Persona(channel="slack")):
        for text in _prompts(persona).values():
            assert "{p:" not in text
            assert not re.search(r"\{(?!max_chars\})[^}]*\}", text), text


def test_unknown_key_is_a_bug() -> None:
    with pytest.raises(KeyError):
        PERSONAL.fill("{p:nope}")


def test_persona_of_channels() -> None:
    assert Persona.of("Resonant", ("imessage",), team=False) == PERSONAL
    assert Persona.of("Team", ("slack",), team=True) == TEAM
    assert Persona.of("X", ("imessage", "slack"), team=True).channel == ""  # several: neutral
    assert Persona.of("X", (), team=False).channel == ""
    assert Persona.of("X", "fax", team=False).channel == ""  # not in the table
    assert PERSONAL.on("slack") == Persona(channel="slack")
    assert set(STYLES) == {"imessage", "slack", ""}


def test_persona_of_settings() -> None:
    personal = load_settings(channels={"imessage": {"enabled": True}})
    assert persona_of(personal, OWNER_ONLY) == PERSONAL
    team = load_settings(
        instance={"name": "team"},
        channels={"slack": {"enabled": True, "team_id": "T00000000", "bot_user_id": "U00000000"}},
    )
    assert persona_of(team, TEAM_PRINCIPALS) == TEAM
    default_only = Principals(
        principals={"alice": Principal(role="owner", identities=())},
        default=WorkspaceDefault(channel="slack"),
    )
    assert persona_of(team, default_only).team


def test_build_context_uses_the_channel_and_team(db: sqlite3.Connection, tmp_path: Path) -> None:
    settings = load_settings(runner={"code_dir": tmp_path / "code"})
    started = utcnow()
    personal = build_context(db, settings, principal="alice", principals=OWNER_ONLY,
                             text="hi", event_id=None, started_at=started)  # fmt: skip
    assert personal.prefix == stable_prefix()
    team = build_context(db, settings, principal="alice", principals=TEAM_PRINCIPALS,
                         text="hi", event_id=None, started_at=started,
                         source="slack")  # fmt: skip
    assert team.prefix[0]["content"] == brain_system(Persona(channel="slack", team=True))


def test_argv_carries_the_persona_then_the_instructions(tmp_path: Path) -> None:
    """``brain.instructions_file`` is still appended after the built prompt."""
    cfg = load_settings().brain.ask_claude
    scope = ask.AskScope.from_settings(load_settings(runner={"code_dir": tmp_path / "code"}))
    argv = ask.ask_argv(["claude"], cfg=cfg, scope=scope, kind="general", api_billing=False,
                        extra="\n\nRULES", persona=TEAM)  # fmt: skip
    system = argv[argv.index("--append-system-prompt") + 1]
    assert system == ask.ask_prompt(TEAM).replace("{max_chars}", str(cfg.reply_max_chars)) + (
        "\n\nRULES"
    )
    default = ask.ask_argv(["claude"], cfg=cfg, scope=scope, kind="general", api_billing=False)
    assert default[default.index("--append-system-prompt") + 1] == ask.ASK_PROMPT.replace(
        "{max_chars}", str(cfg.reply_max_chars)
    )


def test_session_argv_carries_the_persona_then_the_instructions(tmp_path: Path) -> None:
    cfg = load_settings().brain.ask_claude
    scope = ask.AskScope.from_settings(load_settings(runner={"code_dir": tmp_path / "code"}))
    mcp = McpSetup(config=tmp_path / "mcp.json", allowed=())
    argv = ask.session_argv(["claude"], cfg=cfg, scope=scope, api_billing=False, mcp=mcp,
                            session_id="s", resume=False, extra="\n\nRULES",
                            persona=TEAM)  # fmt: skip
    system = argv[argv.index("--append-system-prompt") + 1]
    assert (
        system
        == ask.session_prompt(TEAM).replace("{max_chars}", str(cfg.reply_max_chars)) + "\n\nRULES"
    )


def test_owner_only_keeps_imessage_with_other_channels() -> None:
    """Personal Resonant with Slack enabled too still reads as before (iMessage, owner-only);
    a team with both is neutral."""
    assert Persona.of("Resonant", ("imessage", "slack"), team=False) == PERSONAL
    assert Persona.of("Team", ("imessage", "slack"), team=True).channel == ""
    both = load_settings(
        channels={
            "imessage": {"enabled": True},
            "slack": {"enabled": True, "team_id": "T00000000", "bot_user_id": "U00000000"},
        }
    )
    assert persona_of(both, OWNER_ONLY) == PERSONAL
    assert persona_of(load_settings(), OWNER_ONLY).channel == ""  # no channel: neutral


def test_renamed_owner_only_instance() -> None:
    p = Persona(name="Max", channel="imessage")
    assert brain_system(p).startswith(
        "You are Max (built on Resonant), the owner's agent on their home Mac mini, texting "
    )
    assert ask.session_prompt(p).startswith("You are Max (built on Resonant), the owner's agent")
    assert "through Max, their agent. You are Max's voice" in ask.ask_prompt(p, tools=True)


def test_team_says_the_person_asking() -> None:
    text = ask.session_prompt(TEAM)
    assert "`ask` is what the person asking wants done" in text
    assert "tell me right away when trading runs finish" in text
    assert "text me" not in text
    assert "`ask` is what the owner wants done" in ask.TOOL_NOTES
    assert "text me right away" in ask.TOOL_NOTES


def _asker(persona: Persona) -> Any:
    return SimpleNamespace(persona=persona, conn=None)


def test_ask_persona_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """A one-shot ask: the instance's persona; on a multi-channel instance (neutral), its
    asking conversation's channel when it has one."""
    task = SimpleNamespace(origin_event_id="e1")

    def get_task(conn: object, tid: str) -> object:
        return task if tid == "t1" else None

    def channel_of(conn: object, eid: str) -> str:
        return "slack"

    monkeypatch.setattr(ask, "get_task", get_task)
    monkeypatch.setattr(ask, "channel_of", channel_of)
    pick = cast(Any, ask.AskRunner._ask_persona)  # pyright: ignore[reportPrivateUsage]
    neutral = Persona(name="Team", channel="", team=True)
    assert pick(_asker(PERSONAL), {"requested_by": "t1"}) == PERSONAL  # one channel: its own
    assert pick(_asker(neutral), {"requested_by": "t1"}) == TEAM  # the conversation's
    assert pick(_asker(neutral), {"requested_by": "nope"}) == neutral  # no asking task
    assert pick(_asker(neutral), {}) == neutral  # a watch: no asking task
