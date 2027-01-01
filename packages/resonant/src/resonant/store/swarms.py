"""Research swarms (migration 042, PER-385). Plain functions over a connection.

A swarm is one piece of research worked on by several runs (its members: ``runs.swarm_id``):
who asked, the goal, how its runs are arranged (``arch``), its limits, what it has used so far,
and a message board its members post to (``swarm_posts``). This module owns the rows only;
budget enforcement, board rules and the engine live elsewhere. Callers own transactions; every
function here is one statement or joins the caller's.

Codes (``G1``, ``G2`` ...) come from an AUTOINCREMENT key like run codes (``R<n>``) and are
never reused. ``G`` is not an approval-code letter (``gate.codes.CODE_LETTERS``), so a swarm
code never passes for one. Swarms are never deleted: a cancelled one keeps its rows.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from resonant.store import runs
from resonant.store.db import atomic, iso, now_iso

Arch = Literal["lead", "board", "independent", "tournament"]
State = Literal["pending", "running", "paused", "concluding", "done", "cancelled", "failed"]
PauseReason = Literal["switch_off", "usage_reset"]
PostKind = Literal["exploring", "building", "result", "critique", "proposal", "assumption", "spend"]

ACTIVE: tuple[State, ...] = ("pending", "running", "paused", "concluding")
ENDED: tuple[State, ...] = ("done", "cancelled", "failed")

POSTS_LIMIT = 200  # ``posts``' default page


@dataclass(frozen=True)
class Swarm:
    code: str
    principal: str  # who asked
    goal: str
    arch: Arch
    state: State
    pause_reason: PauseReason | None
    max_agents: int
    max_seconds: int | None
    stop_at: datetime | None  # UTC
    max_tokens: int | None
    max_usd: float | None
    tokens_used: int
    usd_used: float
    active_seconds: float
    explorer_model: str | None
    lead_model: str | None
    score_cmd: str | None  # tournament only
    slug: str  # the swarm's folder in the research repo
    channel_ref: dict[str, Any] | None
    task_id: str | None
    stop_reason: str | None
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    updated_at: datetime

    @property
    def active(self) -> bool:
        return self.state in ACTIVE


@dataclass(frozen=True)
class Post:
    id: int
    swarm_code: str
    run_code: str  # the author
    kind: PostKind
    body: str
    reply_to: int | None
    created_at: datetime


def _dt(v: str | None) -> datetime | None:
    return None if v is None else datetime.fromisoformat(v)


def _ref(raw: str | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        value: Any = json.loads(raw)
    except ValueError:
        return None
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def _row(r: sqlite3.Row) -> Swarm:
    created, updated = _dt(r["created_at"]), _dt(r["updated_at"])
    assert created is not None and updated is not None
    return Swarm(
        code=r["code"],
        principal=r["principal"],
        goal=r["goal"],
        arch=r["arch"],
        state=r["state"],
        pause_reason=r["pause_reason"],
        max_agents=r["max_agents"],
        max_seconds=r["max_seconds"],
        stop_at=_dt(r["stop_at"]),
        max_tokens=r["max_tokens"],
        max_usd=r["max_usd"],
        tokens_used=r["tokens_used"],
        usd_used=r["usd_used"],
        active_seconds=r["active_seconds"],
        explorer_model=r["explorer_model"],
        lead_model=r["lead_model"],
        score_cmd=r["score_cmd"],
        slug=r["slug"],
        channel_ref=_ref(r["channel_ref"]),
        task_id=r["task_id"],
        stop_reason=r["stop_reason"],
        created_at=created,
        started_at=_dt(r["started_at"]),
        ended_at=_dt(r["ended_at"]),
        updated_at=updated,
    )


def _post(r: sqlite3.Row) -> Post:
    created = _dt(r["created_at"])
    assert created is not None
    return Post(
        id=r["id"],
        swarm_code=r["swarm_code"],
        run_code=r["run_code"],
        kind=r["kind"],
        body=r["body"],
        reply_to=r["reply_to"],
        created_at=created,
    )


def create(
    conn: sqlite3.Connection,
    *,
    principal: str,
    goal: str,
    arch: Arch,
    max_agents: int,
    slug: str,
    max_seconds: int | None = None,
    stop_at: datetime | None = None,
    max_tokens: int | None = None,
    max_usd: float | None = None,
    explorer_model: str | None = None,
    lead_model: str | None = None,
    score_cmd: str | None = None,
    channel_ref: Mapping[str, Any] | None = None,
    task_id: str | None = None,
) -> Swarm:
    """Insert a pending swarm and give it the next code. Never reuses a code. ``stop_at`` is
    stored in UTC (turning the owner's local time into one is the caller's job)."""
    ts = now_iso()
    with atomic(conn):
        row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'swarms'").fetchone()
        seq = (0 if row is None else int(row["seq"])) + 1
        conn.execute(
            "INSERT INTO swarms (seq, code, principal, goal, arch, max_agents, max_seconds,"
            " stop_at, max_tokens, max_usd, explorer_model, lead_model, score_cmd, slug,"
            " channel_ref, task_id, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                seq, f"G{seq}", principal, goal, arch, max_agents, max_seconds,
                None if stop_at is None else iso(stop_at), max_tokens, max_usd,
                explorer_model, lead_model, score_cmd, slug,
                None if channel_ref is None else json.dumps(dict(channel_ref)), task_id, ts, ts,
            ),
        )  # fmt: skip
    swarm = get(conn, f"G{seq}")
    assert swarm is not None
    return swarm


def get(conn: sqlite3.Connection, code: str) -> Swarm | None:
    r = conn.execute("SELECT * FROM swarms WHERE code = ?", (code.upper(),)).fetchone()
    return None if r is None else _row(r)


def list_active(conn: sqlite3.Connection) -> list[Swarm]:
    """Swarms not ended (pending, running, paused or concluding), oldest first."""
    rows = conn.execute(
        "SELECT * FROM swarms WHERE state IN ('pending', 'running', 'paused', 'concluding')"
        " ORDER BY seq"
    ).fetchall()
    return [_row(r) for r in rows]


def members(conn: sqlite3.Connection, code: str) -> list[runs.Run]:
    """The swarm's runs, oldest first."""
    return runs.in_swarm(conn, code.upper())


def set_state(
    conn: sqlite3.Connection,
    code: str,
    state: State,
    *,
    pause_reason: PauseReason | None = None,
    stop_reason: str | None = None,
) -> bool:
    """Move a swarm to ``state``. ``pause_reason`` is kept only while paused (and required
    there); the first ``running`` sets ``started_at``; an ended state sets ``ended_at`` and
    ``stop_reason``. An ended swarm never moves again: False then, or for an unknown code.
    Which moves the engine makes is the engine's business; this only refuses leaving an end."""
    if (state == "paused") != (pause_reason is not None):
        raise ValueError("pause_reason goes with paused, and only with paused")
    ts = now_iso()
    sql = (
        "UPDATE swarms SET state = ?, pause_reason = ?, updated_at = ?,"
        " started_at = CASE WHEN ? = 'running' THEN COALESCE(started_at, ?) ELSE started_at END,"
        " ended_at = CASE WHEN ? IN ('done', 'cancelled', 'failed') THEN ? ELSE ended_at END,"
        " stop_reason = COALESCE(?, stop_reason)"
        " WHERE code = ? AND state NOT IN ('done', 'cancelled', 'failed')"
    )
    params = (state, pause_reason, ts, state, ts, state, ts, stop_reason, code.upper())
    return conn.execute(sql, params).rowcount == 1


def set_task(conn: sqlite3.Connection, code: str, task_id: str) -> None:
    """PER-390: the swarm's own loop task (the engine's), once it exists."""
    conn.execute(
        "UPDATE swarms SET task_id = ?, updated_at = ? WHERE code = ?",
        (task_id, now_iso(), code.upper()),
    )


def add_usage(
    conn: sqlite3.Connection, code: str, tokens: int, usd: float, *, seconds: float = 0.0
) -> Swarm | None:
    """Add to what the swarm has used, in one statement (concurrent callers never lose an
    increment), and return the swarm as it now stands (None: no such swarm). ``seconds`` adds
    to ``active_seconds``."""
    r = conn.execute(
        "UPDATE swarms SET tokens_used = tokens_used + ?, usd_used = usd_used + ?,"
        " active_seconds = active_seconds + ?, updated_at = ? WHERE code = ? RETURNING *",
        (tokens, usd, seconds, now_iso(), code.upper()),
    ).fetchone()
    return None if r is None else _row(r)


def add_post(
    conn: sqlite3.Connection,
    code: str,
    run_code: str,
    kind: PostKind,
    body: str,
    *,
    reply_to: int | None = None,
) -> Post:
    """Post to the swarm's board as ``run_code``. Who may post what is the board's rule, not
    the store's."""
    r = conn.execute(
        "INSERT INTO swarm_posts (swarm_code, run_code, kind, body, reply_to, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?) RETURNING *",
        (code.upper(), run_code.upper(), kind, body, reply_to, now_iso()),
    ).fetchone()
    return _post(r)


def posts(
    conn: sqlite3.Connection,
    code: str,
    after_id: int | None = None,
    kinds: Collection[PostKind] | None = None,
    limit: int = POSTS_LIMIT,
) -> list[Post]:
    """The swarm's posts in id order: only those after ``after_id`` when given (a reader's
    cursor), only of ``kinds`` when given, at most ``limit``."""
    sql = "SELECT * FROM swarm_posts WHERE swarm_code = ?"
    params: list[Any] = [code.upper()]
    if after_id is not None:
        sql += " AND id > ?"
        params.append(after_id)
    if kinds is not None:
        sql += " AND kind IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(list(kinds)))
    if limit < 0:
        raise ValueError("limit must be 0 or more")
    sql += " ORDER BY id LIMIT ?"
    params.append(limit)
    return [_post(r) for r in conn.execute(sql, params)]


def latest_posts(conn: sqlite3.Connection, code: str, n: int) -> list[Post]:
    """PER-391: the swarm's last ``n`` posts, oldest of them first (the dashboard's)."""
    rows = conn.execute(
        "SELECT * FROM swarm_posts WHERE swarm_code = ? ORDER BY id DESC LIMIT ?",
        (code.upper(), max(0, n)),
    ).fetchall()
    return [_post(r) for r in reversed(rows)]


def get_post(conn: sqlite3.Connection, code: str, post_id: int) -> Post | None:
    """Post ``post_id`` if it is on swarm ``code``'s board (PER-388: a reply never points at
    another swarm's post)."""
    r = conn.execute(
        "SELECT * FROM swarm_posts WHERE id = ? AND swarm_code = ?", (post_id, code.upper())
    ).fetchone()
    return None if r is None else _post(r)


def post_count(
    conn: sqlite3.Connection, code: str, run_code: str, *, since: datetime | None = None
) -> int:
    """How many posts ``run_code`` made to the swarm's board (only since ``since`` when
    given: PER-388's hourly limit)."""
    sql = "SELECT COUNT(*) AS n FROM swarm_posts WHERE swarm_code = ? AND run_code = ?"
    params: list[Any] = [code.upper(), run_code.upper()]
    if since is not None:
        sql += " AND created_at > ?"
        params.append(iso(since))
    return int(conn.execute(sql, params).fetchone()["n"])
