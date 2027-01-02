"""PER-398: follow-ups to the allow-swarm switch (PER-391) and the driven architectures
(PER-392). A fast off then on, forgiving the switch's waits before the flag, the switch-on wake
of a member whose wait wasn't recorded yet, the outside goal and stop reason in the snapshot,
the switch tool failing closed, the bound on a parked member's open tool call, a re-briefed
sub-lead's stale plan, a refused resume, and a start a kill left in flight."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from test_runner_claude import killall
from test_swarm_archs import Sim, explorers_do_their_round, plan, task
from test_swarm_engine import looping, members, running, start, swarm_world, wait
from test_swarm_switch import bare_engine

from resonant.config import LoopConfig, load_settings
from resonant.dashboard.snapshot import build_snapshot, to_remote
from resonant.executor import CallContext, ToolFailed
from resonant.loop import Loop, NewTask, SlotPool
from resonant.runners.claude import MAX_WAIT_S, Refused, Started
from resonant.store import runs as runs_store
from resonant.store import swarms as swarms_store
from resonant.store import tasks as task_store
from resonant.store.db import kv_get, kv_set, utcnow
from resonant.swarm import switch
from resonant.swarm.archs import MemberSpec
from resonant.swarm.engine import PLAN_KV, SwarmEngine
from resonant.tools import swarms as swarm_tools
from resonant.tools.base import BuiltinContext
from resonant.tools.runs import WithContext


def _swarm(db: sqlite3.Connection, state: swarms_store.State = "running", **kw: Any) -> str:
    g = swarms_store.create(db, principal="owner", goal=kw.pop("goal", "explore Y"),
                            arch=kw.pop("arch", "independent"), max_agents=2, slug="y",
                            **kw)  # fmt: skip
    if state != "pending":
        swarms_store.set_state(db, g.code, "running")
    if state == "paused":
        swarms_store.set_state(db, g.code, "paused", pause_reason="switch_off")
    return g.code


def _member(db: sqlite3.Connection, code: str, **kw: Any) -> runs_store.Run:
    return runs_store.create(db, repo="research", ask="explore", principal="owner",
                             session_id=kw.pop("session", "m"), max_seconds=600, swarm_id=code,
                             role=kw.pop("role", "explorer"))  # fmt: skip


def tool_ctx(db: sqlite3.Connection, engine: Any) -> BuiltinContext:
    state = SimpleNamespace(components=SimpleNamespace(runners={"swarm": engine}))
    return BuiltinContext(conn=db, state=cast(Any, state), registry=cast(Any, None),
                          principals=cast(Any, SimpleNamespace(owner="owner")))  # fmt: skip


def call_of(db: sqlite3.Connection, principal: str, **checkpoint: Any) -> CallContext:
    loop = Loop(db, {}, LoopConfig(), SlotPool(2, 1))
    tid = loop.create_task(NewTask(kind="chat", runner="local", priority=1, principal=principal,
                                   checkpoint=checkpoint))  # fmt: skip
    return CallContext(secrets={}, idempotency_key="k", task_id=tid)


def _state(db: sqlite3.Connection, code: str) -> tuple[str, str | None]:
    s = swarms_store.get(db, code)
    assert s is not None
    return s.state, s.pause_reason


# --- the switch ----------------------------------------------------------------------------


async def test_a_fast_off_then_on_never_leaves_a_swarm_paused_with_the_switch_on(
    db: sqlite3.Connection,
) -> None:
    engine = bare_engine(db)
    kv_set(db, switch.ALLOWED_KEY, True)
    code = _swarm(db)
    lock = engine._lock(code)  # pyright: ignore[reportPrivateUsage]
    await lock.acquire()  # a tick holds the swarm while the off call comes in
    off = asyncio.ensure_future(engine.set_allowed(False, by="owner", via="text"))
    await asyncio.sleep(0.05)
    assert switch.is_allowed(db) is False and _state(db, code) == ("running", None)
    switch.set_allowed(db, True, actor="owner", via="dashboard")  # on again meanwhile
    lock.release()
    res = await off
    assert switch.is_allowed(db) is True
    assert _state(db, code) == ("running", None)  # the off call re-read the switch
    assert res.swarms == []


async def test_turning_on_forgives_the_switchs_waits_before_the_flag(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = bare_engine(db)
    off_long = utcnow() - timedelta(days=2)
    a = _swarm(db, "paused")  # held by the switch
    b = _swarm(db, "paused")  # parked for a usage reset, then switched off
    swarms_store.set_state(db, b, "paused", pause_reason="usage_reset")
    parked = [_member(db, a), _member(db, b, session="n")]
    for m in parked:
        runs_store.update(db, m.code, status="waiting", wait_reason="usage_reset",
                          waiting_since=off_long)  # fmt: skip
    seen: list[datetime | None] = []
    flip = switch.set_allowed

    def watched(conn: sqlite3.Connection, allowed: bool, **kw: Any) -> bool:
        # the window: a member woken the moment the flag is on must find no 24 h wait
        seen.extend(r.waiting_since for r in (runs_store.get(db, m.code) for m in parked) if r)
        return flip(conn, allowed, **kw)

    monkeypatch.setattr(switch, "set_allowed", watched)
    await engine.set_allowed(True, by="owner", via="text")
    assert len(seen) == 2
    for since in seen:
        assert since is not None and (utcnow() - since).total_seconds() < 60
        assert (utcnow() - since).total_seconds() < MAX_WAIT_S


async def test_the_switch_on_wake_reaches_a_member_whose_wait_came_late(
    db: sqlite3.Connection,
) -> None:
    loop = Loop(db, {}, LoopConfig(tick_s=0.05, stuck_after_s=120), SlotPool(4, 1))
    engine = bare_engine(db)
    engine._wake_task = loop.wake  # pyright: ignore[reportPrivateUsage]
    code = _swarm(db, "paused")
    m = _member(db, code)
    tid = loop.create_task(NewTask(kind="claude_run", runner="claude", priority=1,
                                   principal="owner", checkpoint={"run": m.code}))  # fmt: skip
    runs_store.update(db, m.code, task_id=tid, status="waiting", wait_reason="usage_reset",
                      waiting_since=utcnow())  # fmt: skip
    task_store.set_status(db, tid, "running")  # its step is still returning its Wait
    await engine.set_allowed(True, by="owner", via="text")
    assert _state(db, code) == ("running", None)
    got = task_store.get_task(db, tid)
    assert got is not None and got.status == "running"  # the wake missed it
    wake_at = utcnow() + timedelta(seconds=300)  # now the loop records the HOLD_S wait
    db.execute("UPDATE tasks SET status = 'waiting', wait_reason = 'usage_reset', wake_at = ?"
               " WHERE id = ?", (wake_at.isoformat(), tid))  # fmt: skip
    await engine.tick(code)  # the next tick wakes it, not HOLD_S later
    got = task_store.get_task(db, tid)
    assert got is not None and got.status == "queued"


# --- outside text --------------------------------------------------------------------------


def _swarm_task(db: sqlite3.Connection, code: str, **checkpoint: Any) -> None:
    loop = Loop(db, {}, LoopConfig(), SlotPool(2, 1))
    tid = loop.create_task(NewTask(kind="swarm", runner="swarm", priority=1, principal="owner",
                                   checkpoint={"swarm": code, **checkpoint}))  # fmt: skip
    swarms_store.set_task(db, code, tid)


def test_a_swarm_from_a_tainted_task_shows_its_goal_as_outside_text_remotely(
    db: sqlite3.Connection,
) -> None:
    settings = load_settings()
    tainted = _swarm(db, goal="summarise what the email asked")
    _swarm_task(db, tainted, tainted=True)
    swarms_store.set_state(db, tainted, "concluding", stop_reason="tokens")
    clean = _swarm(db, goal="explore caching")
    _swarm_task(db, clean)
    quoted = _swarm(db, goal="explore quoting", arch="lead")
    _swarm_task(db, quoted)
    swarms_store.set_state(db, quoted, "concluding", stop_reason="the lead finished: <member>")
    kv_set(db, PLAN_KV + quoted, {"stop_outside": True})
    snap = build_snapshot(db, settings, started_at=utcnow(), diagram=False, owner="owner")
    assert snap.swarm is not None
    remote = to_remote(snap)
    assert remote.swarm is not None
    by = {s.code: s for s in remote.swarm.swarms}
    assert by[tainted].outside == ["goal", "stop_reason"]
    assert by[clean].outside == []
    assert by[quoted].outside == ["stop_reason"]  # a member's words; its goal is the owner's


async def test_start_swarm_marks_a_goal_from_outside_text(db: sqlite3.Connection) -> None:
    got: dict[str, Any] = {}

    async def fake_start(goal: str, principal: str, **kw: Any) -> Any:
        got.update(kw)
        return SimpleNamespace(code="G1", text="started")

    engine = SimpleNamespace(start=fake_start, until_of=lambda t: utcnow())  # pyright: ignore[reportUnknownLambdaType]
    handler = cast(WithContext, swarm_tools.handlers(tool_ctx(db, engine))["start_swarm"])
    await handler({"goal": "explore Y"}, call_of(db, "owner"))
    assert got["outside"] is False
    await handler({"goal": "explore Y"}, call_of(db, "owner", tainted=True))
    assert got["outside"] is True
    await handler({"goal": "explore Y"}, call_of(db, "alice"))  # a member's words
    assert got["outside"] is True


async def test_the_switch_tool_fails_closed_without_its_task(db: sqlite3.Connection) -> None:
    engine = bare_engine(db)
    handler = cast(WithContext, swarm_tools.handlers(tool_ctx(db, engine))["set_swarm_allowed"])
    with pytest.raises(ToolFailed, match="only the owner"):
        await handler({"allowed": True}, cast(Any, None))
    gone = CallContext(secrets={}, idempotency_key="k", task_id="no-such-task")
    with pytest.raises(ToolFailed, match="only the owner"):
        await handler({"allowed": True}, gone)
    assert switch.is_allowed(db) is False


# --- a parked member's open tool call ------------------------------------------------------


async def test_a_tool_call_with_no_result_doesnt_hold_a_park_past_the_bound(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang",
                                      extra=["--no-pr", "--tool-sleep", "60"])  # fmt: skip
    h.runner.park_tool_grace_s = 1.0
    await start(engine, agents=1)
    async with looping(h.loop):
        await wait(running(db, 1), "the member working")
        m = members(db)[0]
        await wait(lambda: (h.tmp(m.code) / "tool-start").exists(), "its long command")
        await engine.set_allowed(False, by="owner", via="text")
        await wait(lambda: h.run(m.code).status == "waiting", "parked past the bound", 20)
        assert not (h.tmp(m.code) / "tool-end").exists()  # its command never finished
        await engine.cancel("G1")
    await killall(h)


# --- a re-briefed sub-lead -----------------------------------------------------------------


def test_a_rebriefed_sublead_never_acts_on_its_last_briefs_plan(db: sqlite3.Connection) -> None:
    sim = Sim(db, "lead", 9)  # a lead, two sub-leads, six explorers
    sim.step()
    [lead] = sim.working()
    sim.plan_of(lead, plan(1, task("sub a", 60), task("sub b", 60)))
    sim.end(lead)
    sim.step()
    subs = sim.working("sublead")
    for s in subs:
        sim.plan_of(s, plan(1, task(f"{s.code} e")))
        sim.end(s)
    sim.step()
    explorers_do_their_round(sim, 1)
    sim.step()
    for s in sim.working("sublead"):
        sim.plan_of(s, json.dumps({"round": 2, "done": True, "reason": "covered"}))
        sim.end(s)
    sim.step()
    [lead] = sim.working("lead")
    sim.plan_of(lead, plan(2, task("sub c", 60), task("sub d", 60)))
    sim.end(lead)
    sim.step()
    again = sim.working("sublead")
    assert len(again) == 2 and {s.code for s in again} == {s.code for s in subs}  # resumed
    brief = sim.asks[again[0].code][-1]
    assert "plan/sublead-1/brief-2/round-1.json" in brief
    # its first brief's round-1.json is still in its worktree; it ends without a new one
    assert any(p.endswith("plan/sublead-1/round-1.json") for (c, p) in sim.files
               if c == again[0].code)  # fmt: skip
    sim.end(again[0])
    before = len(sim.working("explorer"))
    sim.step()
    assert len(sim.working("explorer")) == before  # no explorer started on the stale plan
    assert "there is no plan file" in sim.asks[again[0].code][-1]


# --- a refused resume and a start in flight -----------------------------------------------


class FakeRunner:
    """``resume_member`` and ``start_run`` as the engine calls them; ``kill`` makes the next
    start raise after it went through (a daemon killed before the engine saved the turn)."""

    def __init__(self, db: sqlite3.Connection, refuse: str | None = None) -> None:
        self.db = db
        self.refuse = refuse
        self.kill = False
        self.started: list[str] = []
        self.loop = Loop(db, {}, LoopConfig(), SlotPool(2, 1))

    async def resume_member(self, code: str, prompt: str, *, max_seconds: int | None) -> Any:
        if self.refuse is not None:
            return Refused(self.refuse)
        runs_store.reopen(self.db, code, max_seconds=600, resume_prompt=prompt,
                          ended=("done", "failed"))  # fmt: skip
        tid = self.loop.create_task(NewTask(kind="claude_run", runner="claude", priority=1,
                                            checkpoint={"run": code}))  # fmt: skip
        runs_store.update(self.db, code, task_id=tid)
        if self.kill:
            raise asyncio.CancelledError
        return Started(code, "research", 10)

    async def start_run(self, repo: str, ask: str, principal: str, **kw: Any) -> Any:
        self.started.append(ask)
        run = _member(self.db, kw["swarm_id"], role=kw["role"], session=f"s{len(self.started)}")
        if self.kill:
            raise asyncio.CancelledError
        return Started(run.code, repo, 10)


def _engine(db: sqlite3.Connection, runner: FakeRunner) -> SwarmEngine:
    engine = bare_engine(db)
    kv_set(db, switch.ALLOWED_KEY, True)
    engine._runner = lambda: cast(Any, runner)  # pyright: ignore[reportPrivateUsage]
    return engine


def _plan(db: sqlite3.Connection, code: str) -> dict[str, Any]:
    return cast(dict[str, Any], kv_get(db, PLAN_KV + code))


async def test_a_refused_resume_of_a_live_run_never_starts_a_second_one(
    db: sqlite3.Connection,
) -> None:
    runner = FakeRunner(db, refuse="R1 isn't ended any more.")
    engine = _engine(db, runner)
    code = _swarm(db, goal="find the fastest cache", arch="lead")
    old = _member(db, code, role="lead")
    runs_store.update(db, old.code, status="running")  # reopened by someone else meanwhile
    spec = MemberSpec(0, "Resonant resumed you: lead, round 2.", "lead", resume=old.code)
    got, why = await engine._start_member(swarms_store.get(db, code), spec)  # pyright: ignore[reportPrivateUsage,reportArgumentType]
    assert got is None and why == "R1 isn't ended any more."
    assert runner.started == []
    assert _plan(db, code).get("starting") is None


async def test_a_refused_resume_of_an_ended_run_restates_the_goal_in_a_new_run(
    db: sqlite3.Connection,
) -> None:
    runner = FakeRunner(db, refuse="R1's work is gone (its worktree was cleaned up).")
    engine = _engine(db, runner)
    code = _swarm(db, goal="find the fastest cache", arch="lead")
    old = _member(db, code, role="lead")
    runs_store.finish(db, old.code, "done", summary="round 1")
    spec = MemberSpec(0, "Resonant resumed you: lead, round 2.", "lead", resume=old.code)
    got, _why = await engine._start_member(swarms_store.get(db, code), spec)  # pyright: ignore[reportPrivateUsage,reportArgumentType]
    assert got is not None and got != old.code
    [ask] = runner.started
    assert "Goal: find the fastest cache" in ask and "couldn't be resumed" in ask
    assert ask.endswith("Resonant resumed you: lead, round 2.")
    assert _plan(db, code)["turns"] == {"0": 1}


@pytest.mark.parametrize("resume", [False, True])
async def test_a_kill_after_the_start_counts_its_turn_once(
    db: sqlite3.Connection, resume: bool
) -> None:
    runner = FakeRunner(db)
    engine = _engine(db, runner)
    code = _swarm(db)
    old = None
    if resume:
        old = _member(db, code)
        runs_store.finish(db, old.code, "done", summary="turn 1")
        kv_set(db, PLAN_KV + code, {"angle_of": {old.code: 0}, "turns": {"0": 1}})
    spec = MemberSpec(0, "explore", "explorer", resume=None if old is None else old.code)
    runner.kill = True
    with pytest.raises(asyncio.CancelledError):
        await engine._start_member(swarms_store.get(db, code), spec)  # pyright: ignore[reportPrivateUsage,reportArgumentType]
    assert _plan(db, code)["starting"] is not None  # the intent, saved before the await
    await engine.tick(code)  # its next tick settles it
    after = _plan(db, code)
    ms = swarms_store.members(db, code)
    assert len(ms) == 1  # never a second run for it
    assert after["starting"] is None and after["angle_of"] == {ms[0].code: 0}
    assert after["turns"] == {"0": 2 if resume else 1}
    await engine.tick(code)
    assert _plan(db, code)["turns"] == after["turns"]  # settled once


async def test_a_kill_before_the_start_drops_the_intent(db: sqlite3.Connection) -> None:
    engine = _engine(db, FakeRunner(db))
    code = _swarm(db)
    other = _member(db, code)  # another slot's member, working: never taken for the lost start
    runs_store.update(db, other.code, status="running")
    kv_set(db, PLAN_KV + code, {"angle_of": {other.code: 1}, "turns": {"1": 1},
                                "starting": {"slot": 0, "resume": None, "task": None}})  # fmt: skip
    await engine.tick(code)  # nothing started: the arch asks for it again
    after = _plan(db, code)
    assert after["starting"] is None
    assert (after["turns"], after["angle_of"]) == ({"1": 1}, {other.code: 1})
