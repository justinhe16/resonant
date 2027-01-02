"""PER-390 through the real daemon: ``/swarm`` over iMessage (router, gate, tool, engine,
loop, ``ClaudeRunner``) and a plain-words request the Claude brain turns into a
``start_swarm`` call, then ``/runs G1`` and ``/cancel G1``. Members are the fake worker CLI
(``tests/fakes/claude``); nothing a member does is texted."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from test_e2e_runner import World, make_world, running
from test_runner_claude import until

from resonant.gateway.imessage.fixtures import FakeChatDB
from resonant.store import swarms as swarms_store
from resonant.store.db import kv_set


@pytest.fixture
def chat(tmp_path: Path) -> Iterator[FakeChatDB]:
    db = FakeChatDB(tmp_path / "chat.db")
    yield db
    db.close()


def swarm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # the world's one registered repo stands in for the research repo
    monkeypatch.setenv("RESONANT_SWARM__ENABLED", "true")
    monkeypatch.setenv("RESONANT_SWARM__REPO", "demo")
    monkeypatch.setenv("RESONANT_SWARM__TICK_S", "0.2")
    monkeypatch.setenv("RESONANT_SWARM__DEFAULT_ARCH", "independent")  # PER-392: default is lead


def members(w: World, code: str = "G1") -> list[str]:
    return [m.code for m in swarms_store.members(w.conn, code)]


async def test_swarm_command_starts_g1_with_three_explorers_and_one_start_line(
    tmp_path: Path, resonant_home: Path, chat: FakeChatDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    swarm_env(monkeypatch)
    w = make_world(tmp_path, resonant_home, chat, monkeypatch, scenario="hang")
    async with running(w):
        kv_set(w.conn, "swarm_allowed", True)  # PER-391: the owner's switch (off by default)
        reply = await w.say("/swarm compare three approaches to X agents=3 for=30m")
        assert reply == (
            "On it: G1 · 3 agents · independent · until 30m, 400M tokens or $10. "
            "/runs G1 to check, /cancel G1 to stop."
        )
        await until(lambda: len(members(w)) == 3, 30, "three explorers")
        runs = swarms_store.members(w.conn, "G1")
        assert {(r.role, r.repo) for r in runs} == {("explorer", "demo")}
        await until(
            lambda: sum(r.status == "running" for r in swarms_store.members(w.conn, "G1")) == 2,
            30,
            "two explorers working",
        )
        shown = await w.say("/runs G1")
        assert shown.startswith("G1 · running · independent · 2/3 members working")
        assert all(f"- {code} " in shown for code in members(w))
        too_many = await w.say("/swarm explore Y agents=25")
        assert too_many == "At most 20 agents in a swarm (swarm.max_agents); you asked for 25."
        cancelled = await w.say("/cancel G1")
        assert cancelled == "Cancelled G1: stopped 3 members."
        await until(
            lambda: all(not r.active for r in swarms_store.members(w.conn, "G1")), 30, "stopped"
        )
        # one start line, the two replies, the swarm's report (PER-394: a cancelled swarm
        # still publishes what exists), and nothing from any member
        await until(lambda: len(w.texts()) == 5, 60, "the report")
        assert w.texts()[:4] == [reply, shown, too_many, cancelled]
        assert w.texts()[4].startswith("G1 stopped (it was cancelled): 3 agents, ")


async def test_plain_words_start_a_swarm_through_the_brain(
    tmp_path: Path, resonant_home: Path, chat: FakeChatDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    swarm_env(monkeypatch)
    w = make_world(tmp_path, resonant_home, chat, monkeypatch, scenario="hang")
    async with running(w):
        kv_set(w.conn, "swarm_allowed", True)  # PER-391: the owner's switch (off by default)
        w.claude(
            calls=[{"name": "start_swarm",
                    "args": {"goal": "explore Y", "agents": 5, "until": "08:00"}}],
            answer="Started a swarm of 5 on Y until 8am.",
        )  # fmt: skip
        await w.say("spin up a swarm of 5 to explore Y until 8am")
        await until(lambda: swarms_store.get(w.conn, "G1") is not None, 30, "the swarm")
        swarm = swarms_store.get(w.conn, "G1")
        assert swarm is not None
        assert (swarm.goal, swarm.max_agents, swarm.max_seconds) == ("explore Y", 5, None)
        assert swarm.stop_at is not None and swarm.principal == "alice"
        await until(lambda: len(members(w)) == 5, 30, "five explorers")
        await w.say("/cancel G1")
        await until(
            lambda: all(not r.active for r in swarms_store.members(w.conn, "G1")), 30, "stopped"
        )


async def test_swarms_off_say_how_to_turn_them_on(
    tmp_path: Path, resonant_home: Path, chat: FakeChatDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = make_world(tmp_path, resonant_home, chat, monkeypatch)
    async with running(w):
        reply = await w.say("/swarm explore Y")
        assert "swarm.enabled: true" in reply
        assert swarms_store.list_active(w.conn) == []


def working(w: World, n: int) -> bool:
    return sum(r.status == "running" for r in swarms_store.members(w.conn, "G1")) == n


async def test_swarm_off_status_and_on_by_text(
    tmp_path: Path, resonant_home: Path, chat: FakeChatDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PER-391: the owner's switch over the fast path: off pauses G1, status shows it, on
    resumes it; each change audited as typed text."""
    swarm_env(monkeypatch)
    w = make_world(tmp_path, resonant_home, chat, monkeypatch, scenario="hang")
    async with running(w):
        await w.say("/swarm on")
        await w.say("/swarm explore Y agents=2")
        await until(lambda: working(w, 2), 30, "two explorers working")
        off = await w.say("/swarm off")
        assert off.startswith("Swarm research is off. Paused G1: each member stops")
        await until(
            lambda: all(r.status == "waiting" for r in swarms_store.members(w.conn, "G1")),
            30,
            "both explorers parked",
        )
        status = await w.say("/swarm status")
        lines = status.split("\n")
        assert lines[0] == "Swarm research is off · 0 of 2 member slots in use."
        assert lines[1].startswith("G1 · paused · independent")
        on = await w.say("/swarm on")
        assert on == "Swarm research is on. Resuming G1."
        await until(lambda: working(w, 2), 30, "both explorers working again")
        await w.say("/cancel G1")
        rows = w.conn.execute(
            "SELECT detail FROM audit_log WHERE action = 'swarm.switch' ORDER BY id"
        ).fetchall()
        assert len(rows) == 3 and all('"via": "text"' in r["detail"] for r in rows)
