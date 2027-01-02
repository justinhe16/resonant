"""PER-391: the allow-swarm switch. The flag and its audit, ``/swarm on|off|status``, the
``set_swarm_allowed`` tool, the loopback ``POST /api/swarm/allowed`` and its origin checks, the
snapshot's ``swarm`` block, and the engine on the real ``ClaudeRunner`` and loop with the fake
``claude`` CLI: off mid-swarm and on again to a cap, a member mid-command, a swarm asked for
while off, ``stop_at`` passing while off, a restart while paused, both pauses, off and on
quickly."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from test_runner_claude import killall
from test_swarm_engine import (
    PLAN_KV,
    FakePlanner,
    attach,
    ended,
    looping,
    members,
    running,
    start,
    swarm,
    swarm_world,
    wait,
)

from resonant import killswitch
from resonant.api import DaemonState, create_app
from resonant.config import LoopConfig, SwarmConfig, load_settings
from resonant.dashboard.snapshot import Snapshot, build_snapshot, to_remote
from resonant.executor import CallContext, ToolFailed
from resonant.loop import Loop, NewTask, SlotPool
from resonant.principals import ADMIN_TOOLS, OWNER_TOOLS
from resonant.router import commands
from resonant.router.commands import ParseContext
from resonant.store import runs as runs_store
from resonant.store import swarms as swarms_store
from resonant.store.db import iso, kv_get, kv_set, utcnow
from resonant.swarm import switch
from resonant.swarm.engine import SwarmEngine, SwarmStarted
from resonant.tools import swarms as swarm_tools
from resonant.tools.base import BuiltinContext
from resonant.tools.runs import WithContext

PORT = 7777
ORIGIN = f"http://127.0.0.1:{PORT}"


def audits(db: sqlite3.Connection, action: str) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT requested_by, detail FROM audit_log WHERE action = ? ORDER BY id", (action,)
    ).fetchall()
    out = [json.loads(r["detail"]) for r in rows]
    for row, d in zip(rows, out, strict=True):
        if row["requested_by"] is not None:
            d["requested_by"] = row["requested_by"]
    return out


def bare_engine(db: sqlite3.Connection, **cfg: Any) -> SwarmEngine:
    """An engine with no runner: enough for the switch and an empty or store-only swarm."""
    loop = Loop(db, {}, LoopConfig(tick_s=0.05, stuck_after_s=120), SlotPool(4, 1))
    return SwarmEngine(db, cfg=SwarmConfig(enabled=True, **cfg), runner=lambda: None,
                       channel=cast(Any, None), planner=FakePlanner(),
                       create_task=loop.create_task, wake_task=loop.wake)  # fmt: skip


# --- the flag ------------------------------------------------------------------------------


def test_the_flag_is_off_by_default_and_audits_each_change(db: sqlite3.Connection) -> None:
    assert switch.is_allowed(db) is False
    kv_set(db, switch.ALLOWED_KEY, "yes")  # anything but true is off
    assert switch.is_allowed(db) is False
    assert switch.set_allowed(db, True, actor="owner", via="text") is True
    assert switch.is_allowed(db) is True
    assert switch.set_allowed(db, True, actor="owner", via="dashboard") is False  # no change
    assert switch.set_allowed(db, False, actor="owner", via="dashboard") is True
    rows = audits(db, "swarm.switch")
    assert [(r["allowed"], r["before"], r["requested_by"], r["via"]) for r in rows] == [
        (True, False, "owner", "text"),
        (False, True, "owner", "dashboard"),
    ]


def test_a_swarm_runs_only_with_the_config_and_the_switch(db: sqlite3.Connection) -> None:
    engine = bare_engine(db)
    assert engine.allowed() is False
    kv_set(db, switch.ALLOWED_KEY, True)
    assert engine.allowed() is True
    engine.cfg = SwarmConfig(enabled=False)
    assert engine.allowed() is False


# --- the command ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "tool", "args"),
    [
        ("on", "set_swarm_allowed", {"allowed": True}),
        ("OFF", "set_swarm_allowed", {"allowed": False}),
        ("off.", "set_swarm_allowed", {"allowed": False}),
        ("status?", "list_swarms", {}),
        # PER-398: off and pause are the off switch with anything after them, never a goal
        ("off please", "set_swarm_allowed", {"allowed": False}),
        ("off now", "set_swarm_allowed", {"allowed": False}),
        ("pause", "set_swarm_allowed", {"allowed": False}),
        ("Pause.", "set_swarm_allowed", {"allowed": False}),
        ("pause the swarms for tonight", "set_swarm_allowed", {"allowed": False}),
        ("off agents=2 for=1h", "set_swarm_allowed", {"allowed": False}),
        ("/off now", "set_swarm_allowed", {"allowed": False}),
        # with a real goal after it (4 words or more), on or status is a goal
        (
            "on caching strategies for agents",
            "start_swarm",
            {"goal": "on caching strategies for agents"},
        ),
        ("status pages for X agents=2", "start_swarm", {"goal": "status pages for X", "agents": 2}),
        ("off-grid solar", "start_swarm", {"goal": "off-grid solar"}),
        ("explore caching strategies", "start_swarm", {"goal": "explore caching strategies"}),
    ],
)
def test_swarm_on_off_status_are_the_switch_only_as_the_whole_text(
    text: str, tool: str, args: dict[str, Any]
) -> None:
    cmd = commands.BY_NAME["/swarm"]
    _sub, got, parsed = cmd.resolve(text, ParseContext())
    assert (got, parsed) == (tool, args)
    assert "set_swarm_allowed" in cmd.tools and "list_swarms" in cmd.tools


@pytest.mark.parametrize(
    ("text", "usage"),
    [
        ("off, please", "/swarm off"),  # punctuation keeps it off the sub: still never a goal
        ("off: now", "/swarm off"),
        ("pause, now", "/swarm off"),
        ("on now", "/swarm on"),  # too short for a goal: the switch word with noise after it
        ("on caching strategies", "/swarm on"),
        ("on now agents=2 for=1h", "/swarm on"),  # options aren't goal words
        ("status now", "/swarm status"),
    ],
)
def test_a_switch_word_with_noise_is_a_usage_error_never_a_swarm(text: str, usage: str) -> None:
    cmd = commands.BY_NAME["/swarm"]
    with pytest.raises(commands.UsageError) as err:
        cmd.resolve(text, ParseContext())
    assert err.value.usage == usage


def test_the_switch_is_the_owners_alone() -> None:
    assert "set_swarm_allowed" in ADMIN_TOOLS and "set_swarm_allowed" in OWNER_TOOLS
    spec = swarm_tools.SET_SWARM_ALLOWED
    assert spec.effective_level.value == "L2"


# --- the tool ------------------------------------------------------------------------------


def _ctx(db: sqlite3.Connection, engine: SwarmEngine | None) -> BuiltinContext:
    runners = {} if engine is None else {"swarm": engine}
    state = SimpleNamespace(components=SimpleNamespace(runners=runners))
    return BuiltinContext(conn=db, state=cast(Any, state), registry=cast(Any, None),
                          principals=cast(Any, SimpleNamespace(owner="owner")))  # fmt: skip


def _call(db: sqlite3.Connection, principal: str) -> CallContext:
    loop = Loop(db, {}, LoopConfig(), SlotPool(2, 1))
    tid = loop.create_task(NewTask(kind="chat", runner="local", priority=1, principal=principal))
    return CallContext(secrets={}, idempotency_key="k", task_id=tid)


async def test_the_tool_flips_the_switch_for_the_owner_only(db: sqlite3.Connection) -> None:
    engine = bare_engine(db)
    handler = cast(WithContext, swarm_tools.handlers(_ctx(db, engine))["set_swarm_allowed"])
    out = await handler({"allowed": True}, _call(db, "owner"))
    assert out == {"allowed": True, "changed": True, "swarms": [],
                   "text": "Swarm research is on."}  # fmt: skip
    again = await handler({"allowed": True}, _call(db, "owner"))
    assert again["changed"] is False and again["text"] == "Swarm research was already on."
    with pytest.raises(ToolFailed, match="only the owner"):
        await handler({"allowed": False}, _call(db, "alice"))
    with pytest.raises(ToolFailed, match="true or false"):
        await handler({"allowed": "no"}, _call(db, "owner"))
    assert switch.is_allowed(db) is True
    off = await handler({"allowed": False}, _call(db, "owner"))
    assert off["text"] == "Swarm research is off. /swarm on to allow swarms again."
    assert audits(db, "swarm.switch")[-1]["via"] == "text"


async def test_on_says_when_the_config_or_the_kill_switch_still_holds_swarms(
    db: sqlite3.Connection,
) -> None:
    engine = bare_engine(db)
    kv_set(db, "paused", True)
    res = await engine.set_allowed(True, by="owner", via="text")
    assert res.text == "Swarm research is on. Resonant is paused: nothing runs until /resume."
    engine.cfg = SwarmConfig(enabled=False)
    res = await engine.set_allowed(True, by="owner", via="text")
    assert "Swarms are still off in the config" in res.text and "swarm.enabled: true" in res.text


async def test_status_starts_with_the_switch_line(db: sqlite3.Connection) -> None:
    engine = bare_engine(db)
    swarms_store.create(db, principal="owner", goal="explore Y", arch="independent",
                        max_agents=2, slug="y")  # fmt: skip
    listed = await swarm_tools.handlers(_ctx(db, engine))["list_swarms"]({})
    first, second = listed["text"].split("\n")[:2]
    assert first == "Swarm research is off · 0 of 0 member slots in use."
    assert second.startswith("G1 · pending · independent")
    assert listed["allowed"] is False


# --- the endpoint --------------------------------------------------------------------------


def _app(db: sqlite3.Connection, engine: SwarmEngine | None) -> Any:
    settings = load_settings()
    assert settings.api.port == PORT
    loop = Loop(db, {}, settings.loop, SlotPool(2, 1))
    state = DaemonState(settings, db, loop, started_at=utcnow())
    runners = {} if engine is None else {"swarm": engine}
    state.components = cast(Any, SimpleNamespace(runners=runners, principals_loaded=False))
    return create_app(state)


def _client(app: Any, client: tuple[str, int] = ("127.0.0.1", 50000)) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=client)
    return httpx.AsyncClient(transport=transport, base_url=ORIGIN)


JSON = {"content-type": "application/json"}


async def test_the_post_works_from_the_minis_own_page(db: sqlite3.Connection) -> None:
    engine = bare_engine(db)
    code = swarms_store.create(db, principal="owner", goal="explore Y", arch="independent",
                               max_agents=1, slug="y").code  # fmt: skip
    async with _client(_app(db, engine)) as c:
        r = await c.post("/api/swarm/allowed", json={"allowed": True},
                         headers={"origin": ORIGIN, "sec-fetch-site": "same-origin"})  # fmt: skip
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["allowed"], body["changed"]) == (True, True)
        assert [s["code"] for s in body["swarms"]] == [code]
        assert r.headers["cache-control"] == "no-store"
        # curl on the Mini (no Origin) and a second press (no change)
        again = await c.post("/api/swarm/allowed", content=b'{"allowed": true}', headers=JSON)
        assert again.status_code == 200 and again.json()["changed"] is False
        off = await c.post("/api/swarm/allowed", json={"allowed": False},
                           headers={"origin": "http://localhost:7777",
                                    "host": "localhost:7777"})  # fmt: skip
        assert off.status_code == 200 and off.json()["allowed"] is False
        snap = (await c.get("/api/dashboard")).json()
    assert snap["swarm"]["allowed"] is False and snap["swarm"]["swarms"][0]["code"] == code
    assert [r["via"] for r in audits(db, "swarm.switch")] == ["dashboard", "dashboard"]


@pytest.mark.parametrize(
    ("headers", "client"),
    [
        ({"origin": "https://evil.example"}, None),  # a cross-origin page
        ({"origin": "null"}, None),  # a sandboxed frame or a file: page
        ({"origin": "http://127.0.0.1:8080"}, None),  # another local server's page
        ({"sec-fetch-site": "cross-site"}, None),
        ({"content-type": "text/plain"}, None),  # a no-preflight cross-site fetch
        ({"content-type": "application/x-www-form-urlencoded"}, None),  # a form post
        ({"host": "127.0.0.1:8080", "origin": "http://127.0.0.1:8080"}, None),  # not this port
        ({"host": "evil.example:7777"}, None),  # DNS rebinding
        ({}, ("10.0.0.9", 50000)),  # another host
    ],
)
async def test_the_post_is_refused_from_another_host_or_origin(
    db: sqlite3.Connection, headers: dict[str, str], client: tuple[str, int] | None
) -> None:
    app = _app(db, bare_engine(db))
    async with _client(app, client or ("127.0.0.1", 50000)) as c:
        sent = {**JSON, **headers}
        r = await c.post("/api/swarm/allowed", content=b'{"allowed": true}', headers=sent)
    assert r.status_code == 403, r.text
    assert switch.is_allowed(db) is False and audits(db, "swarm.switch") == []


@pytest.mark.parametrize(
    "body", [b"not json", b'{"allowed": "yes"}', b"[true]", b'{"allowed": true, "x": 1}', b"{}"]
)
async def test_a_bad_body_is_422(db: sqlite3.Connection, body: bytes) -> None:
    async with _client(_app(db, bare_engine(db))) as c:
        r = await c.post("/api/swarm/allowed", content=body, headers=JSON)
    assert r.status_code == 422 and switch.is_allowed(db) is False


async def test_no_engine_no_switch(db: sqlite3.Connection) -> None:
    async with _client(_app(db, None)) as c:
        r = await c.post("/api/swarm/allowed", json={"allowed": True})
        get = await c.get("/api/swarm/allowed")
    assert r.status_code == 503 and switch.is_allowed(db) is False
    assert get.status_code in (404, 405)


# --- the snapshot --------------------------------------------------------------------------


def test_the_snapshot_carries_the_switch_and_the_swarms_in_both_tiers(
    db: sqlite3.Connection,
) -> None:
    settings = load_settings()
    kv_set(db, switch.ALLOWED_KEY, True)
    g = swarms_store.create(db, principal="owner", goal="explore " + "y" * 400,
                            arch="independent", max_agents=2, slug="y", max_tokens=1000,
                            max_usd=2.0, max_seconds=600)  # fmt: skip
    swarms_store.set_state(db, g.code, "running")
    swarms_store.set_state(db, g.code, "paused", pause_reason="switch_off")
    member = runs_store.create(db, repo="research", ask="explore", principal="owner",
                               session_id="m", max_seconds=600, swarm_id=g.code,
                               role="explorer", model="sonnet")  # fmt: skip
    runs_store.update(db, member.code, tokens_in=10, tokens_out=5)
    for n in range(7):
        swarms_store.add_post(db, g.code, member.code, "result", f"finding {n} " + "z" * 400)
    snap = build_snapshot(db, settings, started_at=utcnow(), diagram=False)
    block = snap.swarm
    assert block is not None and (block.enabled, block.allowed) == (settings.swarm.enabled, True)
    [item] = block.swarms
    assert (item.code, item.state, item.pause_reason) == ("G1", "paused", "switch_off")
    assert len(item.goal) <= 300 and item.goal.endswith("[cut]")
    assert (item.tokens_used, item.max_tokens, item.max_usd, item.max_seconds) == (15, 1000, 2.0,
                                                                                   600)  # fmt: skip
    [m] = item.members
    assert (m.code, m.role, m.model, m.status, m.tokens) == (member.code, "explorer", "sonnet",
                                                             "queued", 15)  # fmt: skip
    assert [p.body.split(" ")[1] for p in item.last_posts] == ["2", "3", "4", "5", "6"]
    assert all(len(p.body) <= 300 for p in item.last_posts) and item.outside == ["last_posts"]
    remote = to_remote(snap)
    assert remote.swarm == snap.swarm  # the remote tier shows it too
    Snapshot.model_validate(remote.model_dump(mode="json"))


# --- the engine, end to end with the fake CLI -----------------------------------------------


def parked_all(h: Any, db: sqlite3.Connection, n: int) -> Any:
    def check() -> bool:
        ms = members(db)
        working = h.runner._working  # pyright: ignore[reportPrivateUsage]
        return len(ms) == n and all(m.status == "waiting" for m in ms) and not working

    return check


async def test_off_mid_swarm_parks_members_then_on_resumes_them_to_a_cap(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    # each session counts 6965 tokens; the first sessions hang, resumed ones finish
    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang_then_ok",
                                      extra=["--no-pr", "--usage-turns", "3"])  # fmt: skip
    await start(engine, agents=2, tokens=30_000)
    async with looping(h.loop):
        await wait(running(db, 2), "both members working")
        await wait(lambda: all((m.tokens_in or 0) > 0 for m in members(db)), "tokens counted")
        off = await engine.set_allowed(False, by="owner", via="text")
        assert off.changed and off.swarms == ["G1"]
        assert off.text.startswith("Swarm research is off. Paused G1: each member stops")
        assert (swarm(db).state, swarm(db).pause_reason) == ("paused", "switch_off")
        await wait(parked_all(h, db, 2), "both members parked, their slots free")
        tasks = [h.loop.conn.execute("SELECT wait_reason FROM tasks WHERE id = ?",
                                     (m.task_id,)).fetchone()[0] for m in members(db)]  # fmt: skip
        assert tasks == ["usage_reset", "usage_reset"]
        held = swarm(db)
        assert engine.switch_line() == "Swarm research is off · 0 of 2 member slots in use."
        await asyncio.sleep(1.0)  # five ticks
        assert swarm(db).active_seconds == held.active_seconds  # no active time while paused
        assert swarm(db).tokens_used == held.tokens_used
        on = await engine.set_allowed(True, by="owner", via="text")
        assert on.text == "Swarm research is on. Resuming G1."
        await wait(ended(db), "the swarm to reach its token cap")
    s = swarm(db)
    assert s.state == "done" and s.stop_reason == "tokens" and s.tokens_used >= 30_000
    assert s.active_seconds >= held.active_seconds  # it went on from where it stopped
    for m in members(db)[:2]:  # the same sessions, resumed
        argvs = [c["argv"] for c in h.argv_log(m.code)]
        assert len(argvs) == 2 and "--resume" in argvs[1]
    [(_who, text)] = h.chan.sent
    assert text.startswith("G1 done (it reached its token cap)")
    await killall(h)


async def test_a_member_mid_command_stops_only_after_the_command(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang",
                                      extra=["--no-pr", "--tool-sleep", "3"])  # fmt: skip
    await start(engine, agents=1)
    async with looping(h.loop):
        await wait(running(db, 1), "the member working")
        m = members(db)[0]
        await wait(lambda: (h.tmp(m.code) / "tool-start").exists(), "its long command")
        await engine.set_allowed(False, by="owner", via="text")
        await asyncio.sleep(1.0)
        assert h.run(m.code).status == "running"  # mid-command: not stopped
        assert not (h.tmp(m.code) / "tool-end").exists()
        await wait(lambda: h.run(m.code).status == "waiting", "parked after the command", 20)
        assert (h.tmp(m.code) / "tool-end").exists()
        await engine.cancel("G1")
    await killall(h)


async def test_a_swarm_asked_for_while_off_is_queued_and_starts_when_on(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, planner = swarm_world(tmp_path, db, scenario="hang")
    kv_set(db, switch.ALLOWED_KEY, False)
    res = await engine.start("explore Y", "owner", agents=2)
    assert isinstance(res, SwarmStarted) and res.code == "G1"
    assert res.text.startswith("G1 is queued; swarm research is off (2 agents · independent")
    async with looping(h.loop):
        await asyncio.sleep(1.0)
        assert swarm(db).state == "pending" and planner.asked == [] and members(db) == []
        on = await engine.set_allowed(True, by="owner", via="dashboard")
        assert on.text == "Swarm research is on. Starting G1." and on.swarms == ["G1"]
        await wait(running(db, 2), "the queued swarm's members working")
        assert len(planner.asked) == 1
        await engine.cancel("G1")
    await killall(h)


async def test_stop_at_passing_while_off_concludes_when_on(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang")
    await start(engine, agents=1, until=utcnow() + timedelta(hours=1))
    async with looping(h.loop):
        await wait(running(db, 1), "the member working")
        await engine.set_allowed(False, by="owner", via="text")
        await wait(parked_all(h, db, 1), "the member parked")
        db.execute("UPDATE swarms SET stop_at = ? WHERE code = 'G1'",
                   (iso(utcnow() - timedelta(seconds=1)),))  # fmt: skip
        await asyncio.sleep(1.0)  # ticks pass its end while it is off
        assert swarm(db).state == "paused"  # wall clock kept counting; concluding waits
        await engine.set_allowed(True, by="owner", via="text")
        await wait(ended(db), "the swarm concluded at its end time")
    s = swarm(db)
    assert s.state == "done" and s.stop_reason == "until"
    await killall(h)


async def test_a_restart_keeps_the_switch_and_the_paused_swarm(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, planner = swarm_world(tmp_path, db, scenario="hang_then_ok")
    await start(engine, agents=2)
    async with looping(h.loop):  # the daemon stops when the block ends
        await wait(running(db, 2), "both members working")
        await engine.set_allowed(False, by="owner", via="text")
        await wait(parked_all(h, db, 2), "both members parked")
    sessions = {m.code: len(h.argv_log(m.code)) for m in members(db)}
    loop2 = Loop(db, {}, LoopConfig(tick_s=0.05, stuck_after_s=120), SlotPool(6, 1))
    engine2 = SwarmEngine(db, cfg=engine.cfg, runner=lambda: h.runner,
                          channel=h.chan,  # pyright: ignore[reportArgumentType]
                          planner=planner, create_task=loop2.create_task,
                          cancel_task=loop2.cancel, wake_task=loop2.wake,
                          tick_s=0.2)  # fmt: skip
    h.runner._create_task = loop2.create_task  # pyright: ignore[reportPrivateUsage]
    h.runner._cancel_task = loop2.cancel  # pyright: ignore[reportPrivateUsage]
    attach(h, engine2, loop2)
    # off for two days: the parked members' wait isn't usage-limit waiting (24 h fails a run)
    db.execute("UPDATE runs SET waiting_since = ? WHERE swarm_id = 'G1'",
               (iso(utcnow() - timedelta(days=2)),))  # fmt: skip
    async with looping(loop2):
        await asyncio.sleep(1.5)
        assert kv_get(db, switch.ALLOWED_KEY) is False
        assert (swarm(db).state, swarm(db).pause_reason) == ("paused", "switch_off")
        assert all(m.status == "waiting" for m in members(db))
        assert {m.code: len(h.argv_log(m.code)) for m in members(db)} == sessions
        await engine2.set_allowed(True, by="owner", via="text")
        await wait(lambda: all(m.status == "done" for m in members(db)[:2]), "resumed")
        for m in members(db)[:2]:
            assert "--resume" in h.argv_log(m.code)[-1]["argv"]
            assert m.wait_seconds < 60
        await engine2.cancel("G1")
    await killall(h)


async def test_a_swarm_paused_for_both_reasons_resumes_when_both_clear(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    _h, engine, _planner = swarm_world(tmp_path, db)
    code = await start(engine, "explore Y", agents=1)
    swarms_store.set_state(db, code, "paused", pause_reason="usage_reset")
    plan = kv_get(db, PLAN_KV + code)
    plan["wake"] = iso(utcnow() + timedelta(hours=2))
    kv_set(db, PLAN_KV + code, plan)
    await engine.set_allowed(False, by="owner", via="text")
    assert swarm(db, code).pause_reason == "switch_off"
    await engine.tick(code)
    assert swarm(db, code).pause_reason == "switch_off"
    on = await engine.set_allowed(True, by="owner", via="text")
    assert on.text == "Swarm research is on."  # still parked for the reset: not resumed
    assert (swarm(db, code).state, swarm(db, code).pause_reason) == ("paused", "usage_reset")
    plan = kv_get(db, PLAN_KV + code)
    plan["wake"] = iso(utcnow() - timedelta(seconds=1))
    kv_set(db, PLAN_KV + code, plan)
    await engine.tick(code)
    assert swarm(db, code).state != "paused"
    assert audits(db, "swarm.resumed") == [{"swarm": code}]


async def test_a_usage_limit_while_off_keeps_the_switch_as_the_reason(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    _h, engine, _planner = swarm_world(tmp_path, db)
    code = await start(engine, "explore Y", agents=1)
    swarms_store.set_state(db, code, "running")
    await engine.set_allowed(False, by="owner", via="text")
    member = runs_store.create(db, repo="research", ask="explore", principal="owner",
                               session_id="m", max_seconds=600, swarm_id=code,
                               role="explorer")  # fmt: skip
    engine.on_member_limit(member, utcnow() + timedelta(hours=1))
    assert swarm(db, code).pause_reason == "switch_off"
    assert kv_get(db, PLAN_KV + code)["wake"] is not None


async def test_off_then_on_quickly_never_starts_a_member_twice(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine, _planner = swarm_world(tmp_path, db, scenario="hang")
    await start(engine, agents=2)
    async with looping(h.loop):
        await wait(running(db, 2), "both members working")
        await engine.set_allowed(False, by="owner", via="text")
        await asyncio.sleep(0.3)  # some may be stopping now
        await engine.set_allowed(True, by="owner", via="text")
        await asyncio.sleep(1.5)
        await wait(running(db, 2), "both working again")
        assert len(members(db)) == 2  # no member was added
        for m in members(db):
            assert len(h.argv_log(m.code)) <= 2  # its one session, or that one resumed
        working = h.runner._working  # pyright: ignore[reportPrivateUsage]
        assert sorted(working) == sorted(m.code for m in members(db))
        await engine.cancel("G1")
    await killall(h)


async def test_the_kill_switch_still_wins(tmp_path: Path, db: sqlite3.Connection) -> None:
    _h, engine, _planner = swarm_world(tmp_path, db)
    killswitch.engage(db, actor="owner")
    await engine.set_allowed(True, by="owner", via="text")
    refused = await engine.start("explore Y", "owner")
    assert not isinstance(refused, SwarmStarted) and "paused" in refused.reason
