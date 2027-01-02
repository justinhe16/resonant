"""Claude runner runs (migration 006). Plain functions over a connection.

A run is one ask worked on by one Claude session, in a worktree of the repo's checkout or, with
no repo (``repo = ''``), in a scratch dir (migration 009). The row holds
everything a restart needs: the step reached, the session id, the live process's group, leader
and start time (so a reused pid is never signalled), the time already used, and the outcome.
Callers own transactions; every function here is one statement or joins the caller's.

Codes (``R1``, ``R2`` ...) come from an AUTOINCREMENT key and are never reused.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from resonant.store.db import atomic, iso, now_iso

Status = Literal[
    "queued", "running", "waiting", "ready", "merged", "failed", "cancelled", "no_changes", "done"
]
# ``harvest`` is a historical name (the CHECK in migrations 006/009): it is now the step that
# finds the session's PR (or pushed commits) and checks it. ``publish`` is a fork run's ask and
# upstream PR.
Step = Literal["prepare", "session", "harvest", "publish", "reply"]
WaitReason = Literal["usage_reset", "question"]
# PER-385 (migration 042): a run's part in a research swarm (store/swarms.py)
Role = Literal["explorer", "lead", "sublead", "verifier", "synthesis"]

ACTIVE: tuple[Status, ...] = ("queued", "running", "waiting")

# PER-354: a run's follow-up (``start_run``'s ``follow_up``), at most this long, and how deep a
# chain of follow-ups goes: a run a person started is depth 0; a follow-up ask carries its run's
# depth + 1 (``checkpoint.follow_up_depth``) and a run that ask starts or continues gets it. A
# run at FOLLOW_UP_DEPTH_MAX queues no ask when it ends, and start_run refuses a follow-up there.
FOLLOW_UP_MAX = 500
FOLLOW_UP_DEPTH_MAX = 3
FOLLOW_UP_DEPTH_KEY = "follow_up_depth"

_COLUMNS = frozenset(
    {
        "task_id", "status", "step", "branch", "base_branch", "base_sha", "head_sha",
        "sessions", "attempts", "pgid", "leader_pid", "leader_started_at", "session_seconds",
        "wait_seconds", "waiting_since", "cost_usd", "tokens_in", "tokens_out", "exit_code",
        "pr_number", "pr_url", "files_changed", "flagged_paths", "summary", "failure",
        "started_at", "ended_at", "workspace", "checkout", "wait_reason", "last_note",
        "resume_prompt", "remote_url", "max_seconds", "follow_up_depth", "pr_head", "pushed",
        "opened_prs", "swarm_id", "role", "model", "tokens_cache_read", "tokens_cache_write",
    }
)  # fmt: skip


@dataclass(frozen=True)
class OpenedPr:
    """PER-366: a pull request a run with no repo opened: its repo (``owner/name``), number and
    URL (migration 041's ``runs.opened_prs``)."""

    repo: str
    number: int
    url: str
    # the merge commit when a run allowed to merge merged it ("?": GitHub didn't give it), or
    # "auto": auto-merge is on into the default branch (GitHub merges it once checks pass)
    merged: str | None = None

    @property
    def ref(self) -> str:
        """``owner/name#12``."""
        return f"{self.repo}#{self.number}"


def _opened(raw: object) -> tuple[OpenedPr, ...]:
    """``runs.opened_prs`` (a JSON list) read back; anything unreadable is left out."""
    if not isinstance(raw, str):
        return ()
    try:
        items = json.loads(raw)
    except ValueError:
        return ()
    found: list[OpenedPr] = []
    for item in cast(list[object], items) if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        d = cast(dict[str, object], item)
        repo, number, url, merged = d.get("repo"), d.get("number"), d.get("url"), d.get("merged")
        if isinstance(repo, str) and isinstance(number, int) and isinstance(url, str):
            found.append(OpenedPr(repo, number, url, merged if isinstance(merged, str) else None))
    return tuple(found)


@dataclass(frozen=True)
class Run:
    code: str
    task_id: str | None
    principal: str
    repo: str
    ask: str
    status: Status
    step: Step
    branch: str | None
    base_branch: str | None
    base_sha: str | None
    head_sha: str | None
    session_id: str
    sessions: int
    attempts: int
    pgid: int | None
    leader_pid: int | None
    leader_started_at: float | None
    session_seconds: float
    max_seconds: int
    max_budget_usd: float | None
    wait_seconds: float
    waiting_since: datetime | None
    cost_usd: float | None
    tokens_in: int | None
    tokens_out: int | None
    exit_code: int | None
    pr_number: int | None
    pr_url: str | None
    files_changed: int | None
    flagged_paths: tuple[str, ...]
    summary: str | None
    failure: str | None
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    updated_at: datetime
    workspace: str | None = None  # the worktree or scratch dir (migration 009)
    checkout: str | None = None  # the checkout the worktree belongs to
    wait_reason: WaitReason | None = None  # why a waiting run waits (migration 011)
    last_note: str | None = None  # the worker's latest ``resonant note``
    resume_prompt: str | None = None  # what the current turn delivered (resent after a crash)
    remote_url: str | None = None  # the latest session's Remote Control URL (migration 014)
    # PER-294 (migration 030): the thread the run was asked in (the asking task's
    # ``channel_ref``) and who asked (``requested_by``; None: the run's ``principal``). Its
    # questions, trust checks and outcome go to that thread, addressed to the requester.
    channel_ref: dict[str, Any] | None = None
    requested_by: str | None = None
    # PER-354 (migration 038): what to do when the run ends (one brain ask in its current
    # thread, as its current requester) and how deep in a follow-up chain it was started.
    follow_up: str | None = None
    follow_up_depth: int = 0
    # PER-364 (migration 040): a run on an existing PR pushes to that PR's head branch
    # (``pr_head``; None: the run opens its own PR). ``pushed``: the commits it put on top of
    # the PR's head as it started (``base_sha``), once known.
    pr_head: str | None = None
    pushed: int | None = None
    # PER-366 (migration 041): the PRs a run with no repo opened (``scratch_github: write``)
    opened_prs: tuple[OpenedPr, ...] = ()
    # PER-385 (migration 042): the swarm the run belongs to (its ``G<n>`` code), its role there
    # and the model it runs on. None for a run outside a swarm and every run before this.
    swarm_id: str | None = None
    role: Role | None = None
    model: str | None = None
    # PER-387 (migration 043): prompt-cache tokens read and written, beside tokens_in/out
    tokens_cache_read: int | None = None
    tokens_cache_write: int | None = None

    @property
    def on_pr(self) -> bool:
        """A run on an existing pull request (``start_run``'s ``pr``), not one opening its own."""
        return self.pr_head is not None

    @property
    def requester(self) -> str:
        """Who asked for the run: ``requested_by``, else the run's principal (the owner)."""
        return self.requested_by or self.principal

    @property
    def scratch(self) -> bool:
        """A run with no repo: a scratch dir, no GitHub token, no PR."""
        return not self.repo

    @property
    def active(self) -> bool:
        return self.status in ACTIVE

    @property
    def flag_line(self) -> str:
        """``⚠ changes Makefile, package.json`` or an empty string (same form as the
        checks module's)."""
        return f"⚠ changes {', '.join(self.flagged_paths)}" if self.flagged_paths else ""


def _dt(v: str | None) -> datetime | None:
    return None if v is None else datetime.fromisoformat(v)


def _row(r: sqlite3.Row) -> Run:
    created, updated = _dt(r["created_at"]), _dt(r["updated_at"])
    assert created is not None and updated is not None
    flagged = cast(list[str], json.loads(r["flagged_paths"]))
    return Run(
        code=r["code"],
        task_id=r["task_id"],
        principal=r["principal"],
        repo=r["repo"],
        ask=r["ask"],
        status=r["status"],
        step=r["step"],
        branch=r["branch"],
        base_branch=r["base_branch"],
        base_sha=r["base_sha"],
        head_sha=r["head_sha"],
        session_id=r["session_id"],
        sessions=r["sessions"],
        attempts=r["attempts"],
        pgid=r["pgid"],
        leader_pid=r["leader_pid"],
        leader_started_at=r["leader_started_at"],
        session_seconds=r["session_seconds"],
        max_seconds=r["max_seconds"],
        max_budget_usd=r["max_budget_usd"],
        wait_seconds=r["wait_seconds"],
        waiting_since=_dt(r["waiting_since"]),
        cost_usd=r["cost_usd"],
        tokens_in=r["tokens_in"],
        tokens_out=r["tokens_out"],
        exit_code=r["exit_code"],
        pr_number=r["pr_number"],
        pr_url=r["pr_url"],
        files_changed=r["files_changed"],
        flagged_paths=tuple(flagged),
        summary=r["summary"],
        failure=r["failure"],
        created_at=created,
        started_at=_dt(r["started_at"]),
        ended_at=_dt(r["ended_at"]),
        updated_at=updated,
        # no columns before migration 009 (a migration reading runs part way)
        workspace=r["workspace"] if "workspace" in r.keys() else None,  # noqa: SIM118
        checkout=r["checkout"] if "checkout" in r.keys() else None,  # noqa: SIM118
        wait_reason=r["wait_reason"] if "wait_reason" in r.keys() else None,  # noqa: SIM118
        last_note=r["last_note"] if "last_note" in r.keys() else None,  # noqa: SIM118
        resume_prompt=r["resume_prompt"] if "resume_prompt" in r.keys() else None,  # noqa: SIM118
        remote_url=r["remote_url"] if "remote_url" in r.keys() else None,  # noqa: SIM118
        channel_ref=_ref(r["channel_ref"]) if "channel_ref" in r.keys() else None,  # noqa: SIM118
        requested_by=r["requested_by"] if "requested_by" in r.keys() else None,  # noqa: SIM118
        follow_up=r["follow_up"] if "follow_up" in r.keys() else None,  # noqa: SIM118
        follow_up_depth=r["follow_up_depth"] if "follow_up_depth" in r.keys() else 0,  # noqa: SIM118
        pr_head=r["pr_head"] if "pr_head" in r.keys() else None,  # noqa: SIM118
        pushed=r["pushed"] if "pushed" in r.keys() else None,  # noqa: SIM118
        opened_prs=_opened(r["opened_prs"]) if "opened_prs" in r.keys() else (),  # noqa: SIM118
        swarm_id=r["swarm_id"] if "swarm_id" in r.keys() else None,  # noqa: SIM118
        role=r["role"] if "role" in r.keys() else None,  # noqa: SIM118
        model=r["model"] if "model" in r.keys() else None,  # noqa: SIM118
        tokens_cache_read=r["tokens_cache_read"] if "tokens_cache_read" in r.keys() else None,  # noqa: SIM118
        tokens_cache_write=r["tokens_cache_write"] if "tokens_cache_write" in r.keys() else None,  # noqa: SIM118
    )


def _ref(raw: str | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        value: Any = json.loads(raw)
    except ValueError:
        return None
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


@dataclass(frozen=True)
class PrFields:
    """PER-364: the existing PR a run works on, set when it is created."""

    head: str
    number: int
    url: str
    base: str


def create(
    conn: sqlite3.Connection,
    *,
    repo: str,
    ask: str,
    principal: str,
    session_id: str,
    max_seconds: int,
    max_budget_usd: float | None = None,
    channel_ref: Mapping[str, Any] | None = None,
    requested_by: str | None = None,
    follow_up: str | None = None,
    follow_up_depth: int = 0,
    pr: PrFields | None = None,
    swarm_id: str | None = None,
    role: Role | None = None,
    model: str | None = None,
) -> Run:
    """Insert a queued run and give it the next code. Never reuses a code. ``channel_ref``
    and ``requested_by`` (PER-294): the thread it was asked in and who asked. ``follow_up``
    and ``follow_up_depth`` (PER-354): what to do when it ends, and its depth in a chain.
    ``swarm_id``, ``role`` and ``model`` (PER-385): a swarm member's swarm, role and model."""
    ts = now_iso()
    with atomic(conn):
        row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'runs'").fetchone()
        seq = (0 if row is None else int(row["seq"])) + 1
        cols: dict[str, Any] = {
            "seq": seq, "code": f"R{seq}", "principal": principal, "repo": repo, "ask": ask,
            "session_id": session_id, "max_seconds": max_seconds,
            "max_budget_usd": max_budget_usd, "created_at": ts, "updated_at": ts,
        }  # fmt: skip
        # migration 030's columns only when set (a store part way through its migrations)
        if channel_ref is not None:
            cols["channel_ref"] = json.dumps(dict(channel_ref))
        if requested_by is not None:
            cols["requested_by"] = requested_by
        # migration 038's likewise
        if follow_up is not None:
            cols["follow_up"] = follow_up
        if follow_up_depth:
            cols["follow_up_depth"] = follow_up_depth
        if pr is not None:  # migration 040's (PER-364), with the PR's base as the run's
            cols.update(pr_head=pr.head, pr_number=pr.number, pr_url=pr.url, base_branch=pr.base)
        # migration 042's (PER-385) likewise
        for key, value in (("swarm_id", swarm_id), ("role", role), ("model", model)):
            if value is not None:
                cols[key] = value
        names, marks = ", ".join(cols), ", ".join("?" * len(cols))
        conn.execute(
            f"INSERT INTO runs ({names}) VALUES ({marks})",  # noqa: S608 - fixed column names
            tuple(cols.values()),
        )
    run = get(conn, f"R{seq}")
    assert run is not None
    return run


def chain_depth(checkpoint: Mapping[str, Any] | None) -> int:
    """PER-354: the follow-up depth a task's checkpoint carries (0: not a follow-up ask)."""
    depth = None if checkpoint is None else checkpoint.get(FOLLOW_UP_DEPTH_KEY)
    return depth if isinstance(depth, int) and not isinstance(depth, bool) and depth > 0 else 0


FOLLOW_UP_ASK_SHOWN = 80  # the run's ask in the follow-up prompt
FOLLOW_UP_END_SHOWN = 600  # its summary or failure


def _flat(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def follow_up_prompt(run: Run) -> str:
    """PER-354: the follow-up ask's message, code-built: ``R5 (<ask>) ended: <how>. You asked
    yourself to do this when it ended: <follow_up>``. ``how`` is the status, the PR and the
    run's summary or failure (Claude's words: outside data; the ask is tainted)."""
    pr = f" PR #{run.pr_number}{f' {run.pr_url}' if run.pr_url else ''}" if run.pr_number else ""
    how = {
        "ready": f"ready for review,{pr}" if pr else "ready",
        "merged": f"merged,{pr}" if pr else "merged",
        "no_changes": "with no changes",
        "failed": "failed",
        "done": "done",
    }.get(run.status, run.status.replace("_", " "))
    end = run.failure if run.status == "failed" else run.summary
    detail = f" ({_flat(end, FOLLOW_UP_END_SHOWN)})" if end and end.strip() else ""
    return (
        f"{run.code} ({_flat(run.ask, FOLLOW_UP_ASK_SHOWN)}) ended: {how}{detail}. "
        f"You asked yourself to do this when it ended: {run.follow_up or ''}"
    )


def get(conn: sqlite3.Connection, code: str) -> Run | None:
    r = conn.execute("SELECT * FROM runs WHERE code = ?", (code.upper(),)).fetchone()
    return None if r is None else _row(r)


def recent(conn: sqlite3.Connection, limit: int = 20) -> list[Run]:
    """Active runs first, then the most recent."""
    rows = conn.execute(
        "SELECT * FROM runs ORDER BY (status IN ('queued', 'running', 'waiting')) DESC,"
        " seq DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [_row(r) for r in rows]


def codes_by_task(conn: sqlite3.Connection, task_ids: Sequence[str]) -> dict[str, str]:
    """``task id -> run code`` for the runs of these tasks (the newest run of a task that has
    several), for the dashboard's links between a task and its run."""
    if not task_ids:
        return {}
    rows = conn.execute(
        "SELECT task_id, code FROM runs WHERE task_id IN (SELECT value FROM json_each(?))"
        " ORDER BY seq",
        (json.dumps(list(task_ids)),),
    ).fetchall()
    return {r["task_id"]: r["code"] for r in rows}


def active(conn: sqlite3.Connection, repo: str | None = None) -> list[Run]:
    sql = "SELECT * FROM runs WHERE status IN ('queued', 'running', 'waiting')"
    params: list[Any] = []
    if repo is not None:
        sql += " AND repo = ?"
        params.append(repo)
    return [_row(r) for r in conn.execute(sql + " ORDER BY seq", params)]


def ended_since(conn: sqlite3.Connection, status: Status, since: datetime) -> list[Run]:
    """Runs with ``status`` that ended at or after ``since``, oldest first (GH-2's rollup:
    the ``ready`` runs whose PR still waits)."""
    rows = conn.execute(
        "SELECT * FROM runs WHERE status = ? AND ended_at >= ? ORDER BY seq",
        (status, iso(since)),
    ).fetchall()
    return [_row(r) for r in rows]


def live_since(conn: sqlite3.Connection, since: datetime) -> list[Run]:
    """PER-366: runs not ended, or ended at or after ``since`` (the runs that could have pushed
    in a window that starts then), oldest first."""
    rows = conn.execute(
        "SELECT * FROM runs WHERE ended_at IS NULL OR ended_at >= ? ORDER BY seq", (iso(since),)
    ).fetchall()
    return [_row(r) for r in rows]


def in_swarm(conn: sqlite3.Connection, swarm_id: str) -> list[Run]:
    """PER-385: the runs of a swarm (``runs.swarm_id``), oldest first."""
    rows = conn.execute("SELECT * FROM runs WHERE swarm_id = ? ORDER BY seq", (swarm_id,))
    return [_row(r) for r in rows]


def with_process(conn: sqlite3.Connection) -> list[Run]:
    """Runs that have a recorded session process (the startup reaper's input)."""
    return [
        _row(r)
        for r in conn.execute("SELECT * FROM runs WHERE pgid IS NOT NULL OR leader_pid IS NOT NULL")
    ]


def update(conn: sqlite3.Connection, code: str, **fields: Any) -> bool:
    """Set columns (a whitelist) on a run. ``flagged_paths`` takes a sequence of strings and
    datetimes are stored as ISO text."""
    if not fields:
        return False
    bad = set(fields) - _COLUMNS
    if bad:
        raise ValueError(f"not run columns: {sorted(bad)}")
    values: list[Any] = []
    for key, value in fields.items():
        if key == "flagged_paths":
            value = json.dumps(list(value))
        elif key == "opened_prs":  # PER-366: OpenedPr items
            value = json.dumps([
                {"repo": o.repo, "number": o.number, "url": o.url,
                 **({"merged": o.merged} if o.merged else {})}
                for o in value
            ])  # fmt: skip
        elif isinstance(value, datetime):
            value = iso(value)
        values.append(value)
    sets = ", ".join(f"{k} = ?" for k in fields)
    sql = f"UPDATE runs SET {sets}, updated_at = ? WHERE code = ?"  # noqa: S608 - whitelisted
    return conn.execute(sql, [*values, now_iso(), code]).rowcount == 1


def finish(
    conn: sqlite3.Connection,
    code: str,
    status: Status,
    *,
    failure: str | None = None,
    **fields: Any,
) -> bool:
    """End an active run: sets the status, ``ended_at``, clears the process fields. Returns
    False when the run was no longer active (a cancel that came first wins)."""
    if status in ACTIVE:
        raise ValueError("finish() takes an ended status")
    with atomic(conn):
        run = get(conn, code)
        if run is None or not run.active:
            return False
        return update(
            conn,
            code,
            status=status,
            failure=failure,
            ended_at=now_iso(),
            pgid=None,
            leader_pid=None,
            leader_started_at=None,
            wait_reason=None,
            **fields,
        )


def reopen(
    conn: sqlite3.Connection,
    code: str,
    *,
    max_seconds: int,
    resume_prompt: str,
    ended: Collection[Status] = ("failed",),
) -> bool:
    """PER-344: a failed run goes back to ``queued`` at step ``session``, to resume its Claude
    session in the same worktree (``ClaudeRunner.continue_run``; the caller then gives it a
    new task). Its failure and end are cleared, ``max_seconds`` is its new time budget (the
    time used plus a fresh one) and ``resume_prompt`` the first turn's prompt (resent after a
    crash, like any turn's). The code, session id, branch and counters stay. False when the
    run isn't ``failed``: a second continue, or a run that ended otherwise, never reopens it.
    ``ended`` (PER-392): the statuses it may be reopened from (a swarm member's next turn
    also reopens a ``done`` one, ``ClaudeRunner.resume_member``)."""
    sql = (
        "UPDATE runs SET status = 'queued', step = 'session', failure = NULL, ended_at = NULL,"
        " exit_code = NULL, pgid = NULL, leader_pid = NULL, leader_started_at = NULL,"
        " wait_reason = NULL, waiting_since = NULL, max_seconds = ?, resume_prompt = ?,"
        " updated_at = ? WHERE code = ? AND status IN (SELECT value FROM json_each(?))"
    )
    params = (max_seconds, resume_prompt, now_iso(), code, json.dumps(list(ended)))
    return conn.execute(sql, params).rowcount == 1


def move(
    conn: sqlite3.Connection,
    code: str,
    *,
    channel_ref: Mapping[str, Any] | None,
    requested_by: str | None,
) -> bool:
    """PER-351: the run's texts go to a new thread, addressed to a new requester (a continued
    run reports where it was continued). Both move together: a thread is only ever its
    asker's (``thread_of``). ``requested_by`` None: the run's principal."""
    ref = None if channel_ref is None else json.dumps(dict(channel_ref))
    sql = "UPDATE runs SET channel_ref = ?, requested_by = ?, updated_at = ? WHERE code = ?"
    return conn.execute(sql, (ref, requested_by, now_iso(), code)).rowcount == 1


def cancel(conn: sqlite3.Connection, code: str, reason: str) -> bool:
    """queued, running or waiting -> cancelled. False if it wasn't active."""
    return finish(conn, code, "cancelled", failure=reason, step="reply")


def set_process(conn: sqlite3.Connection, code: str, pgid: int, pid: int, started: float) -> None:
    """Record the live session's process."""
    conn.execute(
        "UPDATE runs SET pgid = ?, leader_pid = ?, leader_started_at = ?,"
        " updated_at = ? WHERE code = ?",
        (pgid, pid, started, now_iso(), code),
    )


def mark_session(conn: sqlite3.Connection, code: str) -> None:
    """Claude's first message of a session arrived: it exists, so it can be resumed."""
    conn.execute(
        "UPDATE runs SET sessions = sessions + 1, updated_at = ? WHERE code = ?",
        (now_iso(), code),
    )


def clear_process(conn: sqlite3.Connection, code: str, *, crashed: bool = False) -> None:
    """The session's processes are gone. ``crashed`` counts a daemon crash as an attempt."""
    with atomic(conn):
        update(conn, code, pgid=None, leader_pid=None, leader_started_at=None)
        if crashed:
            conn.execute("UPDATE runs SET attempts = attempts + 1 WHERE code = ?", (code,))


def ended_at_map(conn: sqlite3.Connection) -> dict[str, float]:
    """``code -> epoch seconds`` for runs that ended (the cleanup job's input). Active runs
    are left out and so are never touched."""
    rows = conn.execute(
        "SELECT code, ended_at FROM runs WHERE ended_at IS NOT NULL"
        " AND status NOT IN ('queued', 'running', 'waiting')"
    ).fetchall()
    out: dict[str, float] = {}
    for r in rows:
        ended = _dt(r["ended_at"])
        if ended is not None:
            out[r["code"]] = ended.timestamp()
    return out


def orphans(conn: sqlite3.Connection) -> list[tuple[Run, str, str | None]]:
    """Active runs whose task already ended: ``(run, task status, task error)``. A task fails
    by itself after too many crashes, and then nothing would end its run."""
    rows = conn.execute(
        "SELECT r.*, t.status AS t_status, t.error AS t_error FROM runs r"
        " JOIN tasks t ON t.id = r.task_id"
        " WHERE r.status IN ('queued', 'running', 'waiting')"
        " AND t.status IN ('failed', 'cancelled', 'done')"
    ).fetchall()
    return [(_row(r), r["t_status"], r["t_error"]) for r in rows]


def count_by_status(conn: sqlite3.Connection) -> Mapping[str, int]:
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM runs GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}
