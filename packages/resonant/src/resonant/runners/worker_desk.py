"""The daemon side of the worker CLI (docs/employee-plan.md D3, EM-3): questions, notes,
checks and owner messages for running Claude workers.

``WorkerDesk.handle`` answers one CLI request from a run's socket (``worker_cli``):

- ``ask``: records the question, emits a ``question`` event, texts the requester
  ``R4 asks: <question>`` (``worker_text.owner_question_text``; the owner's reply comes back
  through the router's relay, EM-5), opens its pulse item, and waits up to
  ``block_s`` (8 minutes; the session's Bash tool allows 10) for ``answer_question``. Answered:
  the answer. Not yet: ``NO_ANSWER_YET`` (exit 3) and the question is deferred, so the run
  waits for it (``waiting``, reason ``question``) once the session's turn ends, and resumes
  the session with the answer (or, after ``runner.ask_timeout_minutes``, with
  ``ASK_TIMEOUT``). The same question asked again while it is open (a retry after a Bash
  timeout) joins the open one; nothing is texted twice.
- ``ask_done`` (PER-264, ``resonant ask --done``): the owner answered in the Claude app, so
  the run's open questions close as answered and delivered, untexted.
- ``note``: becomes the run's ``last_note`` (its pulse item) and a ``note`` event. A note
  that starts with ``did:`` also goes on the run's side-effect list (``reports.record_did``),
  which its digest lines show.
- ``check``: EM-4's ``TrustChecks.request_check``, waited for like an ask. The call (and so
  the owner's approval) outlives the CLI's wait and the turn; a decision that comes later
  wakes the run and is delivered on resume.

- ``request`` (PER-296): ``resonant request <ext>.<tool> [--arg k=v …] [--reason …]``, an
  extension tool the instance marks ``worker_requestable``, called through the gate as the
  run's requester (``runners.worker_requests``): the approval is asked in the run's thread
  and the tool runs on an approver's yes. A tool that isn't requestable, or args that don't
  fit its schema, are a usage error (exit 2); at most ``MAX_OPEN_REQUESTS`` wait per run
  (the next is ``EXIT_BUSY``: nothing asked). Waited for like a check (a repeat while it is
  open joins it): the result (``Approved by Bob: …``, ``Denied by Alice: …``) is the
  CLI's reply, exit 0 when the tool ran, else 1; or, after the CLI gave up (exit 3), the
  resume prompt's ``Your request (…): …``. ``runner.ask_timeout`` and a restart close it
  like a check (its approval expires: ask again if you still need it). A call that ran goes
  on the run's side-effect list (``ran acme.prod_deploy commit=abc (approved by Bob)``).

- ``restart``/``update`` (GD-1): Resonant itself, through the same ``Ops`` as ``/restart
  resonant`` and ``/update`` (``SelfOps``). Allowed without asking when the run's requester is
  the owner and the ask mentions it (``asked_for``: restart, redeploy, deploy, …; for update
  also "update resonant"), once per run, never for a watcher's run (PER-299: its ask holds a
  watched message); otherwise it is a check like any other (system
  ``resonant``, action ``restart`` or ``update``: net new the first time, so ``yes always``
  covers the next). The
  reply goes out before the restart (the helper waits 3 s); the restart stops the session and
  the run resumes it afterwards, with a note saying why (``on_restart``). One that went
  through goes on the run's side-effect list (``restarted Resonant (abc1234)``, ``updated
  Resonant abc1234 -> def5678``) and to ``on_self_op`` (the runner reports it, by default
  texted now), before the reply; an update with nothing new is not reported.

- PER-390: a swarm member (a run with ``swarm_id``) never reaches the owner
  (``_swarm_reply``, ``swarm/autonomy.py``): its ``ask`` returns the autonomy instruction at
  once, a ``check`` is ok or denied at once by the swarm's allow-list, a ``request``, a
  ``restart`` and an ``update`` are denied at once. No question, approval or text is made.

- ``board_post``/``board_read`` (PER-388): ``resonant board post|read``, the board of the
  run's swarm (``runs.swarm_id``: never an argument, so a run can't name another swarm). A run
  not in a swarm gets a usage error. A post is redacted and cleaned (``swarm_board``), limited
  by ``swarm.board`` (body length; posts per run per hour, then ``EXIT_BUSY``), refused once
  the swarm has ended, audited (``run.board_post``) and a ``board_post`` event; a ``spend``
  post adds its amount to the swarm's ``usd_used``. A read is the posts after ``--since``,
  oldest first, fenced as data (at most ``read_max_posts`` and ``read_max_chars``).

Owner messages (``deliver_message``) are written into the live session as a user message
(RC-1, ``live_delivery``; also an answer whose CLI call already gave up), else appended to the
session's next CLI reply as ``Message from the owner: …``, or open its next turn.

Everything a delivery rests on is in the store (``store.questions``), with conditional
updates, so an answer is delivered whichever path (a blocked CLI call, a resume
prompt) gets there first (at least once: a reply is marked delivered once it is written),
and a restart loses nothing but the CLI call in flight.

Events (``WorkerEvents``) are the hook EM-6 (digest, urgency) subscribes to: ``question``,
``note`` (``urgent`` set for ``--urgent``) and ``check``. The relay (EM-5) reads the store
through ``open_questions``/``answer_question``/``deliver_message`` instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol

from resonant.gate.actions import args_target as action_target
from resonant.gate.codes import clean_external
from resonant.gateway.channel import Channel, ChannelError
from resonant.redact import Redactor
from resonant.runners import swarm_board
from resonant.runners.reports import did_of, record_did
from resonant.runners.run_thread import send_run
from resonant.runners.worker_cli import (
    EXIT_BUSY,
    EXIT_DENIED,
    EXIT_OK,
    EXIT_PENDING,
    EXIT_UNREACHABLE,
    EXIT_USAGE,
    NO_ANSWER_YET,
    Ask,
    AskDone,
    BoardKind,
    BoardPost,
    BoardRead,
    Check,
    JobNote,
    Note,
    Reply,
    Request,
    SelfOp,
    ToolRequest,
)
from resonant.store import approvals as ap
from resonant.store import jobs as jobs_store
from resonant.store import pulse as pulse_store
from resonant.store import questions as qs
from resonant.store import runs
from resonant.store import swarms as swarms_store
from resonant.store.audit import audit
from resonant.store.db import atomic, utcnow
from resonant.store.runs import Run
from resonant.store.trust import ANY, slug
from resonant.swarm import autonomy
from resonant.trust.checks import CHECK_TOOL, MAX_PENDING
from resonant.worker_text import owner_question_text, question_timed_out_text

if TYPE_CHECKING:
    from resonant.config import SwarmBoardConfig
    from resonant.runners.worker_requests import Fulfilled
    from resonant_sdk import ToolSpec

log = logging.getLogger(__name__)

BLOCK_S = 480.0  # how long one ask or check call waits (Claude's Bash tool allows 600 s)
MAX_OPEN_ASKS = 1  # so an answer can't reach the wrong one of a run's questions
OWNER_TEXT_MAX = 600
TWIN_S = 600.0  # an ask repeated this soon after its answer is a retry: the same answer
NOTE_MAX = 200
ASK_TIMEOUT = "No answer from the owner; use your judgment or stop."
ANSWERED_IN_APP = "(answered in the Claude app)"  # PER-264: ``resonant ask --done``
CHECK_TIMEOUT = "No decision from the owner; treat it as denied: don't do it."
RESTARTED = (
    "Resonant restarted before the owner decided; run `resonant check` again if you still need it."
)
CHECK_OK = "ok"
CHECK_DENIED = "denied"
CHECK_BUSY = "busy"  # not asked: MAX_PENDING checks already wait for the owner
CHECK_HANDLED = "handled"  # PER-269: not asked: another request for this action is open
HANDLED = (
    "Resonant is already asking the owner for this (one request per action), so don't do it "
    "yourself; if it is needed, it is done that way."
)
BUSY = (
    "Too many pending checks; wait for the owner's answers to those, then run this check "
    "again. This is not a no."
)
RUN_OVER = "This run is over; stop."
PULSE_SOURCE = "core"
QUESTION_ITEM_TTL_S = 24 * 3600  # the pulse re-mentions an open question each hour until then

SELF_SYSTEM = "resonant"  # the trust system of a worker's restart or update
NO_SELF_OPS = "Not done: restarting Resonant from a worker isn't set up here."
SELF_OP_REPORT_S = 1.5  # the owner's text about a restart, well inside the helper's 3 s
RESTARTING = (
    "Resonant restarts in about {delay} s. The restart stops this session; the run resumes it "
    "afterwards (same session, with a note that it restarted). Don't start anything else now: "
    "run `sleep 120` and let the restart stop you."
)
# The ask must aim the verb at Resonant ("restart resonant", "then redeploy it", "/restart"):
# "write a deploy script" or "fix the restart bug" leave it to the check.
_TARGET = r"\s+(?:it|resonant|the\s+daemon|itself|yourself)\b"
_DEPLOY_WORDS = re.compile(
    r"\b(?:re-?start|re-?deploy|deploy|re-?launch|re-?boot|bounce)"
    + _TARGET
    + r"|(?<!\w)/restart\b",
    re.I,
)
_UPDATE_WORDS = re.compile(r"\bupdate" + _TARGET + r"|(?<!\w)/update\b", re.I)

MAX_OPEN_REQUESTS = 3  # per run: more is approval spam
REQUEST_TIMEOUT = "No decision from an approver in time; the tool didn't run."
REQUEST_RESTARTED = (
    "Resonant restarted before an approver decided, so the tool didn't run; run `resonant "
    "request` again if you still need it."
)
REQUESTS_BUSY = (
    f"Too many open requests (at most {MAX_OPEN_REQUESTS} per run); wait for their results, "
    "then run this one again. This is not a no."
)
NO_REQUESTS = "Not requestable: no tools can be requested here."
REQUEST_FAILED = "Not done: Resonant hit an error, so the tool didn't run."
MAY_HAVE_RUN = (
    "An approver approved it, but Resonant lost track of the run ({why}): it may have run. "
    "Check before asking again."
)

EventKind = Literal["question", "note", "check", "request", "board_post"]
NO_TRUST = "denied: checks aren't set up here, so don't do it."
JOB_NOTE_NO_JOB = "This run isn't a registered job's, so there is nothing to save to."
NOT_IN_SWARM = "Usage error: this run isn't in a swarm, so it has no board."
SPEND_USAGE = (
    "Usage error: a spend post starts with the estimated USD, like "
    '`resonant board post --kind spend "0.40 for 2k embeddings"`.'
)


@dataclass(frozen=True)
class BoardLimits:
    """``swarm.board`` (PER-388), as the desk uses it."""

    body_max: int = 4000
    posts_per_hour: int = 60
    read_max_posts: int = 50
    read_max_chars: int = 30_000

    @classmethod
    def of(cls, cfg: SwarmBoardConfig) -> BoardLimits:
        return cls(cfg.body_max, cfg.posts_per_hour, cfg.read_max_posts, cfg.read_max_chars)


class TrustChecker(Protocol):
    """``resonant.trust.checks.TrustChecks`` (EM-4), as the desk uses it."""

    async def request_check(
        self,
        run_code: str,
        system: str,
        action: str,
        irreversible: bool = False,
        cost_usd: float = 0.0,
        what: str = "",
    ) -> Literal["ok", "denied", "busy", "handled"]: ...


class GatedTools(Protocol):
    """``runners.worker_requests.WorkerRequests`` (PER-296), as the desk uses it."""

    def requestable(self) -> list[ToolSpec]: ...

    def find(self, extension: str, tool: str) -> ToolSpec | None: ...

    def fit_args(self, spec: ToolSpec, pairs: Any) -> dict[str, Any]: ...

    async def fulfil(
        self,
        run: Run,
        qid: int,
        spec: ToolSpec,
        args: dict[str, Any],
        reason: str = "",
        *,
        on_approval: Callable[[str], None] = ...,
        on_ran: Callable[[str], None] = ...,
    ) -> Fulfilled: ...


class SelfOps(Protocol):
    """``resonant.tools.ops.Ops``: what a worker's ``restart``/``update`` runs. Failures raise
    with a code-built message (``ToolFailed``)."""

    async def restart_resonant(self) -> dict[str, Any]: ...

    async def update_resonant(self) -> dict[str, Any]: ...


def asked_for(ask: str, op: Literal["restart", "update"]) -> bool:
    """Whether the run's ask mentions this (a mention is enough: the owner asked for it)."""
    if _DEPLOY_WORDS.search(ask):
        return True
    return op == "update" and _UPDATE_WORDS.search(ask) is not None


@dataclass(frozen=True)
class WorkerEvent:
    """Something a worker told the owner. ``urgent``: ``--urgent`` (always for a question,
    which blocks work; docs/employee-plan.md D5)."""

    kind: EventKind
    run_code: str
    text: str
    urgent: bool
    at: datetime
    question_id: int | None = None
    options: tuple[str, ...] = ()
    post_id: int | None = None  # a ``board_post``'s id on its swarm's board


Subscriber = Callable[[WorkerEvent], Awaitable[None] | None]


class WorkerEvents:
    """The in-process hook for worker events. ``subscribe`` returns the unsubscribe."""

    def __init__(self) -> None:
        self._subs: list[Subscriber] = []

    def subscribe(self, fn: Subscriber) -> Callable[[], None]:
        self._subs.append(fn)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._subs.remove(fn)

        return unsubscribe

    async def emit(self, event: WorkerEvent) -> None:
        log.info(
            "worker event",
            extra={"kind": event.kind, "run": event.run_code, "urgent": event.urgent,
                   "question_id": event.question_id},
        )  # fmt: skip
        for fn in list(self._subs):
            try:
                result = fn(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                log.exception("worker event subscriber failed")


@dataclass(frozen=True)
class OpenQuestion:
    """An open ``resonant ask``, for the relay (EM-5)."""

    id: int
    run_code: str
    question: str
    options: tuple[str, ...]
    asked_at: datetime
    urgent: bool


@dataclass(frozen=True)
class Relayed:
    """An answer or message accepted for a run. ``text`` is a code-built line for the owner."""

    run_code: str
    text: str


class RelayRefused(Exception):
    """``answer_question``/``deliver_message`` refused: the message is a sentence."""


def clip(text: str, limit: int) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    return flat if len(flat) <= limit else flat[: limit - 3].rstrip() + "..."


def _quote(text: str, limit: int = 200) -> str:
    return '"' + clip(text, limit) + '"'


class WorkerDesk:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        channel: Channel,
        trust: TrustChecker | None,
        clock: Callable[[], datetime],
        ask_timeout_s: float,
        wake: Callable[[Run, str], None],
        redactor_for: Callable[[str], Redactor] = lambda _code: Redactor(),
        on_note: Callable[[str], None] = lambda _code: None,
        block_s: float = BLOCK_S,
        self_ops: SelfOps | None = None,
        owner: str | None = None,
        on_restart: Callable[[str], None] = lambda _code: None,
        on_self_op: Callable[[str, str, str], Awaitable[None]] | None = None,
        requests: GatedTools | None = None,
        board: BoardLimits | None = None,
    ) -> None:
        """``wake(run, key)`` tells the run's task something arrived (a no-op unless it is
        waiting). ``redactor_for(code)`` knows the run's secrets; ``on_note(code)`` refreshes
        its pulse item. ``self_ops`` restarts or updates Resonant (None: refused), ``owner``
        is the principal whose ask can include that, ``on_restart(code)`` runs just
        before a restart this run asked for, and ``on_self_op(code, op, what)`` reports one
        that went through (``what``: ``restarted Resonant (abc1234)``). ``requests`` calls
        a worker's gated tools (PER-296; None: nothing is requestable). ``board``: the swarm
        board's limits (PER-388; None: the defaults)."""
        self.conn = conn
        self.channel = channel
        self.trust = trust
        self.clock = clock
        self.ask_timeout = timedelta(seconds=ask_timeout_s)
        self.block_s = block_s
        self._wake = wake
        self._redactor_for = redactor_for
        self._on_note = on_note
        self.self_ops = self_ops
        self.owner = owner
        self._on_restart = on_restart
        self._on_self_op = on_self_op
        self._self_op_busy: set[str] = set()  # runs with a restart or update in flight
        self.events = WorkerEvents()
        self._waiters: dict[int, asyncio.Event] = {}  # question id -> set when it leaves open
        # (run, system, action, irreversible, cost, what) -> (question id, the decision task)
        self._checks: dict[tuple[Any, ...], tuple[int, asyncio.Task[None]]] = {}
        self.requests = requests
        self.board = board or BoardLimits()
        self._sends: set[asyncio.Task[None]] = set()  # background texts (a question timed out)
        # (run, extension, tool, args) -> (question id, the request's task: its result)
        self._requests: dict[tuple[Any, ...], tuple[int, asyncio.Task[Fulfilled | None]]] = {}

    # -- the CLI ---------------------------------------------------------------------------

    async def handle(self, code: str, req: Request, gone: asyncio.Future[None]) -> Reply | None:
        """One CLI request from ``code``'s session. None: the caller hung up, send nothing."""
        run = runs.get(self.conn, code)
        if run is None or not run.active:
            return Reply(RUN_OVER, EXIT_UNREACHABLE)
        if run.swarm_id is not None and (reply := self._swarm_reply(run, req)) is not None:
            return reply  # PER-390: a swarm member never reaches the owner
        match req:
            case Ask():
                return await self._ask(run, req, gone)
            case AskDone():
                return self._ask_done(run)
            case Note():
                return await self._note(run, req)
            case Check():
                return await self._check(run, req, gone)
            case SelfOp():
                return await self._self_op(run, req, gone)
            case ToolRequest():
                return await self._request(run, req, gone)
            case JobNote():
                return self._job_note(run, req)
            case BoardPost():
                return await self._board_post(run, req)
            case BoardRead():
                return self._board_read(run, req)

    def _swarm_reply(self, run: Run, req: Request) -> Reply | None:
        """PER-390: a swarm member's ``ask``, ``check``, ``request``, ``restart`` and
        ``update``, answered at once from the swarm's rules (``swarm/autonomy.py``): nothing is
        texted, no question or approval is made, and each is audited. None for the rest
        (notes, the board), which go on as for any run."""
        match req:
            case Ask():
                what, text, rc = "ask", autonomy.ASK_REPLY, EXIT_OK
            case Check():
                try:
                    system, action = slug(req.system), slug(req.action)
                except ValueError as e:
                    return Reply(f"Usage error: --system/--action: {e}.", EXIT_USAGE)
                ok = autonomy.allowed(system, action, irreversible=req.irreversible)
                what = f"check {system}:{action}"
                text, rc = (autonomy.CHECK_OK, EXIT_OK) if ok else (autonomy.CHECK_DENIED,
                                                                    EXIT_DENIED)  # fmt: skip
            case ToolRequest():
                what, text, rc = f"request {req.name}", autonomy.REQUEST_DENIED, EXIT_DENIED
            case SelfOp():
                what, text, rc = req.op, autonomy.SELF_OP_DENIED, EXIT_DENIED
            case _:
                return None
        with atomic(self.conn):
            audit(self.conn, "run.swarm_autonomy", run=run.code, swarm=run.swarm_id, what=what,
                  ok=rc == EXIT_OK)  # fmt: skip
        return self._reply(run.code, text, rc)

    async def _self_op(self, run: Run, req: SelfOp, gone: asyncio.Future[None]) -> Reply | None:
        """``resonant restart|update``: allowed by the ask, else checked like a net-new
        action; then the same ``Ops`` as ``/restart resonant`` and ``/update``."""
        if self.self_ops is None:
            return Reply(NO_SELF_OPS, EXIT_DENIED)
        checked: Reply | None = None
        # The ask covers one restart or update per run: a resumed session that asks again
        # (a loop) goes through the check like anything else.
        done = self.conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE action = 'run.self_op'"
            " AND json_extract(detail, '$.run') = ? AND json_extract(detail, '$.ok')",
            (run.code,),
        ).fetchone()[0]
        if run.code in self._self_op_busy:
            return Reply("Not done: a restart or update for this run is already going.",
                         EXIT_DENIED)  # fmt: skip
        # PER-299: a watcher's run has outside text in its ask: it allows nothing by itself
        tainted = jobs_store.tainted_run(self.conn, run.code)
        if not (self.owner is not None and run.requester == self.owner and done == 0
                and not tainted and asked_for(run.ask, req.op)):  # fmt: skip
            what = f"{req.op} Resonant (the daemon itself)"
            checked = await self._check(run, Check(SELF_SYSTEM, req.op, what), gone)
            if checked is None or checked.exit != EXIT_OK:
                return checked
        self._self_op_busy.add(run.code)
        try:
            if req.op == "update":
                result = await self.self_ops.update_resonant()
            else:
                result = await self.self_ops.restart_resonant()
            ok, text = True, self._self_op_text(run.code, req.op, result)
            did = _self_op_did(req.op, result)
        except Exception as e:
            from resonant.executor import ToolFailed

            why = str(e) if isinstance(e, ToolFailed) else f"it failed ({type(e).__name__})"
            log.warning("worker self op failed", extra={"run": run.code, "op": req.op})
            ok, text, did = False, f"Not done: {req.op} Resonant: {why}.", None
        finally:
            self._self_op_busy.discard(run.code)
        # only a restart or update that went through spends the ask's one allowance
        with atomic(self.conn):
            audit(self.conn, "run.self_op", run=run.code, op=req.op, by_ask=checked is None,
                  ok=ok)  # fmt: skip
        if did is not None:
            await self._report_self_op(run.code, req.op, did)
        rc = EXIT_OK if ok else EXIT_DENIED
        if checked is None:
            return self._reply(run.code, text, rc)
        _first, _, rest = checked.text.partition("\n\n")  # what the check reply delivered
        return Reply(text + (f"\n\n{rest}" if rest else ""), rc, on_sent=checked.on_sent)

    async def _report_self_op(self, code: str, op: str, did: str) -> None:
        """On the run's side-effect list, then to the runner (a text, by urgency), bounded:
        the restart helper fires 3 s after the op, and the reply must go out first. A text
        that doesn't make it leaves the run's line untold for the digest."""
        with contextlib.suppress(Exception):
            record_did(self.conn, code, did)
        if self._on_self_op is not None:
            try:
                await asyncio.wait_for(self._on_self_op(code, op, did), SELF_OP_REPORT_S)
            except Exception:
                log.warning("worker self op not reported", extra={"run": code, "op": op})

    def _self_op_text(self, code: str, op: str, result: dict[str, Any]) -> str:
        """The reply to a restart or update that went through, from its result only."""
        delay = result.get("delay_s", 3)
        if result.get("restarting"):
            with contextlib.suppress(Exception):
                self._on_restart(code)
            if op == "update":
                head = f"Updated {result.get('old')} -> {result.get('new')}, synced. "
                return head + RESTARTING.format(delay=delay)
            return RESTARTING.format(delay=delay)
        if op == "update" and result.get("synced") is False:
            return (
                f"Not restarted: pulled {result.get('new')} but uv sync failed "
                f"({result.get('sync_error')}); the running Resonant is unchanged."
            )
        return f"Already up to date ({result.get('new')}): nothing to deploy, no restart."

    async def _ask(self, run: Run, req: Ask, gone: asyncio.Future[None]) -> Reply | None:
        open_asks = qs.open_for_run(self.conn, run.code, "ask")
        q = next(
            (o for o in open_asks if o.question == req.question and o.options == req.options),
            None,
        )
        twin = None if q is not None else _answered_twin(self.conn, run.code, req, self.clock())
        if twin is not None:
            # A retry of the run's last question just after the owner answered it (the
            # session lost the reply): the same answer again, and the owner isn't re-texted.
            return self._reply(run.code, f"You asked this already. {_answer_line(twin)}",
                               EXIT_OK, qid=twin.id)  # fmt: skip
        if q is None:
            if len(open_asks) >= MAX_OPEN_ASKS:
                return self._reply(run.code, (
                    f"You already asked the owner: {_quote(open_asks[0].question)}. Only one "
                    "question can be open at a time: finish what you can, then end your turn; "
                    "you'll be resumed with the answer."
                ), EXIT_PENDING)  # fmt: skip
            q = qs.ask(self.conn, run.code, "ask", req.question, options=req.options,
                       urgent=req.urgent, at=self.clock())  # fmt: skip
            self._waiter(q.id)  # before anything awaits: an answer can come at once
            with atomic(self.conn):
                audit(self.conn, "run.ask", run=run.code, question_id=q.id)
            await self.events.emit(WorkerEvent("question", run.code, req.question, True,
                                               q.asked_at, q.id, req.options))  # fmt: skip
            await self._tell_owner(run, q)
        current = qs.get(self.conn, q.id)
        if current is not None and current.status == "open":
            await self._wait_for(self._waiter(q.id), gone)
        return self._ask_reply(run.code, q.id, hung_up=gone.done())

    def _ask_done(self, run: Run) -> Reply:
        """``resonant ask --done`` (PER-264): the run's open questions were answered in the
        Claude app. Each is closed as answered (``ANSWERED_IN_APP``) and already delivered
        (the session has the answer), its pulse item cleared silently, and a CLI call still
        waiting on it is released. Nothing is texted."""
        now = self.clock()
        closed = 0
        for q in qs.open_for_run(self.conn, run.code, "ask"):
            with atomic(self.conn):
                if not qs.answer(self.conn, q.id, ANSWERED_IN_APP, at=now):
                    continue  # a texted answer won the race: that one is delivered as usual
                qs.mark_delivered(self.conn, q.id, at=now)
                audit(self.conn, "run.ask_done", run=run.code, question_id=q.id)
            closed += 1
            self._pulse_question_done(run.code, q.id)
            if (ev := self._waiters.pop(q.id, None)) is not None:
                ev.set()
        if not closed:
            return Reply("No open question to close.", EXIT_OK)
        return Reply("Closed your open question: Resonant stopped waiting for a text.", EXIT_OK)

    def _ask_reply(self, code: str, qid: int, *, hung_up: bool) -> Reply | None:
        q = qs.get(self.conn, qid)
        assert q is not None
        if q.status == "open":
            qs.defer(self.conn, qid)
            q = qs.get(self.conn, qid)
            assert q is not None
        if q.status == "open":
            return None if hung_up else self._reply(code, NO_ANSWER_YET, EXIT_PENDING)
        if q.status == "cancelled":
            return Reply(RUN_OVER, EXIT_UNREACHABLE)
        if hung_up:
            return None  # still undelivered: the next turn's prompt carries it
        return self._reply(code, _answer_line(q), EXIT_OK, qid=qid)

    async def _tell_owner(self, run: Run, q: qs.Question) -> None:
        """``R4 asks: <q>`` (with ``(a) … (b) …`` options; ``⚠`` first when urgent) to the
        requester, on the run replies' path (PER-294: the run's thread, ``send_run``). With
        other questions open for them it ends with how to answer this one by code, since a
        plain reply would be ambiguous (EM-5)."""
        others = any(
            o.run_code != run.code and _requester(self.conn, o.run_code) == run.requester
            for o in qs.open_asks(self.conn)
        )
        text = owner_question_text(
            run.code, q.question, q.options, urgent=q.urgent, others_open=others,
            redactor=self._redactor_for(run.code),
        )  # fmt: skip
        self._pulse_question(run, q)
        try:
            await send_run(self.channel, self.conn, run, text,
                           dedupe_key=f"run:{run.code}:ask:{q.id}")  # fmt: skip
        except ChannelError as e:  # the question stays open; the pulse re-mentions it
            log.warning("question not texted", extra={"run": run.code, "reason": str(e)})

    def _pulse_question(self, run: Run, q: qs.Question) -> None:
        """The question as a core pulse item, already told (it is texted now). The hourly
        pulse re-mentions it while it stays open (``pulse_job.refresh_core_items``)."""
        title = owner_question_text(
            run.code, q.question, q.options, urgent=q.urgent,
            redactor=self._redactor_for(run.code),
        ).replace("\n", " ")  # fmt: skip
        now = self.clock()
        with atomic(self.conn):
            _change, item = pulse_store.upsert(
                self.conn, PULSE_SOURCE, question_item_key(run.code, q.id), title, "normal",
                {"open": True}, False, QUESTION_ITEM_TTL_S, now,
            )  # fmt: skip
            pulse_store.mark_told(self.conn, [item], now)

    def _pulse_question_done(self, code: str, qid: int) -> None:
        """Clear the question's pulse item silently: answered, timed out or cancelled."""
        key, now = question_item_key(code, qid), self.clock()
        with atomic(self.conn):
            item = pulse_store.get(self.conn, PULSE_SOURCE, key)
            if item is None or item.cleared:
                return
            _change, cleared = pulse_store.upsert(
                self.conn, PULSE_SOURCE, key, item.title, "normal", {"open": False}, True,
                QUESTION_ITEM_TTL_S, now,
            )  # fmt: skip
            pulse_store.mark_told(self.conn, [cleared], now)

    async def _note(self, run: Run, req: Note) -> Reply:
        red = self._redactor_for(run.code)
        shown = clip(clean_external(red.text(req.text)), NOTE_MAX)
        runs.update(self.conn, run.code, last_note=shown)
        if (did := did_of(shown)) is not None:
            with contextlib.suppress(Exception):  # the list is best effort; the note is saved
                record_did(self.conn, run.code, did)
        with atomic(self.conn):
            audit(self.conn, "run.note", run=run.code, urgent=req.urgent)
        await self.events.emit(WorkerEvent("note", run.code, req.text, req.urgent, self.clock()))
        with contextlib.suppress(Exception):
            self._on_note(run.code)
        return self._reply(run.code, "Noted.", EXIT_OK)

    def _job_note(self, run: Run, req: JobNote) -> Reply:
        """PER-298: a registered job's run saves its memory and seen keys (redacted)."""
        link = jobs_store.run_link(self.conn, run.code)
        if link is None:
            return self._reply(run.code, JOB_NOTE_NO_JOB, EXIT_USAGE)
        red = self._redactor_for(run.code)
        note = None if req.note is None else red.text(req.note)
        seen = tuple(red.text(k) for k in req.seen)
        try:
            job = jobs_store.save_note(self.conn, link.job, note=note, seen=seen,
                                       now=self.clock())  # fmt: skip
        except jobs_store.NoteTooBig as e:
            return self._reply(run.code, f"Usage error: {e}.", EXIT_USAGE)
        if job is None:
            return self._reply(run.code, f"Job {link.job} is gone; nothing saved.", EXIT_USAGE)
        with atomic(self.conn):
            audit(self.conn, "run.job_note", run=run.code, job=job.id, seen=len(seen),
                  note=note is not None)  # fmt: skip
        return self._reply(run.code, f"Saved for {job.id}'s next run.", EXIT_OK)

    async def _board_post(self, run: Run, req: BoardPost) -> Reply:
        """PER-388: post to the run's swarm's board (redacted, cleaned, limited)."""
        if run.swarm_id is None:
            return self._reply(run.code, NOT_IN_SWARM, EXIT_USAGE)
        swarm = swarms_store.get(self.conn, run.swarm_id)
        if swarm is None:
            return self._reply(run.code, NOT_IN_SWARM, EXIT_USAGE)
        if not swarm.active:
            return self._reply(
                run.code, f"Not posted: swarm {swarm.code} is {swarm.state}.", EXIT_USAGE
            )
        # Cleaned first, so a secret split by a zero-width or fullwidth character is whole
        # again when the redactor sees it; cleaned again after (a redaction adds no fence).
        red = self._redactor_for(run.code)
        body = swarm_board.clean_body(red.text(swarm_board.clean_body(req.text)))
        if not body:
            return self._reply(run.code, "Usage error: the post is empty.", EXIT_USAGE)
        limit = self.board.body_max
        if len(body) > limit:
            return self._reply(
                run.code,
                f"Usage error: the post is too long ({len(body)} characters, at most {limit})."
                " Shorten it or split it.",
                EXIT_USAGE,
            )
        kind = req.kind
        usd = swarm_board.spend_usd(body) if kind == "spend" else None
        if kind == "spend" and usd is None:
            return self._reply(run.code, SPEND_USAGE, EXIT_USAGE)
        if req.reply_to is not None and (
            swarms_store.get_post(self.conn, swarm.code, req.reply_to) is None
        ):
            return self._reply(
                run.code,
                f"Usage error: there is no post {req.reply_to} on this swarm's board.",
                EXIT_USAGE,
            )
        post: swarms_store.Post | None = None
        with atomic(self.conn):
            # The store stamps posts with its own clock, so the hour is counted on it too.
            since = utcnow() - timedelta(hours=1)
            recent = swarms_store.post_count(self.conn, swarm.code, run.code, since=since)
            if recent < self.board.posts_per_hour:
                post = swarms_store.add_post(
                    self.conn, swarm.code, run.code, kind, body, reply_to=req.reply_to
                )
                if usd is not None:
                    swarms_store.add_usage(self.conn, swarm.code, 0, usd)
                audit(self.conn, "run.board_post", run=run.code, swarm=swarm.code,
                      post=post.id, kind=kind, reply_to=req.reply_to, usd=usd)  # fmt: skip
        if post is None:
            return self._reply(
                run.code,
                f"Not posted: at most {self.board.posts_per_hour} posts per hour from one run."
                " Wait, then post again (fewer, fuller posts are better).",
                EXIT_BUSY,
            )
        await self.events.emit(
            WorkerEvent("board_post", run.code, body, False, self.clock(), post_id=post.id)
        )
        return self._reply(run.code, f"Posted {post.id} to swarm {swarm.code}'s board.", EXIT_OK)

    def _board_read(self, run: Run, req: BoardRead) -> Reply:
        """PER-388: the run's swarm's posts after ``since``, oldest first, fenced as data."""
        if run.swarm_id is None or swarms_store.get(self.conn, run.swarm_id) is None:
            return self._reply(run.code, NOT_IN_SWARM, EXIT_USAGE)
        most = self.board.read_max_posts
        limit = most if req.limit is None else min(req.limit, most)
        kinds: list[BoardKind] | None = None if req.kind is None else [req.kind]
        found = swarms_store.posts(self.conn, run.swarm_id, req.since, kinds, limit + 1)
        page = swarm_board.render(
            found[:limit],
            run.code,
            more=len(found) > limit,
            since=req.since,
            max_posts=limit,
            max_chars=self.board.read_max_chars,
        )
        return self._reply(run.code, page.text, EXIT_OK)

    async def _check(self, run: Run, req: Check, gone: asyncio.Future[None]) -> Reply | None:
        try:
            system, action = slug(req.system), slug(req.action)
            if ANY in (system, action):
                raise ValueError("name one system and one action, not *")
        except ValueError as e:
            return Reply(f"Usage error: --system/--action: {e}.", EXIT_USAGE)
        if self.trust is None:  # fail closed
            return Reply(NO_TRUST, EXIT_DENIED)
        key = (run.code, system, action, req.irreversible, req.cost_usd, req.what)
        entry = self._checks.get(key)
        if entry is None and len(qs.open_for_run(self.conn, run.code, "check")) >= MAX_PENDING:
            return self._reply(run.code, BUSY, EXIT_BUSY)  # not a "no": nothing was asked
        if entry is None:
            text = self._check_text(system, action, req)
            q = qs.ask(self.conn, run.code, "check", text, at=self.clock())
            await self.events.emit(WorkerEvent("check", run.code, text, False, q.asked_at, q.id))
            task = asyncio.ensure_future(self._decide(q.id, run.code, system, action, req))
            entry = (q.id, task)
            self._checks[key] = entry
            task.add_done_callback(lambda _t, k=key: self._checks.pop(k, None))
        qid, task = entry
        decided = asyncio.ensure_future(asyncio.shield(task))
        try:
            await asyncio.wait({decided, gone}, timeout=self.block_s,
                               return_when=asyncio.FIRST_COMPLETED)  # fmt: skip
        finally:
            decided.cancel()
        q = qs.get(self.conn, qid)
        assert q is not None
        if q.status == "open":
            qs.defer(self.conn, qid)
            q = qs.get(self.conn, qid)
            assert q is not None
        if q.status == "open":
            return None if gone.done() else self._reply(run.code, NO_ANSWER_YET, EXIT_PENDING)
        if q.status == "cancelled":
            return Reply(RUN_OVER, EXIT_UNREACHABLE)
        if gone.done():
            return None
        ok = q.status == "answered" and q.answer == CHECK_OK
        busy = q.status == "answered" and q.answer == CHECK_BUSY
        rc = EXIT_OK if ok else EXIT_BUSY if busy else EXIT_DENIED
        return self._reply(run.code, _check_line(q, short=True), rc, qid=qid)

    def requestable(self) -> list[tuple[str, str]]:
        """``(<ext>.<tool>, description)`` of every requestable tool (the shim's ``--help``)."""
        if self.requests is None:
            return []
        return [(f"{s.extension}.{s.name}", s.description) for s in self.requests.requestable()]

    def _not_requestable(self, name: str) -> Reply:
        names = [n for n, _d in self.requestable()]
        if not names:
            return Reply(NO_REQUESTS, EXIT_USAGE)
        return Reply(
            f"Not requestable: {name}. You may request: {', '.join(names)} "
            "(`resonant request --help`).",
            EXIT_USAGE,
        )

    async def _request(
        self, run: Run, req: ToolRequest, gone: asyncio.Future[None]
    ) -> Reply | None:
        """``resonant request`` (module docstring): refused before anything is asked, or a
        request row with the gate call in the background, waited for like a check."""
        if self.requests is None:
            return Reply(NO_REQUESTS, EXIT_USAGE)
        spec = self.requests.find(req.extension, req.tool)
        if spec is None:
            return self._not_requestable(req.name)
        try:
            args = self.requests.fit_args(spec, req.args)
        except ValueError as e:
            return Reply(f"Usage error: {e}.", EXIT_USAGE)
        target = action_target(args)
        key = (run.code, req.extension, req.tool, json.dumps(args, sort_keys=True))
        entry = self._requests.get(key)
        if entry is None:
            if len(qs.open_for_run(self.conn, run.code, "request")) >= MAX_OPEN_REQUESTS:
                return self._reply(run.code, REQUESTS_BUSY, EXIT_BUSY)  # nothing was asked
            text = f"{req.name} {target}"
            q = qs.ask(self.conn, run.code, "request", text, at=self.clock())
            with atomic(self.conn):
                audit(self.conn, "run.request", run=run.code, question_id=q.id,
                      extension=req.extension, tool=req.tool)  # fmt: skip
            await self.events.emit(WorkerEvent("request", run.code, text, False, q.asked_at, q.id))
            task = asyncio.ensure_future(self._fulfil(q.id, run, spec, args, req.reason))
            entry = (q.id, task)
            self._requests[key] = entry
            task.add_done_callback(lambda _t, k=key: self._requests.pop(k, None))
        qid, task = entry
        decided = asyncio.ensure_future(asyncio.shield(task))
        try:
            await asyncio.wait({decided, gone}, timeout=self.block_s,
                               return_when=asyncio.FIRST_COMPLETED)  # fmt: skip
        finally:
            decided.cancel()
        q = qs.get(self.conn, qid)
        assert q is not None
        if q.status == "open":
            qs.defer(self.conn, qid)
            q = qs.get(self.conn, qid)
            assert q is not None
        if q.status == "open":
            return None if gone.done() else self._reply(run.code, NO_ANSWER_YET, EXIT_PENDING)
        if q.status == "cancelled":
            return Reply(RUN_OVER, EXIT_UNREACHABLE)
        if gone.done():
            return None
        done = task.result() if task.done() and not task.cancelled() else None
        ok = q.status == "answered" and done is not None and done.ok
        return self._reply(run.code, q.answer or REQUEST_TIMEOUT, EXIT_OK if ok else EXIT_DENIED,
                           qid=qid)  # fmt: skip

    async def _fulfil(
        self, qid: int, run: Run, spec: ToolSpec, args: dict[str, Any], reason: str
    ) -> Fulfilled | None:
        """The gate call for one request; its result recorded (and the run woken) when it
        comes. None when it failed unexpectedly (the worker is told it didn't run)."""
        assert self.requests is not None
        code = run.code

        def approval(approval_id: str) -> None:
            qs.set_approval(self.conn, qid, approval_id)

        def ran(did: str) -> None:
            record_did(self.conn, code, did)

        try:
            done: Fulfilled | None = await self.requests.fulfil(
                run, qid, spec, args, reason, on_approval=approval, on_ran=ran
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("worker request failed", extra={"run": code})
            done = None
        text = REQUEST_FAILED if done is None else done.text
        with atomic(self.conn):
            audit(self.conn, "run.request_done", run=code, question_id=qid,
                  ok=done is not None and done.ok)  # fmt: skip
        if qs.answer(self.conn, qid, text, at=self.clock()):
            self._notify(code, qid)
        return done

    @staticmethod
    def _check_text(system: str, action: str, req: Check, *, daemon: bool = False) -> str:
        # A daemon-made check reads "<action> on <system> (asked by Resonant): …". A worker's
        # can't: its system is a slug (no spaces), so ": " always follows it directly.
        by = " (asked by Resonant)" if daemon else ""
        text = f"{action} on {system}{by}: {req.what}"
        if req.irreversible:
            text += " (irreversible)"
        if req.cost_usd > 0:
            text += f" (costs ${req.cost_usd:g})"
        return text

    def find_check(self, code: str, req: Check) -> qs.Question | None:
        """The latest daemon-made check row of ``code`` for exactly this check, or None. A
        check the worker asked itself (``resonant check``) never matches."""
        text = self._check_text(slug(req.system), slug(req.action), req, daemon=True)
        found = [q for q in qs.for_run(self.conn, code) if q.kind == "check" and q.question == text]
        return max(found, key=lambda q: q.id, default=None)

    async def request_check(self, run: Run, req: Check) -> qs.Question:
        """A check the daemon makes for a run itself (EM-7: ``external_pr`` before a fork
        run's upstream PR), with the lifecycle of a worker's ``resonant check``: a check row,
        the decision in the background, the run woken when it comes, closed by
        ``ask_timeout``, a restart or the run ending. Joins an open one for the same check.
        Returns the row as it stands (already answered when a rule decided at once). Without
        ``trust`` the row is answered ``denied`` (fail closed)."""
        system, action = slug(req.system), slug(req.action)
        if ANY in (system, action):
            raise ValueError("name one system and one action, not *")
        key = (run.code, system, action, req.irreversible, req.cost_usd, req.what, "daemon")
        entry = self._checks.get(key)
        if entry is None:
            text = self._check_text(system, action, req, daemon=True)
            q = qs.ask(self.conn, run.code, "check", text, at=self.clock())
            if self.trust is None:
                qs.answer(self.conn, q.id, CHECK_DENIED, at=self.clock())
                return qs.get(self.conn, q.id) or q
            await self.events.emit(WorkerEvent("check", run.code, text, False, q.asked_at, q.id))
            task = asyncio.ensure_future(self._decide(q.id, run.code, system, action, req))
            entry = (q.id, task)
            self._checks[key] = entry
            task.add_done_callback(lambda _t, k=key: self._checks.pop(k, None))
        qid, task = entry
        # a rule (or the net-new defaults) may decide at once: give it a moment
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.5)
        q = qs.get(self.conn, qid)
        assert q is not None
        return q

    async def _decide(self, qid: int, code: str, system: str, action: str, req: Check) -> None:
        """The trust decision for one check; recorded (and the run woken) when it comes."""
        assert self.trust is not None
        try:
            answer = await self.trust.request_check(
                code, system, action, irreversible=req.irreversible, cost_usd=req.cost_usd,
                what=req.what,
            )  # fmt: skip
        except asyncio.CancelledError:
            raise
        except ValueError:
            answer = CHECK_DENIED
        except Exception:
            log.exception("trust check failed", extra={"run": code})
            answer = CHECK_DENIED
        with atomic(self.conn):
            audit(self.conn, "run.check", run=code, system=system, verb=action, answer=answer)
        recorded = {"ok": CHECK_OK, "busy": CHECK_BUSY, "handled": CHECK_HANDLED}.get(
            answer, CHECK_DENIED
        )
        if qs.answer(self.conn, qid, recorded, at=self.clock()):
            self._notify(code, qid)

    async def _wait_for(self, event: asyncio.Event, gone: asyncio.Future[None]) -> None:
        waiter = asyncio.ensure_future(event.wait())
        try:
            await asyncio.wait({waiter, gone}, timeout=self.block_s,
                               return_when=asyncio.FIRST_COMPLETED)  # fmt: skip
        finally:
            waiter.cancel()

    def _waiter(self, qid: int) -> asyncio.Event:
        return self._waiters.setdefault(qid, asyncio.Event())

    def _reply(self, code: str, text: str, exit: int, *, qid: int | None = None) -> Reply:
        """``text`` plus what the session hasn't seen (earlier answers, owner messages). All
        of it, and question ``qid``, is marked delivered once the reply is written."""
        answers = [q for q in qs.undelivered(self.conn, code) if q.id != qid]
        messages = qs.pending_messages(self.conn, code)
        parts = [text, *(_delivery_line(q) for q in answers)]
        parts += [f"Message from the owner: {m.text}" for m in messages]

        def sent() -> None:
            now = self.clock()
            for q in ([] if qid is None else [qid]) + [a.id for a in answers]:
                qs.mark_delivered(self.conn, q, at=now)
            qs.mark_messages_delivered(self.conn, [m.id for m in messages], at=now)

        return Reply("\n\n".join(parts), exit, on_sent=sent)

    # -- the owner's side (EM-5's API) -------------------------------------------------------

    def open_questions(self) -> list[OpenQuestion]:
        """Every open ``resonant ask`` of an active run, oldest first."""
        return [
            OpenQuestion(q.id, q.run_code, q.question, q.options, q.asked_at, q.urgent)
            for q in qs.open_asks(self.conn)
        ]

    def answer_question(
        self, run_code: str, text: str, *, question_id: int | None = None
    ) -> Relayed:
        """The owner's answer to the run's oldest open question (or exactly question
        ``question_id``: the one the owner was shown, so an answer can't land on a newer
        question). Delivered to a CLI call still waiting, else on the session's next turn
        (the run resumes if it was waiting)."""
        text = text.strip()
        if not text:
            raise RelayRefused("An answer needs some text.")
        run = runs.get(self.conn, run_code)
        if run is None:
            raise RelayRefused(f"No run {run_code}.")
        if not run.active:
            raise RelayRefused(f"{run.code} isn't running ({run.status}).")
        for q in qs.open_for_run(self.conn, run.code, "ask"):
            if question_id is not None and q.id != question_id:
                continue
            if qs.answer(self.conn, q.id, text, at=self.clock()):
                with atomic(self.conn):
                    audit(self.conn, "run.answer", run=run.code, question_id=q.id)
                self._pulse_question_done(run.code, q.id)
                self._notify(run.code, q.id)
                return Relayed(run.code, f"\u2192 {run.code}")
        if question_id is not None:
            raise RelayRefused(f"{run.code}'s question was already answered or timed out.")
        raise RelayRefused(f"{run.code} has no open question.")

    def deliver_message(self, run_code: str, text: str) -> Relayed:
        """An owner message for a running worker: on its next CLI reply, or its next turn (a
        run waiting for an answer resumes with it)."""
        text = text.strip()
        if not text:
            raise RelayRefused("A message needs some text.")
        run = runs.get(self.conn, run_code)
        if run is None:
            raise RelayRefused(f"No run {run_code}.")
        if not run.active:
            raise RelayRefused(f"{run.code} isn't running ({run.status}).")
        m = qs.add_message(self.conn, run.code, text, at=self.clock())
        with atomic(self.conn):
            audit(self.conn, "run.message", run=run.code, message_id=m.id)
        self._wake(run, f"message:{m.id}")
        return Relayed(run.code, f"\u2192 {run.code} (message)")

    def _notify(self, code: str, qid: int) -> None:
        """A question left ``open``: release the CLI calls waiting on it and wake the run."""
        if (ev := self._waiters.pop(qid, None)) is not None:
            ev.set()
        run = runs.get(self.conn, code)
        if run is not None and run.active:
            self._wake(run, f"answer:{qid}")

    # -- the run's lifecycle -------------------------------------------------------------------

    def resume_text(self, code: str) -> str | None:
        """What the session hasn't seen (answers, timeouts, owner messages), marked delivered
        now: the prompt of its next turn. None when there is nothing."""
        now = self.clock()
        parts = [_delivery_line(q) for q in qs.take_answers(self.conn, code, at=now)]
        parts += [f"Message from the owner: {m.text}"
                  for m in qs.take_messages(self.conn, code, at=now)]  # fmt: skip
        if not parts:
            return None
        return "\n\n".join(parts)

    def live_delivery(self, code: str, *, turn_end: bool) -> tuple[str, Callable[[], None]] | None:
        """What to write into the run's live session now (RC-1), and the callback that marks
        it delivered once written; None when there is nothing. Mid-turn (``turn_end`` False)
        only answers whose CLI call already gave up (``deferred``) go, since a call still
        waiting gets its answer in its reply; at a turn's end everything undelivered goes."""
        answers = [q for q in qs.undelivered(self.conn, code) if turn_end or q.deferred]
        messages = qs.pending_messages(self.conn, code)
        parts = [_delivery_line(q) for q in answers]
        parts += [f"Message from the owner: {m.text}" for m in messages]
        if not parts:
            return None

        def sent() -> None:
            now = self.clock()
            for q in answers:
                qs.mark_delivered(self.conn, q.id, at=now)
            qs.mark_messages_delivered(self.conn, [m.id for m in messages], at=now)

        return "\n\n".join(parts), sent

    def has_deliveries(self, code: str) -> bool:
        return bool(qs.undelivered(self.conn, code) or qs.pending_messages(self.conn, code))

    def time_out_due(self, code: str) -> None:
        """Open questions past ``ask_timeout`` get their timeout text instead of an answer."""
        now = self.clock()
        for q in qs.open_for_run(self.conn, code):
            if q.asked_at + self.ask_timeout > now:
                continue
            if q.kind == "request" and self._approved(q) and self._in_flight(q.id):
                continue  # approved and running now: its result lands, not a timeout
            text = {"ask": ASK_TIMEOUT, "request": REQUEST_TIMEOUT}.get(q.kind, CHECK_TIMEOUT)
            if qs.time_out(self.conn, q.id, text, at=now):
                with atomic(self.conn):
                    audit(self.conn, "run.ask_timeout", run=code, question_id=q.id)
                if q.kind == "ask":
                    self._pulse_question_done(code, q.id)
                    self._tell_timed_out(code, q)
                self._stop_check(q.id)
                if (ev := self._waiters.pop(q.id, None)) is not None:
                    ev.set()

    def _tell_timed_out(self, code: str, q: qs.Question) -> None:
        """PER-264: text the requester that the question timed out, in the run's thread, in
        the background (``time_out_due`` is called where nothing may be awaited). Deduped per
        question; a failed send is logged, never raised."""
        run = runs.get(self.conn, code)
        if run is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        text = question_timed_out_text(code, q.question, redactor=self._redactor_for(code))

        async def send() -> None:
            try:
                await send_run(self.channel, self.conn, run, text,
                               dedupe_key=f"run:{code}:ask_timeout:{q.id}")  # fmt: skip
            except ChannelError as e:
                log.warning("question timeout not texted", extra={"run": code, "reason": str(e)})

        job = loop.create_task(send())
        self._sends.add(job)
        job.add_done_callback(self._sends.discard)

    def wait_until(self, code: str) -> datetime | None:
        """When the run's earliest open question times out; None when none is open."""
        open_qs = qs.open_for_run(self.conn, code)
        return min((q.asked_at + self.ask_timeout for q in open_qs), default=None)

    def close_run(self, code: str) -> None:
        """The run ended: its open questions are closed and any decision in flight dropped."""
        open_asks = qs.open_for_run(self.conn, code, "ask")
        qs.cancel_open(self.conn, code)
        for q in open_asks:
            self._pulse_question_done(code, q.id)
        for key, (qid, task) in [*self._checks.items(), *self._requests.items()]:
            if key[0] == code:
                task.cancel()
                if (ev := self._waiters.pop(qid, None)) is not None:
                    ev.set()
        for q in qs.for_run(self.conn, code):
            if (ev := self._waiters.pop(q.id, None)) is not None:
                ev.set()

    def startup(self) -> None:
        """Daemon start: no CLI call survived, so open asks are deferred (the run waits for
        them) and open checks, whose decision was in this process, are closed with
        ``RESTARTED`` (their approvals expired, so a late yes doesn't look accepted)."""
        qs.defer_all(self.conn)
        now = self.clock()
        for row in self.conn.execute(
            "SELECT id, run_code FROM run_questions WHERE status = 'open' AND kind = 'check'"
        ).fetchall():
            qs.time_out(self.conn, row["id"], RESTARTED, at=now)
            run = runs.get(self.conn, row["run_code"])
            if run is not None and run.task_id is not None:
                self.conn.execute(
                    "UPDATE approvals SET status = 'expired', decided_at = ? WHERE task_id = ?"
                    " AND tool = ? AND status = 'pending'",
                    (now.isoformat(), run.task_id, CHECK_TOOL),
                )
        # PER-296: a request's gate call was in this process too: closed, its approval expired
        from resonant.runners.worker_requests import close_stale_tasks

        close_stale_tasks(self.conn)
        for q in qs.open_requests(self.conn):
            lost = MAY_HAVE_RUN.format(why="Resonant restarted")
            qs.time_out(self.conn, q.id, lost if self._approved(q) else REQUEST_RESTARTED, at=now)
            if q.approval_id is not None:
                with atomic(self.conn):
                    ap.expire_one(self.conn, q.approval_id, now, reason="restarted")

    async def aclose(self) -> None:
        tasks: list[asyncio.Task[Any]] = [t for _qid, t in self._checks.values()]
        tasks += [t for _qid, t in self._requests.values()]
        tasks += list(self._sends)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _approved(self, q: qs.Question) -> bool:
        """A request whose approval was given (its tool may be running, or may have run)."""
        a = ap.get_approval(self.conn, q.approval_id) if q.approval_id else None
        return a is not None and a.status == "approved"

    def _in_flight(self, qid: int) -> bool:
        return any(q == qid and not t.done() for q, t in self._requests.values())

    def _stop_check(self, qid: int) -> None:
        for _key, (q, task) in [*self._checks.items(), *self._requests.items()]:
            if q == qid:
                task.cancel()


def _self_op_did(op: str, result: dict[str, Any]) -> str | None:
    """A restart or update that went through, as a side effect (code-built from the ops
    result); None for an update with nothing new."""
    if result.get("restarting"):
        if op == "update":
            return f"updated Resonant {result.get('old')} -> {result.get('new')}"
        commit = result.get("commit")
        return "restarted Resonant" + (f" ({commit})" if isinstance(commit, str) and commit else "")
    if op == "update" and result.get("synced") is False:
        return f"pulled Resonant to {result.get('new')}; uv sync failed, not restarted"
    return None


def question_item_key(code: str, qid: int) -> str:
    """The core pulse item of one open question: ``question/r4-12``."""
    return f"question/{code.lower()}-{qid}"


def _requester(conn: sqlite3.Connection, code: str) -> str | None:
    run = runs.get(conn, code)
    return None if run is None else run.requester


def _answered_twin(
    conn: sqlite3.Connection, code: str, req: Ask, now: datetime
) -> qs.Question | None:
    """The run's last ask, when it is this same question (and options), answered, and either
    not yet delivered or answered within ``TWIN_S``: a retry. An older answer, or one from
    before another question, is not reused: asking again then asks the owner again, so an
    earlier yes can't stand in for a later decision."""
    asks = [q for q in qs.for_run(conn, code) if q.kind == "ask"]
    if not asks:
        return None
    last = asks[-1]
    if last.status != "answered" or (last.question, last.options) != (req.question, req.options):
        return None
    fresh = last.answered_at is not None and now - last.answered_at <= timedelta(seconds=TWIN_S)
    return last if last.delivered_at is None or fresh else None


def _answer_line(q: qs.Question) -> str:
    if q.status == "timed_out":
        return q.answer or ASK_TIMEOUT
    return f"The owner answered: {q.answer}"


def _check_line(q: qs.Question, *, short: bool = False) -> str:
    if q.status == "timed_out":
        return q.answer or CHECK_TIMEOUT
    if q.answer == CHECK_OK:
        return "ok" if short else f"Your check ({clip(q.question, 200)}) is ok: go ahead."
    if q.answer == CHECK_BUSY:
        return BUSY if short else f"Your check ({clip(q.question, 200)}) wasn't asked. {BUSY}"
    if q.answer == CHECK_HANDLED:
        return HANDLED if short else f"Your check ({clip(q.question, 200)}) wasn't asked. {HANDLED}"
    denied = "denied: don't do it. Find another way, or stop and say why in your summary."
    return denied if short else f"Your check ({clip(q.question, 200)}) was {denied}"


def _delivery_line(q: qs.Question) -> str:
    """An answer the session gets after the CLI call that asked has returned."""
    if q.kind == "check":
        return _check_line(q)
    if q.kind == "request":
        return f"Your request ({clip(q.question, 200)}): {q.answer or REQUEST_TIMEOUT}"
    if q.status == "timed_out":
        return f"Your question {_quote(q.question)}: {q.answer or ASK_TIMEOUT}"
    return f"The owner answered your question {_quote(q.question)}: {q.answer}"
