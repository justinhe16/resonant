"""Research swarms (migration 042, resonant.store.swarms, PER-385)."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from resonant.store import runs, swarms
from resonant.store.db import (
    _migrations,  # pyright: ignore[reportPrivateUsage]
    connect,
    latest_version,
    migrate,
    open_db,
    schema_version,
)


def _swarm(conn: sqlite3.Connection, **kw: Any) -> swarms.Swarm:
    args: dict[str, Any] = {
        "principal": "owner", "goal": "find the fastest parser", "arch": "board",
        "max_agents": 4, "slug": "fastest-parser",
    }  # fmt: skip
    args.update(kw)
    return swarms.create(conn, **args)


def _run(conn: sqlite3.Connection, **kw: Any) -> runs.Run:
    return runs.create(
        conn,
        repo="",
        ask="x",
        principal="owner",
        session_id="s",
        max_seconds=60,
        **kw,
    )


# --- migration ---

# 042's run columns, and those of the migrations after it (043: PER-387's cache tokens)
NEW_COLS = ("swarm_id", "role", "model", "tokens_cache_read", "tokens_cache_write")


def test_migration_042_on_a_fresh_db(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "fresh.db")
    assert schema_version(conn) == latest_version() >= 42
    tables = {
        r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {"swarms", "swarm_posts"} <= tables
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(runs)")]
    at = cols.index("swarm_id")
    assert cols[at : at + 3] == ["swarm_id", "role", "model"]
    indexes = {
        r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    assert {"runs_swarm", "swarm_posts_swarm", "swarms_state"} <= indexes
    conn.close()


def test_migration_042_over_a_populated_041_keeps_runs(tmp_path: Path) -> None:
    path = tmp_path / "v41.db"
    conn = connect(path)
    assert migrate(conn, [m for m in _migrations() if m[0] <= 41]) == 41
    for ask in ("one", "two", "three"):
        runs.create(conn, repo="", ask=ask, principal="owner", session_id="s", max_seconds=60)
    runs.update(conn, "R1", status="ready", pr_number=4, branch="resonant/r1-x", summary="ok")
    assert runs.finish(conn, "R2", "failed", failure="boom")
    before = [dict(r) for r in conn.execute("SELECT * FROM runs ORDER BY seq")]
    old_runs = runs.recent(conn)
    conn.close()

    conn = open_db(path)  # applies 042 (and the migrations after it)
    assert schema_version(conn) == latest_version()
    after = [dict(r) for r in conn.execute("SELECT * FROM runs ORDER BY seq")]
    assert [{k: v for k, v in r.items() if k not in NEW_COLS} for r in after] == before
    assert all(r["swarm_id"] is None and r["role"] is None and r["model"] is None for r in after)
    assert runs.recent(conn) == old_runs  # the new fields default to None: same Runs
    one = runs.get(conn, "R1")
    assert one is not None and one.status == "ready" and one.pr_number == 4
    assert (one.swarm_id, one.role, one.model) == (None, None, None)
    assert all((r.swarm_id, r.role, r.model) == (None, None, None) for r in runs.active(conn))
    # run codes still come from the runs sequence, swarm codes from their own
    assert _run(conn).code == "R4"
    assert _swarm(conn).code == "G1"
    conn.close()


# --- swarms ---


def test_a_swarm_round_trips_with_members_and_posts(db: sqlite3.Connection) -> None:
    stop = datetime(2027, 1, 2, 9, 30, tzinfo=timezone(timedelta(hours=-8)))
    swarm = _swarm(
        db, arch="tournament", max_agents=8, max_seconds=3600, stop_at=stop, max_tokens=5_000_000,
        max_usd=12.5, explorer_model="sonnet", lead_model="opus", score_cmd="make score",
        channel_ref={"channel": "slack", "thread": "t1"}, task_id="task-1",
    )  # fmt: skip
    assert swarm.code == "G1" and swarm.state == "pending" and swarm.active
    got = swarms.get(db, "g1")  # codes are case-insensitive, like run codes
    assert got is not None and got == swarm
    assert got.principal == "owner" and got.goal == "find the fastest parser"
    assert got.arch == "tournament" and got.max_agents == 8 and got.max_seconds == 3600
    assert got.stop_at is not None and got.stop_at == stop
    assert got.stop_at.utcoffset() == timedelta(0)  # stored in UTC
    assert (got.max_tokens, got.max_usd) == (5_000_000, 12.5)
    assert (got.tokens_used, got.usd_used, got.active_seconds) == (0, 0.0, 0.0)
    assert (got.explorer_model, got.lead_model, got.score_cmd) == ("sonnet", "opus", "make score")
    assert got.slug == "fastest-parser" and got.task_id == "task-1"
    assert got.channel_ref == {"channel": "slack", "thread": "t1"}
    assert got.pause_reason is None and got.stop_reason is None
    assert got.started_at is None and got.ended_at is None
    assert swarms.get(db, "G2") is None

    lead = _run(db, swarm_id="G1", role="lead", model="opus")
    _run(db)  # not a member
    explorer = _run(db, swarm_id="G1", role="explorer", model="sonnet")
    assert [(r.code, r.role, r.model) for r in swarms.members(db, "G1")] == [
        (lead.code, "lead", "opus"),
        (explorer.code, "explorer", "sonnet"),
    ]
    member = runs.get(db, lead.code)
    assert member is not None and member.swarm_id == "G1"
    assert swarms.members(db, "G9") == []

    p1 = swarms.add_post(db, "G1", lead.code, "proposal", "split by file type")
    p2 = swarms.add_post(db, "G1", explorer.code, "critique", "binary files?", reply_to=p1.id)
    assert swarms.posts(db, "G1") == [p1, p2]
    assert (p2.swarm_code, p2.run_code, p2.kind, p2.body, p2.reply_to) == (
        "G1", explorer.code, "critique", "binary files?", p1.id,
    )  # fmt: skip


def test_codes_count_up_and_are_never_approval_codes(db: sqlite3.Connection) -> None:
    from resonant.gate.codes import CODE_LETTERS, clean_external, new_code
    from resonant.gate.replies import parse_reply

    assert [_swarm(db).code for _ in range(3)] == ["G1", "G2", "G3"]
    assert "G" not in CODE_LETTERS and "R" not in CODE_LETTERS
    assert all(not new_code(set()).startswith("G") for _ in range(300))
    assert parse_reply("yes G3") is None and parse_reply("G3 yes") is None
    assert clean_external("G3 and R7 are running") == "G3 and R7 are running"


def test_the_tables_check_their_values(db: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        _swarm(db, arch="mob")
    swarm = _swarm(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE swarms SET state = 'sleeping' WHERE code = ?", (swarm.code,))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE swarms SET pause_reason = 'bored' WHERE code = ?", (swarm.code,))
    with pytest.raises(sqlite3.IntegrityError):
        _run(db, swarm_id=swarm.code, role="boss")
    with pytest.raises(sqlite3.IntegrityError):
        _run(db, swarm_id="G99")  # no such swarm
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO swarm_posts (swarm_code, run_code, kind, body, created_at)"
            " VALUES (?, 'R1', 'gossip', 'x', 't')",
            (swarm.code,),
        )
    with pytest.raises(sqlite3.IntegrityError):
        swarms.add_post(db, "G99", "R1", "result", "x")
    with pytest.raises(ValueError, match="not run columns"):
        runs.update(db, "R1", swarm=swarm.code)
    run = _run(db)
    assert runs.update(db, run.code, swarm_id=swarm.code, role="verifier", model="haiku")
    assert [r.code for r in swarms.members(db, swarm.code)] == [run.code]


def test_state_transitions(db: sqlite3.Connection) -> None:
    swarm = _swarm(db)
    assert swarms.set_state(db, swarm.code, "running")
    running = swarms.get(db, swarm.code)
    assert running is not None and running.state == "running" and running.started_at is not None
    with pytest.raises(ValueError, match="pause_reason"):
        swarms.set_state(db, swarm.code, "paused")
    with pytest.raises(ValueError, match="pause_reason"):
        swarms.set_state(db, swarm.code, "running", pause_reason="switch_off")
    assert swarms.set_state(db, swarm.code, "paused", pause_reason="usage_reset")
    paused = swarms.get(db, swarm.code)
    assert paused is not None and paused.state == "paused" and paused.pause_reason == "usage_reset"
    assert paused.active and paused.ended_at is None
    assert swarms.set_state(db, swarm.code, "running")
    again = swarms.get(db, swarm.code)
    assert again is not None and again.pause_reason is None
    assert again.started_at == running.started_at  # the first start stays
    assert swarms.set_state(db, swarm.code, "concluding")
    assert swarms.set_state(db, swarm.code, "done", stop_reason="goal met")
    done = swarms.get(db, swarm.code)
    assert done is not None and done.state == "done" and not done.active
    assert done.ended_at is not None and done.stop_reason == "goal met"
    # an ended swarm never moves again, and its rows stay
    assert not swarms.set_state(db, swarm.code, "running")
    assert not swarms.set_state(db, swarm.code, "cancelled")
    assert swarms.get(db, swarm.code) == done
    assert not swarms.set_state(db, "G99", "running")

    other = _swarm(db)
    assert swarms.set_state(db, other.code, "cancelled", stop_reason="owner said stop")
    cancelled = swarms.get(db, other.code)
    assert cancelled is not None and cancelled.state == "cancelled" and cancelled.started_at is None


def test_list_active_leaves_ended_swarms_out(db: sqlite3.Connection) -> None:
    codes = [_swarm(db).code for _ in range(6)]
    swarms.set_state(db, codes[1], "running")
    swarms.set_state(db, codes[2], "paused", pause_reason="switch_off")
    swarms.set_state(db, codes[3], "done")
    swarms.set_state(db, codes[4], "failed", stop_reason="no runs left")
    swarms.set_state(db, codes[5], "concluding")
    assert [s.code for s in swarms.list_active(db)] == [codes[0], codes[1], codes[2], codes[5]]


# --- usage ---


def test_add_usage_adds_and_returns_the_totals(db: sqlite3.Connection) -> None:
    swarm = _swarm(db)
    one = swarms.add_usage(db, swarm.code, 1000, 0.25)
    assert one is not None and (one.tokens_used, one.usd_used, one.active_seconds) == (
        1000,
        0.25,
        0,
    )
    two = swarms.add_usage(db, swarm.code, 500, 0.5, seconds=30.5)
    assert two is not None and (two.tokens_used, two.usd_used, two.active_seconds) == (
        1500,
        0.75,
        30.5,
    )
    assert swarms.get(db, swarm.code) == two
    assert swarms.add_usage(db, "G99", 1, 1.0) is None


def test_add_usage_never_loses_an_increment_under_concurrent_callers(tmp_path: Path) -> None:
    path = tmp_path / "shared.db"
    setup = open_db(path)
    code = _swarm(setup).code
    setup.close()
    workers, each = 4, 100
    start = threading.Barrier(workers)
    errors: list[BaseException] = []

    def add() -> None:
        conn = connect(path)  # each caller its own connection, as separate processes would
        try:
            start.wait()
            for _ in range(each):
                swarms.add_usage(conn, code, 3, 0.5, seconds=1.0)
        except BaseException as e:
            errors.append(e)
        finally:
            conn.close()

    threads = [threading.Thread(target=add) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    conn = connect(path)
    total = swarms.get(conn, code)
    conn.close()
    assert total is not None
    assert total.tokens_used == workers * each * 3
    assert total.usd_used == workers * each * 0.5
    assert total.active_seconds == workers * each * 1.0


def test_two_increments_inside_open_transactions_both_land(tmp_path: Path) -> None:
    """A caller that already holds a transaction and one that doesn't: the second waits for
    the first, then adds to its total rather than overwriting it."""
    path = tmp_path / "shared.db"
    a = open_db(path)
    code = _swarm(a).code
    b = connect(path)
    a.execute("BEGIN IMMEDIATE")
    swarms.add_usage(a, code, 10, 1.0)
    done = threading.Event()

    def second() -> None:
        swarms.add_usage(b, code, 20, 2.0)  # blocks on a's write lock (busy_timeout)
        done.set()

    t = threading.Thread(target=second)
    t.start()
    assert not done.wait(0.2)
    a.execute("COMMIT")
    t.join()
    total = swarms.get(a, code)
    assert total is not None and (total.tokens_used, total.usd_used) == (30, 3.0)
    a.close()
    b.close()


# --- the board ---


def test_posts_page_after_an_id_in_id_order(db: sqlite3.Connection) -> None:
    g1, g2 = _swarm(db).code, _swarm(db).code
    kinds: list[swarms.PostKind] = ["exploring", "result", "spend", "result", "critique"]
    mine = [swarms.add_post(db, g1, f"R{i % 2 + 1}", k, f"post {i}") for i, k in enumerate(kinds)]
    swarms.add_post(db, g2, "R1", "result", "another swarm's")
    assert [p.id for p in mine] == sorted(p.id for p in mine)

    assert swarms.posts(db, g1) == mine
    assert swarms.posts(db, g1, after_id=mine[1].id) == mine[2:]
    assert swarms.posts(db, g1, after_id=mine[-1].id) == []
    assert swarms.posts(db, g1, after_id=0) == mine
    assert swarms.posts(db, g1, kinds=["result"]) == [mine[1], mine[3]]
    assert swarms.posts(db, g1, after_id=mine[1].id, kinds=["result", "critique"]) == [
        mine[3],
        mine[4],
    ]
    assert swarms.posts(db, g1, kinds=[]) == []
    assert swarms.posts(db, g1, limit=2) == mine[:2]
    # paging by the last id seen reads everything once, in order
    seen: list[swarms.Post] = []
    cursor: int | None = None
    while page := swarms.posts(db, g1, after_id=cursor, limit=2):
        seen += page
        cursor = page[-1].id
    assert seen == mine
    assert [p.body for p in swarms.posts(db, g2)] == ["another swarm's"]


def test_post_count_is_per_run_and_per_swarm(db: sqlite3.Connection) -> None:
    g1, g2 = _swarm(db).code, _swarm(db).code
    for _ in range(3):
        swarms.add_post(db, g1, "R1", "exploring", "x")
    swarms.add_post(db, g1, "R2", "result", "y")
    swarms.add_post(db, g2, "R1", "result", "z")
    assert swarms.post_count(db, g1, "R1") == 3
    assert swarms.post_count(db, g1, "r2") == 1
    assert swarms.post_count(db, g2, "R1") == 1
    assert swarms.post_count(db, g1, "R9") == 0


def test_a_post_time_is_utc(db: sqlite3.Connection) -> None:
    post = swarms.add_post(db, _swarm(db).code, "R1", "assumption", "inputs are UTF-8")
    assert post.created_at.tzinfo is not None and post.created_at.utcoffset() == timedelta(0)
    assert abs(post.created_at - datetime.now(UTC)) < timedelta(minutes=1)
