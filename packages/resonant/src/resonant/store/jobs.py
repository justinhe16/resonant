"""Registered jobs (migration 032, PER-298): cron plus a prompt, one worker run per firing.
PER-299 (migration 034) adds watchers: ``kind = 'watch'``, a Slack channel (``watch_channel``)
and a filter (``filter_json``) in place of a schedule (``schedule`` is ``''``); each matching
message starts one run (``resonant/channel_watchers.py``). ``watchers(conn, channel)`` lists
the active ones of a channel; ``generation()`` moves on every create and state change in this
process, so an in-memory index knows when to reload.

A job is one ``registered_jobs`` row. ``create`` gives it the next ``J<n>``; ``get`` takes
``J3`` or ``3``; ``live`` lists the active and paused ones (never ``deleted``). ``claim_due``
moves ``last_due`` with compare-and-set, so a due time is claimed (and starts a run) at most
once. ``started``/``refused`` record what a firing did. ``save_note`` is the write side of
``resonant job-note``: ``note`` replaces the job's memory (at most ``MEMORY_MAX`` bytes),
``seen`` keys are appended (deduped, the newest ``SEEN_MAX`` kept).

The run-to-job link (which job a run belongs to, and where its end text goes) is kept in kv
(``run_link``/``link_run``), written by ``ClaudeRunner.start_run`` before the run's task
exists, so the session's first prompt and its ``job-note`` calls always find it.

Every function commits on its own (``atomic``), so callers may also wrap them.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from resonant.store.db import atomic, iso, kv_get, kv_set

Kind = Literal["schedule", "watch"]
State = Literal["active", "paused", "deleted"]
MEMORY_MAX = 4096  # bytes of the job's note (UTF-8)
SEEN_MAX = 200  # seen keys kept (the newest)
SEEN_KEY_MAX = 200  # characters per seen key
NAME_MAX = 60
PROMPT_MAX = 2000
ERROR_MAX = 200
_ID = re.compile(r"^\s*[Jj]?(\d{1,9})\s*$")
_LINK = "run.job:"  # kv key prefix: run code -> {"job": "J3", "room": key | None}
_TAG = re.compile(r"^<@[UW][A-Z0-9]{1,31}>$")  # a Slack mention (PER-370's ``notify``)


@dataclass(frozen=True)
class Job:
    id: str
    kind: Kind
    name: str
    schedule: str
    tz: str
    prompt: str
    repo: str | None
    output: str  # thread | dm | room:<key>
    created_by: str
    channel_ref: dict[str, Any] | None
    state: State
    last_due: datetime | None
    last_run_code: str | None
    last_run_at: datetime | None
    last_error: str | None
    memory: str | None
    seen: tuple[str, ...]
    created_at: datetime
    updated_at: datetime
    watch_channel: str | None = None  # PER-299: a watcher's Slack channel id
    watch_filter: dict[str, Any] | None = None  # PER-299: a watcher's filter (filter_json)

    @property
    def room(self) -> str | None:
        """The room key of a ``room:<key>`` output, else None."""
        if not self.output.startswith("room:"):
            return None
        return self.output.partition(":")[2] or None


def _dt(v: str | None) -> datetime | None:
    return None if v is None else datetime.fromisoformat(v)


def _row(r: sqlite3.Row) -> Job:
    ref: object = json.loads(r["channel_ref"]) if r["channel_ref"] else None
    memory: object = json.loads(r["memory_json"]) if r["memory_json"] else None
    note = cast(dict[str, Any], memory).get("note") if isinstance(memory, dict) else None
    seen: object = json.loads(r["seen_json"]) if r["seen_json"] else []
    keys = tuple(str(k) for k in cast(list[Any], seen)) if isinstance(seen, list) else ()
    flt: object = json.loads(r["filter_json"]) if r["filter_json"] else None
    created = _dt(r["created_at"])
    updated = _dt(r["updated_at"])
    assert created is not None and updated is not None
    return Job(
        id=r["id"],
        kind=r["kind"],
        name=r["name"],
        schedule=r["schedule"],
        tz=r["tz"],
        prompt=r["prompt"],
        repo=r["repo"],
        output=r["output"],
        created_by=r["created_by"],
        channel_ref=cast(dict[str, Any], ref) if isinstance(ref, dict) else None,
        state=r["state"],
        last_due=_dt(r["last_due"]),
        last_run_code=r["last_run_code"],
        last_run_at=_dt(r["last_run_at"]),
        last_error=r["last_error"],
        memory=note if isinstance(note, str) else None,
        seen=keys,
        created_at=created,
        updated_at=updated,
        watch_channel=r["watch_channel"],
        watch_filter=cast(dict[str, Any], flt) if isinstance(flt, dict) else None,
    )


_generation = 0


def generation() -> int:
    """Moves on every ``create`` and ``set_state`` in this process (``WatchIndex`` reloads)."""
    return _generation


def _bump() -> None:
    global _generation
    _generation += 1


def parse_id(text: object) -> str | None:
    """``J3`` for ``"J3"``, ``"j3"`` or ``"3"``; None if it isn't a job id."""
    if not isinstance(text, str):
        return None
    m = _ID.match(text)
    return f"J{int(m.group(1))}" if m else None


def create(
    conn: sqlite3.Connection,
    *,
    name: str,
    schedule: str,
    tz: str,
    prompt: str,
    repo: str | None,
    output: str,
    created_by: str,
    channel_ref: dict[str, Any] | None,
    now: datetime,
    kind: Kind = "schedule",
    watch_channel: str | None = None,
    watch_filter: dict[str, Any] | None = None,
) -> Job:
    """A new active job. ``last_due`` starts at ``now``: only due times after it fire. A
    watcher (``kind="watch"``) has ``watch_channel`` and ``filter`` and an empty schedule."""
    if (kind == "watch") != (watch_channel is not None):
        raise ValueError("a watcher, and only a watcher, has a watch_channel")
    with atomic(conn):
        cur = conn.execute(
            "INSERT INTO registered_jobs (id, kind, name, schedule, tz, prompt, repo, output,"
            " created_by, channel_ref, state, last_due, created_at, updated_at, watch_channel,"
            " filter_json)"
            " VALUES ('', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)",
            (
                kind,
                name,
                schedule,
                tz,
                prompt,
                repo,
                output,
                created_by,
                None if channel_ref is None else json.dumps(channel_ref),
                iso(now),
                iso(now),
                iso(now),
                watch_channel,
                None if watch_filter is None else json.dumps(watch_filter),
            ),
        )
        n = cur.lastrowid
        conn.execute("UPDATE registered_jobs SET id = ? WHERE n = ?", (f"J{n}", n))
    _bump()
    job = get(conn, f"J{n}")
    assert job is not None
    return job


def get(conn: sqlite3.Connection, job_id: str) -> Job | None:
    """The job ``J3`` (or ``3``), deleted ones included; None if there is none."""
    jid = parse_id(job_id)
    if jid is None:
        return None
    row = conn.execute("SELECT * FROM registered_jobs WHERE id = ?", (jid,)).fetchone()
    return None if row is None else _row(row)


def live(conn: sqlite3.Connection, kind: Kind | None = None) -> list[Job]:
    """Active and paused jobs, oldest first."""
    sql = "SELECT * FROM registered_jobs WHERE state != 'deleted'"
    params: tuple[Any, ...] = ()
    if kind is not None:
        sql += " AND kind = ?"
        params = (kind,)
    return [_row(r) for r in conn.execute(sql + " ORDER BY n", params).fetchall()]


def active(conn: sqlite3.Connection, kind: Kind = "schedule") -> list[Job]:
    rows = conn.execute(
        "SELECT * FROM registered_jobs WHERE state = 'active' AND kind = ? ORDER BY n", (kind,)
    ).fetchall()
    return [_row(r) for r in rows]


def watchers(conn: sqlite3.Connection, channel: str | None = None) -> list[Job]:
    """Active watchers (of ``channel`` when given), oldest first."""
    sql = "SELECT * FROM registered_jobs WHERE kind = 'watch' AND state = 'active'"
    params: tuple[Any, ...] = ()
    if channel is not None:
        sql += " AND watch_channel = ?"
        params = (channel,)
    return [_row(r) for r in conn.execute(sql + " ORDER BY n", params).fetchall()]


def count_live(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM registered_jobs WHERE state != 'deleted'").fetchone()
    return int(row[0])


def set_state(
    conn: sqlite3.Connection,
    job_id: str,
    state: State,
    now: datetime,
    *,
    expect: tuple[State, ...],
    error: str | None = None,
) -> bool:
    """Move a job to ``state`` if it is in one of ``expect``. Resuming moves ``last_due`` to
    ``now``, so nothing due while paused is caught up."""
    placeholders = ",".join("?" for _ in expect)
    sets = "state = ?, updated_at = ?"
    params: list[Any] = [state, iso(now)]
    if state == "active":
        sets += ", last_due = ?"
        params.append(iso(now))
    if error is not None:
        sets += ", last_error = ?"
        params.append(error[:ERROR_MAX])
    with atomic(conn):
        cur = conn.execute(
            f"UPDATE registered_jobs SET {sets} WHERE id = ? AND state IN ({placeholders})",  # noqa: S608 - placeholders only
            (*params, job_id, *expect),
        )
    _bump()
    return cur.rowcount == 1


def claim_due(conn: sqlite3.Connection, job: Job, due: datetime, now: datetime) -> bool:
    """Move ``last_due`` from what ``job`` read to ``due`` (compare-and-set). False: another
    tick moved it first, or the job is no longer active."""
    with atomic(conn):
        cur = conn.execute(
            "UPDATE registered_jobs SET last_due = ?, updated_at = ?"
            " WHERE id = ? AND state = 'active' AND last_due IS ?",
            (iso(due), iso(now), job.id, None if job.last_due is None else iso(job.last_due)),
        )
    return cur.rowcount == 1


def started(conn: sqlite3.Connection, job_id: str, run_code: str, now: datetime) -> None:
    with atomic(conn):
        conn.execute(
            "UPDATE registered_jobs SET last_run_code = ?, last_run_at = ?, last_error = NULL,"
            " updated_at = ? WHERE id = ?",
            (run_code, iso(now), iso(now), job_id),
        )


def refused(conn: sqlite3.Connection, job_id: str, why: str, now: datetime) -> None:
    with atomic(conn):
        conn.execute(
            "UPDATE registered_jobs SET last_error = ?, updated_at = ? WHERE id = ?",
            (" ".join(why.split())[:ERROR_MAX], iso(now), job_id),
        )


class NoteTooBig(ValueError):
    """A ``job-note`` note over ``MEMORY_MAX`` bytes."""


def save_note(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    note: str | None,
    seen: tuple[str, ...],
    now: datetime,
) -> Job | None:
    """``resonant job-note``: ``note`` (when given) replaces the memory; ``seen`` keys are
    appended (deduped, newest ``SEEN_MAX`` kept, each clipped to ``SEEN_KEY_MAX``). None when
    the job is gone or deleted. Raises :class:`NoteTooBig`."""
    if note is not None and len(note.encode()) > MEMORY_MAX:
        raise NoteTooBig(f"the note is {len(note.encode())} bytes, at most {MEMORY_MAX}")
    with atomic(conn):
        job = get(conn, job_id)
        if job is None or job.state == "deleted":
            return None
        keys = list(job.seen)
        for raw in seen:
            key = " ".join(raw.split())[:SEEN_KEY_MAX]
            if not key:
                continue
            if key in keys:
                keys.remove(key)
            keys.append(key)
        keys = keys[-SEEN_MAX:]
        memory = job.memory if note is None else note
        conn.execute(
            "UPDATE registered_jobs SET memory_json = ?, seen_json = ?, updated_at = ?"
            " WHERE id = ?",
            (
                None if memory is None else json.dumps({"note": memory, "at": iso(now)}),
                json.dumps(keys) if keys else None,
                iso(now),
                job.id,
            ),
        )
    return get(conn, job_id)


# --- run <-> job (kv) ---------------------------------------------------------------------


@dataclass(frozen=True)
class RunLink:
    """``tainted`` (PER-299): the run was started by outside text (a watched message), so
    its gated steps always ask (``tainted_run``). ``notify`` (PER-370): the ``<@U…>`` tags
    an on-call watcher's run puts on its end text."""

    job: str
    room: str | None = None
    tainted: bool = False
    notify: tuple[str, ...] = ()


def link_run(conn: sqlite3.Connection, run_code: str, link: RunLink) -> None:
    value: dict[str, Any] = {"job": link.job, "room": link.room}
    if link.tainted:
        value["tainted"] = True
    if link.notify:
        value["notify"] = list(link.notify)
    with atomic(conn):
        kv_set(conn, _LINK + run_code, value)


def run_link(conn: sqlite3.Connection, run_code: str) -> RunLink | None:
    """Which job ``run_code`` was started for (and its room), or None for any other run."""
    value: object = kv_get(conn, _LINK + run_code)
    if not isinstance(value, dict):
        return None
    d = cast(dict[str, Any], value)
    job, room = d.get("job"), d.get("room")
    if not isinstance(job, str):
        return None
    tags: object = d.get("notify")
    notify = tuple(t for t in cast(list[object], tags) if isinstance(t, str) and _TAG.match(t)) if (
        isinstance(tags, list)) else ()  # fmt: skip
    return RunLink(job, room if isinstance(room, str) and room else None,
                   d.get("tainted") is True, notify)  # fmt: skip


def tainted_run(conn: sqlite3.Connection, run_code: str) -> bool:
    """PER-299: ``run_code`` was started by a watched message (outside text): a trust rule
    never allows its checks without asking, and its ask allows no ``resonant restart``."""
    link = run_link(conn, run_code)
    return link is not None and link.tainted


__all__ = [
    "MEMORY_MAX",
    "NAME_MAX",
    "PROMPT_MAX",
    "SEEN_MAX",
    "Job",
    "Kind",
    "NoteTooBig",
    "RunLink",
    "State",
    "active",
    "claim_due",
    "count_live",
    "create",
    "generation",
    "get",
    "link_run",
    "live",
    "parse_id",
    "refused",
    "run_link",
    "save_note",
    "set_state",
    "started",
    "tainted_run",
    "watchers",
]
