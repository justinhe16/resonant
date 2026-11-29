"""Approvals repository. Plain functions over a sqlite3 connection.

The gate owns the policy (who may approve, binding, codes). This module owns the rows:
- ``resolve`` is one conditional UPDATE, so two resolvers (CLI and daemon, or two replies
  in one poll) can't both win, and nothing changes between check and write.
- ``expire_due`` expires pending approvals past ``expires_at``. Expiry is lazy: the gate
  calls it before every entry point.
- An approval is single use: ``mark_used`` sets ``used_at`` once, in the same transaction
  as the executor's ``started`` row.
- ``wake_resolved`` tells the waiting task, in the resolver's transaction.
- PER-275: an MCP re-pin question (``REPIN_TOOL``) has no task (``task_id`` NULL): ``resolve``
  answers it with no task check, and ``settle`` spends it once decided, either way
  (``repin_rows`` / ``unsettled_repins`` read them for the ``core/mcp`` job).

Orphans (pending approvals of a task that became terminal) are expired by ``store.tasks``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal, cast

from resonant.gate.types import ResolvedApproval, ResolveResult
from resonant.store import tasks as repo
from resonant.store.audit import audit
from resonant.store.db import atomic, iso
from resonant_sdk import Effect, Event, Level, new_id

ApprovalStatus = Literal["pending", "approved", "rejected", "expired"]

# The approvals' tool for a worker's ``resonant check`` (``trust.checks`` uses it).
# Its approval may be answered while the run's task is queued.
CHECK_TOOL = "trust_check"
# PER-275: the approvals' tool for "yes re-pins this MCP tool's changed schema". Task-less.
REPIN_TOOL = "mcp_repin"


def repin_target(extension: str, tool: str) -> str:
    """The ``action_target`` of a re-pin question: which tool it is about (its ``action_key``
    is ``REPIN_TOOL``)."""
    return f"{extension}/{tool}"


# Why ``resolve`` refused. "task_not_waiting": the task is no longer waiting or running.
# "always_unsupported": ``yes always`` for an approval that doesn't offer it.
ResolveRefusal = Literal[
    "not_found", "already_resolved", "expired", "task_not_waiting", "always_unsupported"
]


@dataclass(frozen=True)
class ChannelRef:
    """One approval prompt as sent: the channel's message ref, when, and to whom.

    PER-320: a prompt posted once in a shared thread is recorded for every approver (each
    can see and answer it there), with the thread (``channel``, ``thread``) so its expiry
    reminder goes there once rather than to each approver's own conversation."""

    ref: str
    at: datetime
    principal: str
    channel: str | None = None
    thread: str | None = None


@dataclass(frozen=True)
class NewApproval:
    task_id: str | None
    intent_hash: str
    tool: str
    effect: Effect
    level: Level
    summary: str
    approvers: tuple[str, ...]
    code: str
    expires_at: datetime
    require_code: bool = False
    extension: str | None = None
    requested_by: str | None = None
    # The prompt offers ``yes always`` (a worker's trust check, or an owner's L2 chat tool
    # call). Never with ``require_code``.
    allow_always: bool = False
    # A tool approval's ``yes always`` rule (migration 013): saved as ``allow <action>`` on
    # ``<scope>`` when the owner answers ``yes always``. None for a worker's check.
    always_scope: str | None = None
    always_action: str | None = None
    phrased: bool = False  # PER-268: the summary is the tool's approval_summary (migration 019)
    # PER-269: the action it asks for (``gate.actions``, migration 022), when one is named:
    # ``github merge alice/acme#2`` and its target ``alice/acme#2``.
    action_key: str | None = None
    action_target: str | None = None

    def __post_init__(self) -> None:
        if self.allow_always and self.require_code:
            raise ValueError("a require_code approval never accepts yes always")
        if (self.always_scope is None) != (self.always_action is None):
            raise ValueError("always_scope and always_action go together")
        if self.always_action is not None and not self.allow_always:
            raise ValueError("a yes always rule needs allow_always")
        if (self.action_key is None) != (self.action_target is None):
            raise ValueError("action_key and action_target go together")


@dataclass(frozen=True)
class Approval:
    id: str
    task_id: str | None
    intent_hash: str
    extension: str | None
    tool: str
    effect: Effect
    level: Level
    summary: str
    requested_by: str | None
    approvers: tuple[str, ...]
    status: ApprovalStatus
    decided_by: str | None
    decided_at: datetime | None
    expires_at: datetime
    channel_refs: tuple[ChannelRef, ...]
    created_at: datetime
    require_code: bool
    code: str | None
    used_at: datetime | None
    resolved_event_id: str | None
    allow_always: bool = False  # the prompt offered ``yes always`` (migration 010)
    always: bool = False  # the owner answered ``yes always``
    always_scope: str | None = None  # a tool approval's yes always rule (migration 013)
    always_action: str | None = None
    phrased: bool = False  # PER-268: the prompt reads "OK to <summary>? [P3] yes / no"
    reminded_at: datetime | None = None  # PER-261: its expiry reminder went out (migration 021)
    action_key: str | None = None  # PER-269: the action it asks for (migration 022)
    action_target: str | None = None

    def sent_at(self, principal: str) -> datetime | None:
        """When the prompt was first sent to ``principal`` (None if it never was)."""
        times = [r.at for r in self.channel_refs if r.principal == principal]
        return min(times, default=None)

    def resolved(self) -> ResolvedApproval:
        """This row as a gate ``ResolvedApproval``. Only meaningful once decided."""
        # A re-pin question has no task: ``wake_resolved`` skips the missing task row.
        return ResolvedApproval(
            self.id, self.task_id or "", self.intent_hash, self.status == "approved"
        )


def _dt(v: str | None) -> datetime | None:
    return None if v is None else datetime.fromisoformat(v)


def _row_to_approval(r: sqlite3.Row) -> Approval:
    expires = _dt(r["expires_at"])
    created = _dt(r["created_at"])
    assert expires is not None and created is not None
    return Approval(
        id=r["id"],
        task_id=r["task_id"],
        intent_hash=r["intent_hash"],
        extension=r["extension"],
        tool=r["tool"],
        effect=Effect(r["effect"]),
        level=Level(r["level"]),
        summary=r["summary"],
        requested_by=r["requested_by"],
        approvers=tuple(json.loads(r["approvers"])),
        status=cast(ApprovalStatus, r["status"]),
        decided_by=r["decided_by"],
        decided_at=_dt(r["decided_at"]),
        expires_at=expires,
        channel_refs=tuple(
            ChannelRef(
                c["ref"],
                datetime.fromisoformat(c["at"]),
                c["principal"],
                c.get("channel"),
                c.get("thread"),
            )
            for c in json.loads(r["channel_refs"])
        ),
        created_at=created,
        require_code=bool(r["require_code"]),
        code=r["code"],
        used_at=_dt(r["used_at"]),
        resolved_event_id=r["resolved_event_id"],
        allow_always=bool(r["allow_always"]),
        always=bool(r["always"]),
        always_scope=r["always_scope"],
        always_action=r["always_action"],
        phrased=bool(r["phrased"]),
        reminded_at=_dt(r["reminded_at"]),
        action_key=r["action_key"],
        action_target=r["action_target"],
    )


def insert_approval(conn: sqlite3.Connection, spec: NewApproval, now: datetime) -> str:
    """Insert a pending approval and return its id.

    Raises sqlite3.IntegrityError if one is already pending for (task, intent hash) or the
    code is taken. Check ``pending_for_intent`` and ``pending_codes`` first.
    """
    approval_id = new_id()
    conn.execute(
        """INSERT INTO approvals (id, task_id, intent_hash, extension, tool, effect, level,
               summary, requested_by, approvers, expires_at, require_code, code, created_at,
               allow_always, always_scope, always_action, phrased, action_key, action_target)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            approval_id,
            spec.task_id,
            spec.intent_hash,
            spec.extension,
            spec.tool,
            spec.effect.value,
            spec.level.value,
            spec.summary,
            spec.requested_by,
            json.dumps(list(spec.approvers)),
            iso(spec.expires_at),
            spec.require_code,
            spec.code,
            iso(now),
            spec.allow_always and not spec.require_code,
            spec.always_scope,
            spec.always_action,
            spec.phrased,
            spec.action_key,
            spec.action_target,
        ),
    )
    return approval_id


def get_approval(conn: sqlite3.Connection, approval_id: str) -> Approval | None:
    r = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
    return None if r is None else _row_to_approval(r)


def pending_for_intent(
    conn: sqlite3.Connection, task_id: str, intent_hash: str, now: datetime
) -> Approval | None:
    """The unexpired pending approval for (task, intent hash), to reuse on re-evaluate."""
    r = conn.execute(
        """SELECT * FROM approvals WHERE task_id = ? AND intent_hash = ?
               AND status = 'pending' AND expires_at > ?""",
        (task_id, intent_hash, iso(now)),
    ).fetchone()
    return None if r is None else _row_to_approval(r)


def pending_for_action(conn: sqlite3.Connection, action_key: str, now: datetime) -> list[Approval]:
    """PER-269: the unexpired pending approvals that ask for this action (``action_key``,
    ``gate.actions``), whoever opened them (a run's trust check, the brain, a job). Oldest
    first: the one to point to."""
    rows = conn.execute(
        """SELECT * FROM approvals WHERE action_key = ? AND status = 'pending'
               AND expires_at > ? ORDER BY created_at, id""",
        (action_key, iso(now)),
    ).fetchall()
    return [_row_to_approval(r) for r in rows]


def reply_code(conn: sqlite3.Connection, approval: Approval) -> str | None:
    """The code the owner replies (or replied) with for ``approval``: its own, or its
    batch's (the batch's first approval's), since a member's own code names nothing alone."""
    batch = batches_of(conn, [approval.id]).get(approval.id)
    if batch is not None and batch.approval_ids:
        first = get_approval(conn, batch.approval_ids[0])
        if first is not None and first.code is not None:
            return first.code
    return approval.code


OBSOLETE = "obsolete"  # PER-269: what it asked for already happened (its PR merged or closed)
SUPERSEDED = "superseded"  # PER-269: its task asked again for the same action with other args


def obsolete_for_target(conn: sqlite3.Connection, target: str, now: datetime) -> list[str]:
    """PER-269: pending -> expired (reason ``obsolete``, audited) for each approval whose
    action targets ``target`` (``alice/acme#2``): that PR was merged or closed, so the ask is
    moot. Nothing is texted; the reminders and prompts list only pending approvals. An
    approval in an open batch is left alone: the batch is answered as one unit, and one
    member decided on its own would leave the rest unanswerable. Returns the ids expired."""
    out: list[str] = []
    with atomic(conn):
        rows = conn.execute(
            "SELECT id FROM approvals WHERE action_target = ? AND status = 'pending'"
            " ORDER BY created_at, id",
            (target,),
        ).fetchall()
        ids = [r["id"] for r in rows]
        batched = {i for i, b in batches_of(conn, ids).items() if b.used_at is None}
        for approval_id in ids:
            if approval_id not in batched and expire_one(conn, approval_id, now, reason=OBSOLETE):
                out.append(approval_id)
    return out


def approved_for_action(
    conn: sqlite3.Connection, action_key: str, *, tool: str, requested_by: str
) -> Approval | None:
    """PER-269: the newest approved approval of ``tool`` by ``requested_by`` that asked for
    this action (run R8's trust check the owner said yes to), for "Resonant has a record"."""
    r = conn.execute(
        """SELECT * FROM approvals WHERE action_key = ? AND tool = ? AND requested_by = ?
               AND status = 'approved'
           ORDER BY decided_at DESC, id DESC LIMIT 1""",
        (action_key, tool, requested_by),
    ).fetchone()
    return None if r is None else _row_to_approval(r)


def approved_unused(conn: sqlite3.Connection, task_id: str, intent_hash: str) -> Approval | None:
    """An approved approval for (task, intent hash) that no execution has used yet.

    No expiry check: once approved, an approval is valid for the life of its task.
    """
    r = conn.execute(
        """SELECT * FROM approvals WHERE task_id = ? AND intent_hash = ?
               AND status = 'approved' AND used_at IS NULL
           ORDER BY decided_at, id LIMIT 1""",
        (task_id, intent_hash),
    ).fetchone()
    return None if r is None else _row_to_approval(r)


def latest_for_intent(conn: sqlite3.Connection, task_id: str, intent_hash: str) -> Approval | None:
    """The newest approval for (task, intent hash), whatever its status."""
    r = conn.execute(
        """SELECT * FROM approvals WHERE task_id = ? AND intent_hash = ?
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (task_id, intent_hash),
    ).fetchone()
    return None if r is None else _row_to_approval(r)


def was_rejected(conn: sqlite3.Connection, task_id: str, intent_hash: str) -> bool:
    """True if any approval for (task, intent hash) was rejected."""
    r = conn.execute(
        """SELECT 1 FROM approvals WHERE task_id = ? AND intent_hash = ?
               AND status = 'rejected' LIMIT 1""",
        (task_id, intent_hash),
    ).fetchone()
    return r is not None


def pending_for(conn: sqlite3.Connection, principal: str, now: datetime) -> list[Approval]:
    """Unexpired pending approvals that ``principal`` is an approver for, oldest first."""
    rows = conn.execute(
        """SELECT * FROM approvals WHERE status = 'pending' AND expires_at > ?
               AND EXISTS (SELECT 1 FROM json_each(approvers) WHERE value = ?)
           ORDER BY created_at, id""",
        (iso(now), principal),
    ).fetchall()
    return [_row_to_approval(r) for r in rows]


def count_pending(conn: sqlite3.Connection, now: datetime) -> int:
    """Unexpired pending approvals, for every approver (``/api/status``)."""
    r = conn.execute(
        "SELECT COUNT(*) AS n FROM approvals WHERE status = 'pending' AND expires_at > ?",
        (iso(now),),
    ).fetchone()
    return int(r["n"])


def pending_all(conn: sqlite3.Connection, now: datetime) -> list[Approval]:
    """Unexpired pending approvals, for every approver, oldest first (the dashboard)."""
    rows = conn.execute(
        "SELECT * FROM approvals WHERE status = 'pending' AND expires_at > ?"
        " ORDER BY created_at, id",
        (iso(now),),
    ).fetchall()
    return [_row_to_approval(r) for r in rows]


def recent_decided(conn: sqlite3.Connection, since: datetime, limit: int) -> list[Approval]:
    """Approvals decided (approved, rejected or expired) at or after ``since``, newest
    decision first, at most ``limit`` (the dashboard's recently decided)."""
    rows = conn.execute(
        """SELECT * FROM approvals WHERE status != 'pending' AND decided_at IS NOT NULL
               AND decided_at >= ? ORDER BY decided_at DESC, id DESC LIMIT ?""",
        (iso(since), limit),
    ).fetchall()
    return [_row_to_approval(r) for r in rows]


def ids_by_task(
    conn: sqlite3.Connection, task_ids: Sequence[str], since: datetime
) -> dict[str, list[str]]:
    """``task id -> approval ids`` (oldest first) of approvals asked at or after ``since``
    by these tasks, whatever their status."""
    if not task_ids:
        return {}
    rows = conn.execute(
        """SELECT task_id, id FROM approvals
               WHERE task_id IN (SELECT value FROM json_each(?)) AND created_at >= ?
               ORDER BY created_at, id""",
        (json.dumps(list(task_ids)), iso(since)),
    ).fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["task_id"], []).append(r["id"])
    return out


def open_at(conn: sqlite3.Connection, principal: str, at: datetime) -> list[Approval]:
    """Approvals ``principal`` is an approver for that were open (created, undecided and
    unexpired) at time ``at``, whatever their status now. Oldest first.

    The gate uses it to judge a reply against what was pending when it was sent, so
    re-routing an old reply can't bind an approval that has since become the only one.
    """
    t = iso(at)
    rows = conn.execute(
        """SELECT * FROM approvals WHERE created_at < ? AND expires_at > ?
               AND (decided_at IS NULL OR decided_at > ?)
               AND EXISTS (SELECT 1 FROM json_each(approvers) WHERE value = ?)
           ORDER BY created_at, id""",
        (t, t, t, principal),
    ).fetchall()
    return [_row_to_approval(r) for r in rows]


def pending_by_code(conn: sqlite3.Connection, code: str, now: datetime) -> Approval | None:
    """The unexpired pending approval with this code. Codes are unique among pending."""
    r = conn.execute(
        "SELECT * FROM approvals WHERE code = ? AND status = 'pending' AND expires_at > ?",
        (code, iso(now)),
    ).fetchone()
    return None if r is None else _row_to_approval(r)


def pending_codes(conn: sqlite3.Connection) -> set[str]:
    """Codes in use by pending rows, expired or not (the unique index covers them all)."""
    rows = conn.execute(
        "SELECT code FROM approvals WHERE status = 'pending' AND code IS NOT NULL"
    ).fetchall()
    return {r["code"] for r in rows}


def by_resolved_event(conn: sqlite3.Connection, event_id: str) -> list[Approval]:
    """Approvals that this reply event resolved. Empty if it resolved none."""
    rows = conn.execute(
        "SELECT * FROM approvals WHERE resolved_event_id = ? ORDER BY decided_at, id",
        (event_id,),
    ).fetchall()
    return [_row_to_approval(r) for r in rows]


def add_channel_ref(
    conn: sqlite3.Connection,
    approval_id: str,
    *,
    ref: str,
    at: datetime,
    principal: str,
    channel: str | None = None,
    thread: str | None = None,
) -> bool:
    """Record that the prompt was sent. Returns False if this (ref, principal) is known.

    A re-prompt that the channel deduped returns the same ref, and the first send time is
    the one that counts for the sent-before rule, so it is kept. ``channel``/``thread``
    (PER-320): the shared thread the one copy went to (see ``ChannelRef``).
    """
    fields: dict[str, str] = {"ref": ref, "at": iso(at), "principal": principal}
    if channel is not None and thread is not None:
        fields.update(channel=channel, thread=thread)
    entry = json.dumps(fields)
    cur = conn.execute(
        """UPDATE approvals SET channel_refs = json_insert(channel_refs, '$[#]', json(?))
           WHERE id = ? AND NOT EXISTS (
               SELECT 1 FROM json_each(channel_refs)
               WHERE json_extract(value, '$.ref') = ?
                 AND json_extract(value, '$.principal') = ?)""",
        (entry, approval_id, ref, principal),
    )
    return cur.rowcount == 1


def resolve(
    conn: sqlite3.Connection,
    approval_id: str,
    *,
    approved: bool,
    decided_by: str,
    now: datetime,
    event_id: str | None = None,
    always: bool = False,
) -> ResolveRefusal | None:
    """Approve or reject a pending approval. Returns None on success, else why not.

    One conditional UPDATE: the row must still be pending and unexpired, and its task must
    be waiting or running (an MCP re-pin question has none: it is answerable on its own).
    A worker's trust check (``tool = 'trust_check'``) is also
    answerable while its run's task is ``queued`` (woken and waiting for a Claude slot): the
    check's own wait reads the row, not the task (EM-5). The refusal reason is read
    afterwards and is informational only.
    ``always`` (``yes always``) is recorded only on an approval that offered it and needs no
    code; the gate checks that first, and the UPDATE checks it again.
    """
    if always and not approved:
        raise ValueError("always is an approval")
    cur = conn.execute(
        """UPDATE approvals SET status = ?, decided_by = ?, decided_at = ?,
               resolved_event_id = ?, always = ?
           WHERE id = ? AND status = 'pending' AND expires_at > ?
             AND (? = 0 OR (allow_always = 1 AND require_code = 0))
             AND (EXISTS (SELECT 1 FROM tasks WHERE tasks.id = approvals.task_id
                          AND (tasks.status IN ('waiting', 'running')
                               OR (tasks.status = 'queued' AND approvals.tool = ?)))
                  OR (approvals.task_id IS NULL AND approvals.tool = ?))""",
        (
            "approved" if approved else "rejected",
            decided_by,
            iso(now),
            event_id,
            always,
            approval_id,
            iso(now),
            always,
            CHECK_TOOL,
            REPIN_TOOL,
        ),
    )
    if cur.rowcount == 1:
        return None
    current = get_approval(conn, approval_id)
    if current is None:
        return "not_found"
    if current.status != "pending":
        return "expired" if current.status == "expired" else "already_resolved"
    if current.expires_at <= now:
        return "expired"
    if always and (not current.allow_always or current.require_code):
        return "always_unsupported"
    return "task_not_waiting"


def mark_used(conn: sqlite3.Connection, approval_id: str, now: datetime) -> bool:
    """Spend an approved approval. True exactly once; call with the executor's 'started'."""
    cur = conn.execute(
        """UPDATE approvals SET used_at = ?
           WHERE id = ? AND status = 'approved' AND used_at IS NULL""",
        (iso(now), approval_id),
    )
    return cur.rowcount == 1


def settle(conn: sqlite3.Connection, approval_id: str, now: datetime) -> bool:
    """Spend a decided task-less approval (a re-pin question), approved or rejected: sets
    ``used_at`` once. True exactly once."""
    cur = conn.execute(
        """UPDATE approvals SET used_at = ?
           WHERE id = ? AND status IN ('approved', 'rejected') AND used_at IS NULL""",
        (iso(now), approval_id),
    )
    return cur.rowcount == 1


def repin_rows(
    conn: sqlite3.Connection,
    extension: str,
    tool: str,
    *,
    since: datetime,
) -> list[Approval]:
    """The re-pin questions asked of ``extension``'s ``tool`` since ``since`` (its install
    time: an ``ext update`` starts clean), oldest first, whatever their status."""
    rows = conn.execute(
        """SELECT * FROM approvals WHERE tool = ? AND task_id IS NULL AND extension = ?
               AND action_target = ? AND created_at >= ?
           ORDER BY created_at, id""",
        (REPIN_TOOL, extension, repin_target(extension, tool), iso(since)),
    ).fetchall()
    return [_row_to_approval(r) for r in rows]


def unsettled_repins(conn: sqlite3.Connection) -> list[Approval]:
    """Decided re-pin questions nobody has acted on yet (approved or rejected, unspent)."""
    rows = conn.execute(
        """SELECT * FROM approvals WHERE tool = ? AND task_id IS NULL
               AND status IN ('approved', 'rejected') AND used_at IS NULL
           ORDER BY decided_at, id""",
        (REPIN_TOOL,),
    ).fetchall()
    return [_row_to_approval(r) for r in rows]


def pending_repins(conn: sqlite3.Connection) -> list[Approval]:
    """Every pending re-pin question, oldest first (expired or not: callers expire first)."""
    rows = conn.execute(
        """SELECT * FROM approvals WHERE tool = ? AND task_id IS NULL AND status = 'pending'
           ORDER BY created_at, id""",
        (REPIN_TOOL,),
    ).fetchall()
    return [_row_to_approval(r) for r in rows]


def expire_due(conn: sqlite3.Connection, now: datetime) -> int:
    """pending -> expired for approvals past ``expires_at``. Audits each one."""
    with atomic(conn):
        rows = conn.execute(
            """UPDATE approvals SET status = 'expired', decided_at = ?
               WHERE status = 'pending' AND expires_at <= ?
               RETURNING id, task_id, tool, extension, intent_hash""",
            (iso(now), iso(now)),
        ).fetchall()
        for r in rows:
            audit(
                conn,
                "approval.expired",
                task_id=r["task_id"],
                tool=r["tool"],
                extension=r["extension"],
                intent_hash=r["intent_hash"],
                approval_id=r["id"],
            )
    return len(rows)


def expire_one(conn: sqlite3.Connection, approval_id: str, now: datetime, *, reason: str) -> bool:
    """pending -> expired for one approval whose asker gave up (its run ended, its wait was
    cancelled), so a later reply binds nothing. Audited. True if it was pending."""
    with atomic(conn):
        row = conn.execute(
            """UPDATE approvals SET status = 'expired', decided_at = ?
               WHERE id = ? AND status = 'pending'
               RETURNING task_id, tool, extension, intent_hash""",
            (iso(now), approval_id),
        ).fetchone()
        if row is not None:
            audit(
                conn,
                "approval.expired",
                task_id=row["task_id"],
                tool=row["tool"],
                extension=row["extension"],
                intent_hash=row["intent_hash"],
                approval_id=approval_id,
                reason=reason,
            )
    return row is not None


def wake_resolved(
    conn: sqlite3.Connection,
    result: ResolveResult,
    now: datetime,
    *,
    principal: str | None = None,
) -> int:
    """Tell each resolved approval's task. Call in the resolver's transaction.

    Inserts one ``Event(source="gate", type="approval.reply")`` per approval, deduped by
    approval id, and requeues the task if it is waiting. A task that is still running sees
    the event when its step ends (a ``Wait`` with pending events requeues). Returns the
    number of tasks requeued.
    """
    woken = 0
    with atomic(conn):
        for r in result.resolved:
            row = conn.execute("SELECT trace_id FROM tasks WHERE id = ?", (r.task_id,)).fetchone()
            if row is None:
                continue
            event = Event(
                source="gate",
                type="approval.reply",
                task_id=r.task_id,
                principal=principal,
                payload={"approval_id": r.approval_id, "approved": r.approved},
                dedupe_key=f"approval:{r.approval_id}:resolved",
                occurred_at=now,
                trace_id=row["trace_id"],
            )
            if repo.insert_event(conn, event) and repo.set_status(
                conn, r.task_id, "queued", expect=("waiting",)
            ):
                woken += 1
    return woken


def resolve_result(approvals: Sequence[Approval]) -> ResolveResult:
    """The ``ResolveResult`` for approvals already resolved (e.g. ``by_resolved_event``).

    Check for an empty list first: it means the event resolved nothing, not that it is done.
    """
    return ResolveResult(ok=True, resolved=tuple(a.resolved() for a in approvals))


# --- batches (BA-1, the approval_batches table of migration 002) ---------------------------


@dataclass(frozen=True)
class BatchRow:
    """One batch prompt: several pending approvals of one task asked about as one message,
    answered with one code (its first approval's). ``principal`` is who it was asked of
    (the owner); ``used_at`` is when a reply (or ``resolve``) decided it."""

    id: str
    principal: str
    approval_ids: tuple[str, ...]
    created_at: datetime
    used_at: datetime | None


def _row_to_batch(r: sqlite3.Row) -> BatchRow:
    created = _dt(r["created_at"])
    assert created is not None
    return BatchRow(
        id=r["id"],
        principal=r["principal"],
        approval_ids=tuple(json.loads(r["approval_ids"])),
        created_at=created,
        used_at=_dt(r["used_at"]),
    )


def insert_batch(
    conn: sqlite3.Connection, principal: str, approval_ids: Sequence[str], now: datetime
) -> BatchRow:
    """A new batch over ``approval_ids`` (in order) for ``principal``."""
    batch_id = new_id()
    conn.execute(
        "INSERT INTO approval_batches (id, principal, approval_ids, created_at)"
        " VALUES (?, ?, ?, ?)",
        (batch_id, principal, json.dumps(list(approval_ids)), iso(now)),
    )
    return BatchRow(batch_id, principal, tuple(approval_ids), now, None)


def get_batch(conn: sqlite3.Connection, batch_id: str) -> BatchRow | None:
    r = conn.execute("SELECT * FROM approval_batches WHERE id = ?", (batch_id,)).fetchone()
    return None if r is None else _row_to_batch(r)


def batches_of(conn: sqlite3.Connection, approval_ids: Sequence[str]) -> dict[str, BatchRow]:
    """``approval id -> the batch it is in`` for each of ``approval_ids`` in one (an
    approval is in at most one batch: ``open_batch`` checks)."""
    if not approval_ids:
        return {}
    marks = ",".join("?" * len(approval_ids))
    rows = conn.execute(
        f"""SELECT b.*, j.value AS member FROM approval_batches b, json_each(b.approval_ids) j
            WHERE j.value IN ({marks})""",  # noqa: S608 - only placeholders are interpolated
        tuple(approval_ids),
    ).fetchall()
    return {r["member"]: _row_to_batch(r) for r in rows}


def answerable(conn: sqlite3.Connection, principal: str, now: datetime) -> list[Approval]:
    """``pending_for`` with a batch (BA-1) once, as its first approval with the summary ``N
    changes: …`` (its code is the batch's), and a batch asked of someone else left out. For
    reminders (the pulse, the briefing): codes that bind."""
    rows = pending_for(conn, principal, now)
    index = batches_of(conn, [a.id for a in rows])
    by_id = {a.id: a for a in rows}
    out: list[Approval] = []
    seen: set[str] = set()
    for a in rows:
        batch = index.get(a.id)
        if batch is None:
            out.append(a)
            continue
        if batch.id in seen or batch.principal != principal:
            continue
        seen.add(batch.id)
        members = [by_id[i] for i in batch.approval_ids if i in by_id]
        if len(members) != len(batch.approval_ids):
            continue
        summary = f"{len(members)} changes: " + "; ".join(m.summary for m in members)
        out.append(replace(members[0], summary=summary))
    return out


def mark_batch_used(conn: sqlite3.Connection, batch_id: str, now: datetime) -> bool:
    """The batch was answered. True the first time."""
    cur = conn.execute(
        "UPDATE approval_batches SET used_at = ? WHERE id = ? AND used_at IS NULL",
        (iso(now), batch_id),
    )
    return cur.rowcount == 1


def set_expiry(conn: sqlite3.Connection, approval_ids: Sequence[str], at: datetime) -> None:
    """One expiry for a batch's pending approvals, so they expire together."""
    for approval_id in approval_ids:
        conn.execute(
            "UPDATE approvals SET expires_at = ? WHERE id = ? AND status = 'pending'",
            (iso(at), approval_id),
        )


# PER-261: no reminder when less than this is left (it would land as the approval expires).
REMIND_MIN_LEFT = timedelta(minutes=1)


@dataclass(frozen=True)
class Reminder:
    """One prompt whose expiry reminder is due (``reminders_due``): a lone approval, or a
    batch as one (its code, every approval in it). ``to``: who got the prompt."""

    approval_ids: tuple[str, ...]
    code: str
    task_id: str | None
    expires_at: datetime
    to: tuple[str, ...]


def reminders_due(conn: sqlite3.Connection, now: datetime) -> list[Reminder]:
    """Prompts that are past half their TTL, still pending and not yet reminded, oldest
    first. The TTL runs from the approval's creation, or for a batch from when it was opened
    (``open_batch`` gives its approvals one new expiry). An approval nobody was prompted for
    yet (pinned in a turn that hasn't asked) is left out, as is one with under
    ``REMIND_MIN_LEFT`` to go."""
    rows = [
        _row_to_approval(r)
        for r in conn.execute(
            """SELECT * FROM approvals WHERE status = 'pending' AND expires_at > ?
                   AND reminded_at IS NULL AND code IS NOT NULL
               ORDER BY created_at, id""",
            (iso(now),),
        ).fetchall()
    ]
    index = batches_of(conn, [a.id for a in rows])
    by_id = {a.id: a for a in rows}
    out: list[Reminder] = []
    seen: set[str] = set()
    for a in rows:
        batch = index.get(a.id)
        if batch is not None and batch.used_at is None:
            if batch.id in seen:
                continue
            seen.add(batch.id)
            members = [by_id[i] for i in batch.approval_ids if i in by_id]
            if len(members) != len(batch.approval_ids):
                continue  # one was decided or reminded on its own: not one prompt any more
            start, head = batch.created_at, members[0]
            to = (batch.principal,) if head.sent_at(batch.principal) is not None else ()
        else:
            members, start, head = [a], a.created_at, a
            to = tuple(p for p in a.approvers if a.sent_at(p) is not None)
        expires = min(m.expires_at for m in members)
        if not to or now < start + (expires - start) / 2 or expires - now < REMIND_MIN_LEFT:
            continue
        assert head.code is not None
        out.append(Reminder(tuple(m.id for m in members), head.code, head.task_id, expires, to))
    return out


def mark_reminded(conn: sqlite3.Connection, approval_ids: Sequence[str], now: datetime) -> None:
    """Record that these approvals' expiry reminder went out (once: never overwritten)."""
    for approval_id in approval_ids:
        conn.execute(
            "UPDATE approvals SET reminded_at = ? WHERE id = ? AND reminded_at IS NULL",
            (iso(now), approval_id),
        )


def intent_args(conn: sqlite3.Connection, approval: Approval) -> dict[str, Any] | None:
    """The full args of the intent that created ``approval``, from its ``gate.evaluate``
    audit row. None if that row is missing. For the owner only: the summary masks them.
    """
    r = conn.execute(
        """SELECT detail FROM audit_log WHERE action = 'gate.evaluate' AND intent_hash = ?
               AND json_extract(detail, '$.approval_id') = ?
           ORDER BY id LIMIT 1""",
        (approval.intent_hash, approval.id),
    ).fetchone()
    if r is None:
        return None
    args = json.loads(r["detail"]).get("args")
    return cast(dict[str, Any], args) if isinstance(args, dict) else None
