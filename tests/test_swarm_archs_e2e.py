"""PER-392: the ``lead`` and ``board`` architectures end to end on the real ``ClaudeRunner``
and loop, with the fake ``claude`` CLI (``tests/fakes/claude``, ``--turn-map``) as the lead,
the explorers and the board agents: a multi-round lead swarm to its ``done``, a malformed plan,
a lead that fails and is replaced, a board swarm that cross-reads to its token cap, and the
switch off then on in each."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any, cast

from test_runner_claude import killall
from test_swarm_engine import ended, looping, members, start, swarm, swarm_world, wait

from resonant.store import swarms as swarms_store
from resonant.swarm import prompts


def world(tmp_path: Path, db: sqlite3.Connection, turns: dict[str, Any], **kw: Any) -> Any:
    extra = ["--no-pr", "--turn-map", json.dumps(turns)]
    kw.setdefault("max_runs", 5)  # three member slots
    kw.setdefault("default_arch", "lead")  # the configured default
    return swarm_world(tmp_path, db, extra=extra, **kw)


def assignment(objective: str, minutes: int = 20) -> dict[str, Any]:
    return {
        "objective": objective,
        "boundaries": f"only {objective}; the others take the rest",
        "output": f"notes on {objective}",
        "budget_minutes": minutes,
    }


def plan(n: int, *objectives: str) -> str:
    return json.dumps({"round": n, "assignments": [assignment(o) for o in objectives]})


def done(n: int, reason: str = "settled") -> str:
    return json.dumps({"round": n, "done": True, "reason": reason})


EXPLORER = {"board": [["read"], ["post", "--kind", "result", "a finding"]], "answer": "explored it"}


def turns_of(h: Any, code: str) -> list[str]:
    """The messages of every scripted turn the member took (``--turn-map``)."""
    path = h.tmp(code) / "turn-map.json"
    return [t["prompt"] for t in json.loads(path.read_text())] if path.exists() else []


def parked(h: Any, which: Any) -> Any:
    """Every one of ``which()`` is parked, and its step has returned (the runner works none
    of them), so the switch turned on wakes its task (test_swarm_switch's ``parked_all``)."""

    def check() -> bool:
        ms = which()
        working = h.runner._working  # pyright: ignore[reportPrivateUsage]
        return bool(ms) and all(m.status == "waiting" and m.code not in working for m in ms)

    return check


def role_of(db: sqlite3.Connection, role: str) -> list[Any]:
    return [m for m in members(db) if m.role == role]


# --- lead ----------------------------------------------------------------------------------


async def test_lead_runs_rounds_of_bounded_assignments_to_its_done(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    turns = {
        "Before I accept it": {"files": {"{plan}": done(3)}},
        "you are its lead": {
            "board": [["post", "--kind", "proposal", "three ways in"]],
            "files": {"{plan}": plan(1, "alpha", "beta", "gamma")},
        },
        "lead, round 2.": {"files": {"{plan}": plan(2, "deeper on alpha", "beta vs gamma")}},
        "lead, round 3.": {"files": {"{plan}": done(3)}},
        "Objective:": EXPLORER,
    }
    h, engine, planner = world(tmp_path, db, turns)
    res = await engine.start("find the fastest cache", "owner", agents=4)
    assert res.text.startswith("On it: G1 · 4 agents · lead · until 4h")  # the default arch
    async with looping(h.loop):
        await wait(ended(db), "the lead's done", 90)
    s = swarm(db)
    assert (s.state, s.stop_reason, s.arch) == ("done", "the lead finished: settled", "lead")
    assert planner.asked == []  # the lead plans; no one-shot split
    [lead] = role_of(db, "lead")
    explorers = role_of(db, "explorer")
    assert len(explorers) == 3 and len(members(db)) == 4  # resumed, never restarted
    assert lead.model == "opus" and {e.model for e in explorers} == {"sonnet"}
    argvs = [c["argv"] for c in h.argv_log(lead.code)]
    assert len(argvs) == 4 and all("--resume" in a for a in argvs[1:])  # r1, r2, r3, asked again
    said = turns_of(h, lead.code)
    assert "Round 1 is over" in said[1] and said[1].count("explored it") == 3
    assert "Result posts: #" in said[1] and "three ways in" in said[1]
    assert "more than a quarter of every budget is left" in said[3]
    objectives = [
        t.split("Objective: ")[1].split("\n")[0] for e in explorers for t in turns_of(h, e.code)
    ]
    assert sorted(objectives) == ["alpha", "beta", "beta vs gamma", "deeper on alpha", "gamma"]
    first = [turns_of(h, e.code)[0] for e in explorers]
    assert all("Boundaries (don't cover these; others do): only " in t for t in first)
    work = Path(cast(str, lead.workspace)) / prompts.folder(s.slug)
    assert [
        json.loads((work / f"plan/round-{n}.json").read_text())["round"] for n in (1, 2, 3)
    ] == [1, 2, 3]
    readme = (work / "README.md").read_text()
    assert "- arch: lead\n- agents: 4\n- caps: 4h, 400M tokens or $10" in readme
    assert "- lead: 1 (opus)\n- explorer: 3 (sonnet)" in readme
    results = swarms_store.posts(db, "G1", kinds=["result"])
    assert len(results) == 5 and {p.run_code for p in results} == {e.code for e in explorers}
    [(_who, text)] = h.chan.sent  # the swarm's end line; no member texted anyone
    assert text.startswith("G1 done (the lead finished: settled): 4 members")
    await killall(h)


async def test_a_malformed_plan_is_returned_once_then_ends_the_swarm(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    turns = {
        "you are its lead": {"files": {"{plan}": "{not json"}},
        "was refused": {"files": {"{plan}": json.dumps({"round": 1})}},
    }
    h, engine, _planner = world(tmp_path, db, turns)
    await start(engine, agents=3, arch="lead")
    async with looping(h.loop):
        await wait(ended(db), "the swarm to end on the second bad plan", 60)
    s = swarm(db)
    assert s.state == "done" and s.stop_reason == (
        'the lead wrote an invalid round 1 plan twice (the plan needs a non-empty "assignments" '
        'list (or "done": true with a "reason"))'
    )
    [lead] = members(db)  # no explorer ever started
    said = turns_of(h, lead.code)
    assert len(said) == 2 and "refused: the plan isn't valid JSON (JSONDecodeError" in said[1]
    [(_who, text)] = h.chan.sent
    assert text.startswith("G1 done (the lead wrote an invalid round 1 plan twice")
    await killall(h)


async def test_a_failed_lead_is_restarted_once_from_the_last_rounds_state(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    turns = {
        "Before I accept it": {"files": {"{plan}": done(2)}},
        "you are its lead": {"fail": "error"},
        "you take over at round 1": {"files": {"{plan}": plan(1, "alpha")}},
        "lead, round 2.": {"files": {"{plan}": done(2)}},
        "Objective:": EXPLORER,
    }
    h, engine, _planner = world(tmp_path, db, turns)
    await start(engine, agents=2, arch="lead")
    async with looping(h.loop):
        await wait(ended(db), "the swarm to finish under its second lead", 60)
    assert swarm(db).stop_reason == "the lead finished: settled"
    first, second = role_of(db, "lead")
    assert first.status == "failed" and second.status in ("done", "cancelled")
    assert "The lead before you failed" in turns_of(h, second.code)[0]
    await killall(h)


async def test_off_then_on_mid_round_resumes_the_same_assignments(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    turns = {
        "Before I accept it": {"files": {"{plan}": done(2)}},
        "you are its lead": {"files": {"{plan}": plan(1, "alpha", "beta", "gamma")}},
        "lead, round 2.": {"files": {"{plan}": done(2)}},
        "Objective:": {**EXPLORER, "sleep": 30},
    }
    h, engine, _planner = world(tmp_path, db, turns)
    await start(engine, agents=4, arch="lead")
    async with looping(h.loop):
        await wait(
            lambda: sum(m.status == "running" for m in role_of(db, "explorer")) == 3,
            "three explorers at work",
        )
        for e in role_of(db, "explorer"):
            await wait(lambda e=e: bool(turns_of(h, e.code)), "its assignment")
        await engine.set_allowed(False, by="owner", via="text")
        await wait(parked(h, lambda: role_of(db, "explorer")), "the explorers parked", 30)
        assert swarm(db).state == "paused"
        await asyncio.sleep(1.0)
        assert len(members(db)) == 4  # nothing new started while paused
        await engine.set_allowed(True, by="owner", via="text")
        await wait(ended(db), "the lead's done after the pause", 90)
    assert swarm(db).stop_reason == "the lead finished: settled"
    explorers = role_of(db, "explorer")
    assert len(explorers) == 3 and len(members(db)) == 4
    for e in explorers:  # each assignment once, its session resumed, not started again
        argvs = [c["argv"] for c in h.argv_log(e.code)]
        assert len(argvs) == 2 and "--resume" in argvs[1]
        assert len(turns_of(h, e.code)) == 1
    [lead] = role_of(db, "lead")
    report = turns_of(h, lead.code)[1]
    assert "Round 1 is over" in report and report.count("- explorer ") == 3
    await killall(h)


# --- board ---------------------------------------------------------------------------------


BOARD_FIRST = {
    "board": [
        ["read"],
        ["post", "--kind", "exploring", "cache eviction"],
        ["post", "--kind", "result", "LFU wins"],
        ["post", "--kind", "building", "trying ARC next"],
    ],
    "answer": "claimed and explored",
}
BOARD_NEXT = {
    "board": [
        ["read", "--since", "1"],
        ["post", "--kind", "exploring", "ARC"],
        ["post", "--kind", "result", "ARC ties"],
        ["post", "--kind", "building", "more"],
    ],
    "answer": "another thread",
}


async def test_board_agents_claim_work_cross_read_and_get_critique_reminders(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    turns = {"There is no lead": BOARD_FIRST, "Keep exploring toward the goal": BOARD_NEXT}
    h, engine, planner = world(tmp_path, db, turns, max_slots=4, max_runs=6)
    await start(engine, agents=4, arch="board", tokens=18 * 4 * 4 + 10)
    said: dict[str, list[str]] = {}

    def gather() -> bool:  # a member stopped at the cap loses its run dir: read as it goes
        for m in members(db):
            got = turns_of(h, m.code)
            if len(got) > len(said.get(m.code, [])):
                said[m.code] = got
        return any("Reminder: of your 6 posts" in t for ts in said.values() for t in ts)

    async with looping(h.loop):
        await wait(gather, "a board agent's third turn", 120)
        await wait(ended(db), "the board swarm to reach its token cap", 120)
    s = swarm(db)
    assert (s.state, s.stop_reason) == ("done", "tokens")  # never stopped before a cap
    assert planner.asked == [("compare three approaches to X", 4, "opus")]  # distinct angles
    agents = members(db)
    assert len(agents) == 4  # long-lived: resumed, not replaced
    posts = swarms_store.posts(db, "G1")
    for a in agents:
        mine = [p.kind for p in posts if p.run_code == a.code]
        assert mine[:3] == ["exploring", "result", "building"]  # claimed before it worked
    resumed = [t for ts in said.values() for t in ts[1:]]
    assert len(said) == 4 and all("Your starting angle: angle" in ts[0] for ts in said.values())
    assert all("check the board for an open `exploring` post" in ts[0] for ts in said.values())
    assert resumed and all(t.startswith(prompts.RESUME_HEAD) for t in resumed)
    peers = [
        t
        for code, ts in said.items()
        for t in ts[1:]
        if any(f" {p.run_code} " in t for p in posts if p.run_code != code)
    ]
    assert peers  # a resumed agent sees its peers' posts
    await killall(h)


async def test_a_paused_board_agent_resumes_with_the_posts_it_missed(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    turns = {
        "The swarm was paused": {"board": [["post", "--kind", "result", "after the pause"]]},
        "There is no lead": {
            "board": [["post", "--kind", "exploring", "cache eviction"]],
            "sleep": 30,
        },
        "Keep exploring toward the goal": {"sleep": 30},
    }
    h, engine, _planner = world(tmp_path, db, turns)
    await start(engine, agents=2, arch="board")
    async with looping(h.loop):
        await wait(lambda: len(swarms_store.posts(db, "G1")) == 2, "both claimed a thread")
        await engine.set_allowed(False, by="owner", via="text")
        await wait(parked(h, lambda: members(db)), "both parked", 30)
        a, b = members(db)
        missed = swarms_store.add_post(db, "G1", b.code, "result", "found while paused")
        await engine.set_allowed(True, by="owner", via="text")
        await wait(
            lambda: any("The swarm was paused" in t for t in turns_of(h, a.code)),
            "a's resumed turn",
            30,
        )
        said = next(t for t in turns_of(h, a.code) if "The swarm was paused" in t)
        assert f"#{missed.id} {b.code} result: found while paused" in said
        assert [c["argv"] for c in h.argv_log(a.code)][1].count("--resume") == 1
        assert len(members(db)) == 2
        await engine.cancel("G1")
    await killall(h)
