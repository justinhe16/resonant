"""PER-390: research swarms end to end on the real ``ClaudeRunner`` and loop, with the fake
``claude`` CLI (``tests/fakes/claude``) as every member: start, a token cap, a time cap, a
usage-limit park and resume, cancel, a restart mid-swarm, slots, and members that never
reach the owner."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from test_runner_claude import Harness, build, killall, until

from resonant.config import LoopConfig, SwarmConfig
from resonant.loop import Loop, SlotPool
from resonant.router.render import render_runs
from resonant.runners.claude import Refused, Started
from resonant.runners.worker_cli import EXIT_DENIED, EXIT_OK, Ask, Check, SelfOp, ToolRequest
from resonant.store import runs as runs_store
from resonant.store import swarms as swarms_store
from resonant.store import tasks as task_store
from resonant.store.db import iso, kv_get, kv_set, utcnow
from resonant.swarm import autonomy
from resonant.swarm import engine as engine_mod
from resonant.swarm.engine import PLAN_KV, SwarmEngine, SwarmRefused, SwarmStarted
from resonant.tools.swarms import list_one

SWARM_KEY_REF = "swarm/api_key"
SWARM_KEY = "sk-swarm-" + "k3y" * 8


class FakePlanner:
    """The lead model's one-shot, answered in code."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, int, str | None]] = []

    async def angles(self, goal: str, n: int, model: str | None) -> list[str] | None:
        self.asked.append((goal, n, model))
        return [f"angle {i + 1}" for i in range(n)]


def swarm_world(
    tmp_path: Path,
    db: sqlite3.Connection,
    *,
    scenario: str = "happy",
    extra: Sequence[str] = ("--no-pr",),
    max_runs: int = 4,
    **cfg: Any,
) -> tuple[Harness, SwarmEngine, FakePlanner]:
    h = build(tmp_path, db, repos=("research", "proj"), scenario=scenario, extra=list(extra),
              max_runs=max_runs, swarm_key_secret=SWARM_KEY_REF)  # fmt: skip
    h.keychain.items[SWARM_KEY_REF] = SWARM_KEY
    h.loop.slots = SlotPool(max_runs + 2, 1)  # the loop's Claude slots are never the limit here
    planner = FakePlanner()
    kv_set(db, "swarm_allowed", True)  # PER-391: the owner's switch (off by default)
    cfg.setdefault("default_arch", "independent")  # PER-392: the default is lead; these are 390's
    engine = SwarmEngine(
        db,
        cfg=SwarmConfig(enabled=True, repo="research", tick_s=0.2, **cfg),
        runner=lambda: h.runner,
        channel=h.chan,  # pyright: ignore[reportArgumentType]
        planner=planner,
        create_task=h.loop.create_task,
        cancel_task=h.loop.cancel,
        wake_task=h.loop.wake,
    )
    attach(h, engine, h.loop)
    return h, engine, planner


def attach(h: Harness, engine: SwarmEngine, loop: Loop) -> None:
    h.runner.swarm = engine
    h.runner.on_usage = engine.on_usage
    loop.runners[engine.name] = engine
    loop.runners[h.runner.name] = h.runner


@contextlib.asynccontextmanager
async def looping(loop: Loop) -> AsyncGenerator[None]:
    """The real loop in the background for the whole block (``Loop.stop`` is for good)."""
    running = asyncio.ensure_future(loop.run())
    try:
        yield
    finally:
        loop.stop()
        await running


async def wait(pred: Callable[[], bool], what: str, limit_s: float = 60.0) -> None:
    await until(pred, limit_s, what)


def swarm(db: sqlite3.Connection, code: str = "G1") -> swarms_store.Swarm:
    got = swarms_store.get(db, code)
    assert got is not None
    return got


def members(db: sqlite3.Connection, code: str = "G1") -> list[runs_store.Run]:
    return swarms_store.members(db, code)


def ended(db: sqlite3.Connection, code: str = "G1") -> Callable[[], bool]:
    return lambda: not swarm(db, code).active and not any(m.active for m in members(db, code))


async def start(engine: SwarmEngine, goal: str = "compare three approaches to X", **kw: Any) -> str:
    res = await engine.start(goal, "owner", **kw)
    assert isinstance(res, SwarmStarted), res
    return res.code


# --- start ---------------------------------------------------------------------------------


def running(db: sqlite3.Connection, n: int, code: str = "G1") -> Callable[[], bool]:
    return lambda: sum(m.status == "running" for m in members(db, code)) == n


async def test_a_swarm_starts_its_explorers_with_one_start_line(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, planner = swarm_world(tmp_path, db, scenario="hang")
    res = await engine.start("compare three approaches to X", "owner", agents=3, for_minutes=30)
    assert res == SwarmStarted(
        "G1",
        "On it: G1 · 3 agents · independent · until 30m, 400M tokens or $10. "
        "/runs G1 to check, /cancel G1 to stop.",
    )
    async with looping(h.loop):
        await wait(running(db, 2), "two members working")
        s = swarm(db)
        assert s.state == "running" and s.arch == "independent" and s.max_agents == 3
        assert (s.max_seconds, s.max_tokens, s.max_usd) == (1800, 400_000_000, 10.0)
        assert planner.asked == [("compare three approaches to X", 3, "opus")]
        ms = members(db)
        assert len(ms) == 3
        assert {(m.role, m.model, m.repo) for m in ms} == {("explorer", "sonnet", "research")}
        assert [m.status for m in ms].count("queued") == 1  # 2 slots for members, 2 for runs
        assert all(m.max_seconds <= 1800 for m in ms)
        for m in (m for m in ms if m.status == "running"):
            await wait(lambda m=m: (h.tmp(m.code) / "argv.json").exists(), "the session")
            assert m.branch == f"swarm/G1/{m.code}"
            assert (Path(cast(str, m.workspace)) / f"swarms/{s.slug}").is_dir()
            [call] = h.argv_log(m.code)
            argv, env = call["argv"], call["env"]
            # the thin guard whatever runner.guard says (off here): no connectors, project only
            assert "--strict-mcp-config" in argv
            assert argv[argv.index("--setting-sources") + 1] == "project"
            prompt = argv[argv.index("--append-system-prompt") + 1]
            assert "Never ask the owner anything" in prompt
            assert 'resonant ask "<question>"' not in prompt
            assert "never open a pull request" in prompt and f"swarms/{s.slug}/" in prompt
            assert env.get("SWARM_API_KEY") == SWARM_KEY
            assert env["HOME"].startswith(str(h.code_dir(m.code)))
        assert h.chan.sent == []  # the start line is the tool's reply; members say nothing
        await engine.cancel("G1")
    await killall(h)


async def test_refusals_say_why(tmp_path: Path, db: sqlite3.Connection) -> None:
    _h, engine, _planner = swarm_world(tmp_path, db)
    too_many = await engine.start("explore Y", "owner", agents=25)
    assert too_many == SwarmRefused(
        "At most 20 agents in a swarm (swarm.max_agents); you asked for 25."
    )
    unscored = await engine.start("explore Y", "owner", arch="tournament")  # PER-395
    assert isinstance(unscored, SwarmRefused)
    assert unscored.reason.startswith("A tournament swarm needs a scoring command")
    assert 'score="python3 bench/score.py"' in unscored.reason  # with an example
    alone = await engine.start("explore Y", "owner", arch="lead", agents=1)
    assert alone == SwarmRefused("A lead swarm needs at least 2 agents: a lead and an explorer.")
    engine.cfg = SwarmConfig(enabled=False)
    off = await engine.start("explore Y", "owner")
    assert isinstance(off, SwarmRefused) and "swarm.enabled: true" in off.reason
    engine.cfg = SwarmConfig(enabled=True, repo="nope")
    unknown = await engine.start("explore Y", "owner")
    assert isinstance(unknown, SwarmRefused) and "'nope' isn't registered" in unknown.reason
    assert swarms_store.list_active(db) == [] and runs_store.recent(db) == []


async def test_a_failing_sandbox_check_refuses_the_swarm(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, _planner = swarm_world(tmp_path, db)
    h.runner._self_check = lambda _p: (False, "write into ~/.resonant gave 0")  # pyright: ignore[reportPrivateUsage]
    res = await engine.start("explore Y", "owner")
    assert isinstance(res, SwarmRefused)
    assert "sandbox check failed here (write into ~/.resonant gave 0)" in res.reason
    assert swarms_store.list_active(db) == []


async def test_omitted_caps_take_the_defaults(tmp_path: Path, db: sqlite3.Connection) -> None:
    _h, engine, _planner = swarm_world(tmp_path, db, default_agents=2, default_minutes=90,
                                       default_tokens=1_000_000, default_usd=3)  # fmt: skip
    code = await start(engine, "explore Y")
    s = swarm(db, code)
    assert (s.max_agents, s.max_seconds, s.max_tokens, s.max_usd) == (2, 5400, 1_000_000, 3.0)
    # with an end time and no duration, the end time is the time cap
    code = await start(engine, "explore Z", until=utcnow() + timedelta(hours=2))
    assert swarm(db, code).max_seconds is None and swarm(db, code).stop_at is not None


async def test_until_earlier_than_now_is_tomorrow_in_the_start_line(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    _h, engine, _planner = swarm_world(tmp_path, db)
    now = engine.clock().astimezone(engine.tz)
    earlier = (now - timedelta(minutes=5)).strftime("%H:%M")
    at = engine.until_of(earlier)
    assert timedelta(hours=23) < at - now < timedelta(hours=24)
    res = await engine.start("explore Y", "owner", until=at)
    assert isinstance(res, SwarmStarted) and f"until {earlier}, 400M tokens or $10" in res.text


# --- caps ----------------------------------------------------------------------------------


async def test_a_token_cap_stops_the_swarm_and_names_it(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    # each session counts 6965 tokens (the fake's --usage-turns 3)
    h, engine, _planner = swarm_world(tmp_path, db, extra=["--no-pr", "--usage-turns", "3"])
    await start(engine, agents=3, tokens=15_000)
    async with looping(h.loop):
        await wait(ended(db), "the swarm to end")
    s = swarm(db)
    assert s.state == "done" and s.stop_reason == "tokens"
    assert s.tokens_used >= 15_000
    [(who, text)] = h.chan.sent  # one end line, nothing from any member
    assert who == "owner" and text.startswith("G1 done (it reached its token cap): ")


async def test_a_time_cap_stops_working_members(tmp_path: Path, db: sqlite3.Connection) -> None:
    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang")
    await start(engine, agents=2, for_minutes=30)
    async with looping(h.loop):
        await wait(running(db, 2), "both members working")
        swarms_store.add_usage(db, "G1", 0, 0.0, seconds=1800)  # half an hour of active time
        await wait(ended(db), "the swarm to stop")
    s = swarm(db)
    assert s.state == "done" and s.stop_reason == "time"
    assert {(m.status, m.failure) for m in members(db)} == {("cancelled", "swarm cap")}
    [(_who, text)] = h.chan.sent
    assert text.startswith("G1 done (its time ran out): 2 members")
    await killall(h)


async def test_explorers_that_end_are_continued_on_their_angle(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, _planner = swarm_world(tmp_path, db, extra=["--no-pr", "--usage-turns", "1"])
    await start(engine, agents=2)
    async with looping(h.loop):
        await wait(lambda: len(members(db)) >= 4, "the explorers continued")
        await engine.cancel("G1")
        await wait(ended(db), "the swarm cancelled")
    later = members(db)[2:]
    assert all("continue: dig deeper or take an adjacent idea you noted" in m.ask for m in later)


# --- usage limit ---------------------------------------------------------------------------


async def test_a_usage_limit_parks_every_member_then_the_swarm_resumes(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, _planner = swarm_world(tmp_path, db, scenario="usage_limit",
                                      extra=["--no-pr", "--reset-in", "3600"])  # fmt: skip
    await start(engine, agents=3)
    async with looping(h.loop):

        def parked() -> bool:
            tasks = [task_store.get_task(db, cast(str, m.task_id)) for m in members(db)]
            working = h.runner._working  # pyright: ignore[reportPrivateUsage]
            return (
                swarm(db).state == "paused"
                and len(tasks) == 3
                and all(t is not None and t.wait_reason == "usage_reset" for t in tasks)
                and not working
            )

        await wait(parked, "every member parked")
        # two hit the limit in their sessions; the third was parked before it started
        assert sorted(m.status for m in members(db)) == ["queued", "waiting", "waiting"]
        assert swarm(db).pause_reason == "usage_reset"
        tasks = [task_store.get_task(db, cast(str, m.task_id)) for m in members(db)]
        assert {(t.status, t.wait_reason) for t in tasks if t is not None} == {
            ("waiting", "usage_reset")
        }
        assert h.loop.slots.in_use == 0  # parked members hold no slot
        active_before = swarm(db).active_seconds
        # the limit resets: the swarm's wake and its members' tasks are due now
        plan = kv_get(db, PLAN_KV + "G1")
        plan["wake"] = iso(utcnow() - timedelta(seconds=1))
        kv_set(db, PLAN_KV + "G1", plan)
        db.execute(
            "UPDATE tasks SET wake_at = ? WHERE status = 'waiting'",
            (iso(utcnow() - timedelta(seconds=1)),),
        )
        h.loop._wakeup.set()  # pyright: ignore[reportPrivateUsage]
        await wait(
            lambda: swarm(db).state == "running" and any(m.status == "done" for m in members(db)),
            "work after the reset",
        )
        assert swarm(db).active_seconds < active_before + 30  # the wait wasn't active time
        resumed = next(m for m in members(db) if m.status == "done")
        assert "--resume" in h.argv_log(resumed.code)[-1]["argv"]
        await engine.cancel("G1")
    await killall(h)


# --- slots ---------------------------------------------------------------------------------


async def test_a_normal_run_starts_with_a_swarm_at_full_size(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang")
    await start(engine, agents=4)
    async with looping(h.loop):
        await wait(running(db, 2), "the swarm at full size")
        res = await h.runner.start_run("proj", "fix the flaky test", "owner")
        assert isinstance(res, Started)
        await wait(lambda: h.run(res.code).status == "running", "the normal run")
        assert sum(m.status == "running" for m in members(db)) == 2  # still two, no more
        assert [m.status for m in members(db)].count("queued") == 2
        await h.runner.cancel_run(res.code)
        await engine.cancel("G1")
    await killall(h)


async def test_two_swarms_share_the_member_slots(tmp_path: Path, db: sqlite3.Connection) -> None:
    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang", max_runs=6)  # 4 slots
    await start(engine, "first", agents=4)
    async with looping(h.loop):
        await wait(running(db, 4), "the first swarm at full size")
        await start(engine, "second", agents=2)
        await wait(lambda: len(members(db, "G2")) == 2, "the second's members")
        assert all(m.status == "queued" for m in members(db, "G2"))
        # a member of the first swarm ends: the slot goes to the second, not the first
        victim = next(m for m in members(db) if m.status == "running")
        await h.runner.cancel_run(victim.code)
        await wait(running(db, 1, "G2"), "the second swarm's first member working")
        assert running(db, 3)() and [m.status for m in members(db, "G2")].count("queued") == 1
        await engine.cancel("G1")
        await engine.cancel("G2")
    await killall(h)


# --- cancel, /runs G1 ------------------------------------------------------------------------


async def test_runs_g1_lists_members_and_cancel_stops_them_all(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang",
                                      extra=["--no-pr", "--usage-turns", "1"])  # fmt: skip
    await start(engine, agents=3)
    async with looping(h.loop):
        await wait(running(db, 2), "two members working")
        await wait(lambda: sum(runs_store.get(db, m.code).tokens_in or 0  # type: ignore[union-attr]
                               for m in members(db)) > 0, "tokens counted")  # fmt: skip
        shown = list_one(db, "G1")
        assert [r["code"] for r in shown["runs"]] == [m.code for m in members(db)]
        assert {r["status"] for r in shown["runs"]} == {"running", "queued"}
        text = render_runs(shown)
        assert text.startswith("G1 · running · independent · 2/3 members working")
        for m in members(db):
            assert f"- {m.code} {m.status} · " in text
        assert " 0 tokens" in text and "k tokens" in text
        assert await engine.cancel("G1", by="owner") == "Cancelled G1: stopped 3 members."
        await wait(ended(db), "every member stopped")
    s = swarm(db)
    assert s.state == "cancelled" and s.stop_reason == "cancelled"
    assert {m.status for m in members(db)} == {"cancelled"}
    swarm_task = task_store.get_task(db, cast(str, s.task_id))
    assert swarm_task is not None and swarm_task.status in ("cancelled", "done")  # over
    assert h.chan.sent == []  # the cancel's reply says it; no member texts
    assert await engine.cancel("G1") == "G1 isn't running (cancelled)."
    await killall(h)


async def test_cancelling_the_swarms_task_cancels_the_swarm(
    tmp_path: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine_mod, "TASK_CHECK_S", 0.1)
    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang")
    await start(engine, agents=2)
    async with looping(h.loop):
        await wait(running(db, 2), "both members working")
        h.loop.cancel(cast(str, swarm(db).task_id))
        await wait(ended(db), "the swarm and its members cancelled", limit_s=30)
    assert swarm(db).state == "cancelled"
    assert {m.status for m in members(db)} == {"cancelled"}
    await killall(h)


# --- restart -------------------------------------------------------------------------------


async def test_a_restart_mid_swarm_resumes_with_the_budget_left(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, planner = swarm_world(tmp_path, db, extra=["--no-pr", "--usage-turns", "3"])
    await start(engine, agents=2, tokens=10_000_000)
    async with looping(h.loop):  # the daemon stops when the block ends
        await wait(lambda: sum(m.status == "done" for m in members(db)) >= 2, "some work")
    before = swarm(db)
    assert before.state == "running" and before.tokens_used > 0
    # down for an hour; the budget has 20k tokens left
    db.execute("UPDATE swarms SET max_tokens = ? WHERE code = 'G1'",
               (before.tokens_used + 20_000,))  # fmt: skip
    plan = kv_get(db, PLAN_KV + "G1")
    plan["last_tick"] = iso(utcnow() - timedelta(hours=1))
    kv_set(db, PLAN_KV + "G1", plan)
    loop2 = Loop(db, {}, LoopConfig(tick_s=0.05, stuck_after_s=120), SlotPool(6, 1))
    engine2 = SwarmEngine(db, cfg=engine.cfg, runner=lambda: h.runner,
                          channel=h.chan,  # pyright: ignore[reportArgumentType]
                          planner=planner, create_task=loop2.create_task,
                          cancel_task=loop2.cancel, wake_task=loop2.wake,
                          tick_s=0.2)  # fmt: skip
    h.runner._create_task = loop2.create_task  # pyright: ignore[reportPrivateUsage]
    h.runner._cancel_task = loop2.cancel  # pyright: ignore[reportPrivateUsage]
    attach(h, engine2, loop2)
    async with looping(loop2):
        await wait(ended(db), "the swarm to finish after the restart")
    after = swarm(db)
    assert after.state == "done" and after.stop_reason == "tokens"
    assert after.tokens_used >= before.tokens_used + 20_000
    assert after.active_seconds < before.active_seconds + 60  # the hour down wasn't counted
    assert len(planner.asked) == 1  # the angles were kept, not asked again
    assert len(members(db)) > 2  # it went on starting explorers


# --- members never reach the owner ---------------------------------------------------------


async def test_a_members_ask_check_request_and_restart_never_reach_anyone(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, _planner = swarm_world(tmp_path, db)
    await start(engine, "explore Y", agents=1)
    member = runs_store.create(db, repo="research", ask="explore", principal="owner",
                               session_id="m", max_seconds=600, swarm_id="G1",
                               role="explorer")  # fmt: skip
    gone: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    desk = h.runner.desk
    began = time.monotonic()
    ask = await desk.handle(member.code, Ask("Which database should I use?"), gone)
    assert ask is not None and (ask.text, ask.exit) == (autonomy.ASK_REPLY, EXIT_OK)
    ok = await desk.handle(member.code, Check("web", "read", "the docs"), gone)
    assert ok is not None and ok.exit == EXIT_OK
    denied = await desk.handle(member.code, Check("prod", "deploy", "ship it"), gone)
    assert denied is not None and denied.exit == EXIT_DENIED and "allow-list" in denied.text
    wild = await desk.handle(member.code, Check("web", "read", "x", irreversible=True), gone)
    assert wild is not None and wild.exit == EXIT_DENIED
    req = await desk.handle(member.code, ToolRequest("acme", "deploy", (), "ship"), gone)
    assert req is not None and req.exit == EXIT_DENIED
    for op in ("restart", "update"):
        self_op = await desk.handle(member.code, SelfOp(op), gone)  # type: ignore[arg-type]
        assert self_op is not None and self_op.exit == EXIT_DENIED
    assert time.monotonic() - began < 5  # all at once, nothing waited for an answer
    assert db.execute("SELECT COUNT(*) FROM run_questions").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
    assert h.chan.sent == []
    audited = db.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action = 'run.swarm_autonomy'"
    ).fetchone()[0]
    assert audited == 7


async def test_a_members_session_ask_returns_at_once_and_its_note_is_not_texted(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, _planner = swarm_world(
        tmp_path, db,
        extra=["--no-pr", "--urgent-note", "found something big", "--check",
               "web:read:the paper", "--ask", "Which dataset?", "--usage-turns", "1"],
    )  # fmt: skip
    await start(engine, agents=1)
    async with looping(h.loop):
        await wait(
            lambda: any(m.status == "done" for m in members(db)[:1]), "the first explorer's session"
        )
        await engine.cancel("G1")
        await wait(ended(db), "the swarm to end")
    first = members(db)[0]
    calls = json.loads((h.tmp(first.code) / "cli.json").read_text())
    by = {c["argv"][0]: c for c in calls}
    assert by["ask"]["rc"] == 0 and "never ask the owner" in by["ask"]["out"]
    assert by["check"]["rc"] == 0
    assert db.execute("SELECT COUNT(*) FROM run_questions").fetchone()[0] == 0
    # nothing texted: not the urgent note, a question or a check (the cancel's reply says it)
    assert h.chan.sent == []
    assert runs_store.get(db, first.code).last_note == "found something big"  # type: ignore[union-attr]


async def test_a_members_step_may_run_its_own_session_time(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    from resonant.loop.loop import _step_limit  # pyright: ignore[reportPrivateUsage]

    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang")
    await start(engine, agents=1, for_minutes=240)  # past runner.max_minutes (45)
    async with looping(h.loop):
        await wait(running(db, 1), "the member working")
        member = members(db)[0]
        task = task_store.get_task(db, cast(str, member.task_id))
        assert task is not None
        assert _step_limit(h.runner, task) == member.max_seconds + 600 > 240 * 60 - 60
        normal = await h.runner.start_run("proj", "fix the flaky test", "owner")
        assert isinstance(normal, Started)
        other = task_store.get_task(db, cast(str, h.run(normal.code).task_id))
        assert other is not None and _step_limit(h.runner, other) == h.runner.max_step_s
        await h.runner.cancel_run(normal.code)
        await engine.cancel("G1")
    await killall(h)


async def test_no_path_texts_for_a_member(tmp_path: Path, db: sqlite3.Connection) -> None:
    h, engine, _planner = swarm_world(tmp_path, db)
    await start(engine, "explore Y", agents=1)
    member = runs_store.create(db, repo="research", ask="explore", principal="owner",
                               session_id="m", max_seconds=600, swarm_id="G1",
                               role="explorer")  # fmt: skip
    # a side effect's alert, the Remote Control URL and a late report all go through here
    await h.runner._send_run(member, "R9 pushed to main", dedupe_key="k")  # pyright: ignore[reportPrivateUsage]
    assert h.chan.sent == []


async def test_an_angle_that_never_started_gets_its_explorer(
    tmp_path: Path, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang")
    real = h.runner.start_run
    calls = 0

    async def refuse_once(*a: Any, **kw: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return Refused("busy right now")
        return await real(*a, **kw)

    monkeypatch.setattr(h.runner, "start_run", refuse_once)
    await start(engine, agents=2)
    async with looping(h.loop):
        await wait(
            lambda: sorted(kv_get(db, PLAN_KV + "G1")["angle_of"].values()) == [0, 1],
            "both angles started",
        )
        assert len(members(db)) == 2 and calls >= 3  # one refused, then both angles
        await engine.cancel("G1")
    await killall(h)


async def test_a_paused_swarm_still_stops_at_its_end_time(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    _h, engine, _planner = swarm_world(tmp_path, db)
    code = await start(engine, "explore Y", agents=1, until=utcnow() + timedelta(hours=1))
    swarms_store.set_state(db, code, "paused", pause_reason="usage_reset")
    plan = kv_get(db, PLAN_KV + code)
    plan["wake"] = iso(utcnow() + timedelta(hours=2))
    kv_set(db, PLAN_KV + code, plan)
    db.execute("UPDATE swarms SET stop_at = ? WHERE code = ?",
               (iso(utcnow() - timedelta(seconds=1)), code))  # fmt: skip
    await engine.tick(code)
    s = swarm(db, code)
    assert s.state == "done" and s.stop_reason == "until"
