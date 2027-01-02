"""The swarm engine (PER-390): one decision starts a group of Claude workers with a shared
goal and shared caps, runs them without asking the owner anything, and stops them at the
first cap.

A swarm is a row (``store/swarms.py``) and one loop task (kind ``swarm``, this runner), whose
step ticks it every ``swarm.tick_s``: the task is what a daemon restart resumes, with the
budget the row kept. Its members are normal runs (``ClaudeRunner.start_run`` with
``swarm_id``, ``role="explorer"``, the explorer model, ``repo=swarm.repo``, on branch
``swarm/<G>/<R>`` and the swarm's remaining time as their ``max_seconds``). The runner calls
back (``runners.claude.SwarmHooks``): :meth:`admit` before a member's step, :meth:`parked`
while one works, :meth:`on_member_limit` when one hits a usage limit, :meth:`on_member_end`
when one ends; and :meth:`on_usage` with every token delta (``ClaudeRunner.on_usage``).

Lifecycle: ``pending`` (made; its first step asks the lead model for the angles and starts the
members), ``running``, ``paused`` (``usage_reset``: a member hit a usage limit; every member
parks, frees its slot, and resumes after the reset), ``concluding`` (a cap was hit:
``stop_reason`` names it and the members are stopped the way ``cancel_run`` stops a run, with
reason ``swarm cap``), then ``done`` once no member is active and its conclude step has run
(PER-394, ``swarm/conclude.py``: verify, synthesize, publish, report; without a concluder, one
code-built end line). ``cancelled`` by :meth:`cancel` (``/cancel G3``, ``cancel_swarm``, or its
task cancelled): its members stop, and the conclude step still publishes what exists and sends
the report (code steps only; the swarm's task stays to drive it). The swarm says two things:
its start line (the tool's reply) and its report; its members say nothing.

PER-394, the reserve: with a concluder, explorers stop early (``caps.explore_hit``: a tenth of
the token cap or 15 minutes of a time cap left) so the conclude step has budget; a member's
own time is the swarm's time less that reserve.

Plan state (the angles and each member's angle) is in kv ``swarm.plan:<code>``, so it
survives a restart; failures are counted from the members' rows, never stored.

The allow-swarm switch (PER-391, ``swarm/switch.py``): a swarm runs only while
``swarm.enabled`` and kv ``swarm_allowed`` are both true (:meth:`allowed`). :meth:`set_allowed`
flips it. Off: every ``running`` swarm moves to ``paused`` with ``pause_reason='switch_off'``;
its members stop after their current step (``parked`` answers for them too; the runner stops a
session only between tool calls, so a long command finishes first) and keep their sessions, so
they resume with ``--resume``; queued members wait (``admit``); a pending swarm isn't launched
(no planner call) and a new one is made pending ("G4 is queued; swarm research is off").
Active time stops counting while paused; ``stop_at`` is wall clock and doesn't: a swarm whose
end passed while the switch was off concludes when it is turned back on. On: paused swarms
resume in start order (their waiting members' tasks are woken) within the member slots, and
pending swarms launch.

Paused for both reasons: the row holds one ``pause_reason``, so the switch wins it
(``switch_off`` while the switch is off) and the usage reset stays in the plan's ``wake``. Each
tick reconciles the row with both: the swarm resumes only when the switch is on and ``wake``
has passed (``usage_reset`` while only the reset is left). The kill switch (``paused``) still
wins over all of this: the runner holds every run while it is engaged.

PER-392, the driven architectures (``lead``, ``board``; ``archs/__init__.py``): while a swarm
runs, each tick asks the architecture (``advance``) with the whole swarm, saves the state it
keeps in the plan (``state``) and then starts or resumes what it returned; each start or resume
that went through counts one turn for its slot (``turns``), so nothing is started twice or
lost across a crash or a pause. A member is resumed with ``ClaudeRunner.resume_member`` (same
run, session, worktree and branch); a lead or sub-lead runs on the lead model. ``lead`` needs no
one-shot split (its slots are named instead). When a paused swarm resumes, the architecture
may give its parked members a new next-turn prompt (``on_resume``: a board agent gets the
posts it missed).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from zoneinfo import ZoneInfo

from resonant import killswitch
from resonant.config import SwarmConfig
from resonant.gateway.channel import Channel, ChannelError, thread_of
from resonant.loop.types import (
    PRIORITY_OWNER,
    Done,
    Fail,
    NewTask,
    StepContext,
    StepOutcome,
    Task,
    Wait,
)
from resonant.runner.workspace import slugify
from resonant.runners import status
from resonant.runners.claude import Cancelled, Refused, Started
from resonant.runners.metering import Usage
from resonant.store import repos as repo_store
from resonant.store import runs as runs_store
from resonant.store import swarms as swarms_store
from resonant.store import tasks as task_store
from resonant.store.audit import audit
from resonant.store.db import atomic, kv_get, kv_set, utcnow
from resonant.store.runs import Run
from resonant.store.swarms import Swarm
from resonant.swarm import archs, caps, files, prompts, switch
from resonant.swarm import args as swarm_args
from resonant.swarm import score as scoring
from resonant.swarm.archs import Driven, MemberSpec, SwarmView, tournament
from resonant.swarm.archs.independent import MAX_FAILS, failed
from resonant.swarm.conclude import Concluder
from resonant.swarm.planner import Planner, fallback_angles
from resonant_sdk import Event

if TYPE_CHECKING:
    from resonant.runners.claude import Admission, ClaudeRunner

log = logging.getLogger(__name__)

NAME = "swarm"
TASK_KIND = "swarm"
PLAN_KV = "swarm.plan:"  # + code -> {angles, angle_of, dropped, last_tick, wake, turns, state,
#                                      starting, stop_outside}
CAP_REASON = "swarm cap"  # a member stopped by its swarm's cap (cancel_run's reason)
CANCEL_REASON = "swarm cancelled"
TASK_CHECK_S = 5.0  # a live member looks at its swarm's task this often
MAX_STEP_S = 600.0  # the first step asks the planner and starts every member
MEMBERS_PER_AGENT = 10  # a swarm starts at most this many runs per agent in all
ENABLE_HOW = (
    "Swarms are off here. To turn them on, set swarm.enabled: true in ~/.resonant/config.yaml "
    "and restart Resonant."
)
NOT_RUNNING = "The Claude runner isn't running, so swarms can't start."
# PER-391: how long a member held by the switch waits before it asks again (turning the switch
# on wakes it at once, ``set_allowed``)
HOLD_S = 300.0
POSTS_READ = 10_000  # PER-392: the board posts a driven architecture sees at most
WRAP_UP_TICKS = 720  # PER-394: a cancelled swarm whose task is gone: ticks its wrap-up gets
MIN_SCORE_S = 10.0  # PER-395: less time left for a scoring run: the cap is near, none starts


@dataclass(frozen=True)
class SwarmStarted:
    code: str
    text: str


@dataclass(frozen=True)
class SwarmRefused:
    reason: str


@dataclass(frozen=True)
class SwitchResult:
    """PER-391: what :meth:`SwarmEngine.set_allowed` did: the switch now, whether it moved,
    the swarms it paused or resumed, and the one-line reply."""

    allowed: bool
    changed: bool
    swarms: list[str]
    text: str


@dataclass
class _Plan:
    angles: list[str] = field(default_factory=list[str])
    angle_of: dict[str, int] = field(default_factory=dict[str, int])
    dropped: list[int] = field(default_factory=list[int])
    last_tick: str | None = None
    wake: str | None = None
    turns: dict[str, int] = field(default_factory=dict[str, int])  # PER-392: per slot
    state: dict[str, Any] = field(default_factory=dict[str, Any])  # PER-392: a driven arch's
    # PER-398: the start being awaited ({slot, resume, task}), saved before the await
    starting: dict[str, Any] | None = None
    # PER-398: ``stop_reason`` quotes a member (a lead's ``done`` reason): outside text
    stop_outside: bool = False

    @classmethod
    def of(cls, raw: Any) -> _Plan:
        if not isinstance(raw, dict):
            return cls()
        d = cast(dict[str, Any], raw)
        angles = [a for a in cast(list[Any], d.get("angles") or []) if isinstance(a, str)]
        raw_of = cast(dict[str, Any], d.get("angle_of") or {})
        angle_of = {k: v for k, v in raw_of.items() if isinstance(v, int)}
        dropped = [i for i in cast(list[Any], d.get("dropped") or []) if isinstance(i, int)]
        tick, wake = d.get("last_tick"), d.get("wake")
        raw_turns = cast(dict[str, Any], d.get("turns") or {})
        turns = {k: v for k, v in raw_turns.items() if isinstance(v, int)}
        state, starting = d.get("state"), d.get("starting")
        return cls(angles, angle_of, dropped, tick if isinstance(tick, str) else None,
                   wake if isinstance(wake, str) else None, turns,
                   cast(dict[str, Any], state) if isinstance(state, dict) else {},
                   cast(dict[str, Any], starting) if isinstance(starting, dict) else None,
                   d.get("stop_outside") is True)  # fmt: skip

    def json(self) -> dict[str, Any]:
        return {"angles": self.angles, "angle_of": self.angle_of, "dropped": self.dropped,
                "last_tick": self.last_tick, "wake": self.wake, "turns": self.turns,
                "state": self.state, "starting": self.starting,
                "stop_outside": self.stop_outside}  # fmt: skip


def _at(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


class SwarmEngine:
    """The swarm loop runner and the runner's ``SwarmHooks`` (module docstring).

    ``runner`` finds the Claude runner at call time (it is built after the tools, like the
    tools find it through ``components.runners``). ``planner`` splits a goal into angles
    (``swarm/planner.py``; tests pass a fake). ``create_task`` and ``cancel_task`` are the
    loop's (``Loop.create_task``, ``Loop.cancel``)."""

    name = NAME
    uses_claude_slot = False
    max_step_s: float | None = MAX_STEP_S

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        cfg: SwarmConfig,
        runner: Callable[[], ClaudeRunner | None],
        channel: Channel,
        planner: Planner,
        create_task: Callable[[NewTask], str],
        cancel_task: Callable[[str], bool] | None = None,
        wake_task: Callable[[str], bool] | None = None,
        timezone: str = "UTC",
        clock: Callable[[], datetime] = utcnow,
        tick_s: float | None = None,
        concluder: Concluder | None = None,
        scorer: scoring.Scorer | None = None,
    ) -> None:
        self.conn = conn
        self.cfg = cfg
        self._runner = runner
        self.channel = channel
        self.planner = planner
        self._create_task = create_task
        self._cancel_task = cancel_task
        self._wake_task = wake_task  # PER-391: ``Loop.wake``
        self.tz = ZoneInfo(timezone)
        self.clock = clock
        self.tick_s = tick_s if tick_s is not None else cfg.tick_s
        self._locks: dict[str, asyncio.Lock] = {}
        self._parked: dict[str, datetime] = {}  # swarm -> until when it waits for a reset
        self._stopping: set[str] = set()  # swarms with a stop in flight (from on_usage)
        self._task_checked: dict[str, float] = {}  # swarm -> when its task was last looked at
        self._background: set[asyncio.Task[Any]] = set()
        self.concluder = concluder  # PER-394: None: a code-built end line, no reserve
        # PER-395: a tournament's scoring, one background job per swarm at a time
        self.scorer: scoring.Scorer = scorer or scoring.TreeScorer(conn, runner, cfg.repo)
        self._scoring: dict[str, asyncio.Task[None]] = {}

    # -- starting ----------------------------------------------------------------------------

    def until_of(self, text: str) -> datetime:
        """``until`` in UTC: ``HH:MM`` local (earlier than now: tomorrow) or an ISO time;
        ``ValueError`` with a short reason otherwise."""
        return swarm_args.until(text, self.clock(), self.tz)

    def member_slots(self) -> int:
        """Members that may work at once over every swarm (``caps.member_slots``)."""
        runner = self._runner()
        return caps.member_slots(self.cfg.max_slots, runner.max_runs if runner else 0)

    def allowed(self) -> bool:
        """PER-391: swarms may run: ``swarm.enabled`` and the switch (kv ``swarm_allowed``)."""
        return self.cfg.enabled and switch.is_allowed(self.conn)

    async def start(
        self,
        goal: str,
        principal: str,
        *,
        arch: str | None = None,
        agents: int | None = None,
        for_minutes: int | None = None,
        until: datetime | None = None,
        tokens: int | None = None,
        usd: float | None = None,
        score_cmd: str | None = None,
        direction: str | None = None,
        holdout: Sequence[str] = (),
        score_runs: int | None = None,
        channel_ref: Mapping[str, Any] | None = None,
        outside: bool = False,
    ) -> SwarmStarted | SwarmRefused:
        """Make a swarm and its task, or say why not in one line. Omitted caps take the
        configured defaults (the time default only when neither ``for_minutes`` nor ``until``
        is given). ``until`` is UTC. One decision: the members it starts are the engine's, not
        side effects of the asking task. ``outside`` (PER-398): the goal came from outside
        text (a tainted task, or a member's words): the swarm's task is marked tainted, so
        the remote dashboard shows its goal as outside text. PER-395: ``tournament`` needs
        ``score_cmd`` (with ``direction``, ``holdout`` and ``score_runs``, which only it
        takes)."""
        goal = " ".join(goal.split())
        if not self.cfg.enabled:
            return SwarmRefused(ENABLE_HOW)
        if not goal:
            return SwarmRefused("What should the swarm work on? Give it a goal.")
        if len(goal) > prompts.GOAL_MAX:
            return SwarmRefused(f"That goal is too long (at most {prompts.GOAL_MAX} characters).")
        if arch is None and score_cmd:  # PER-395: a scoring command asks for a tournament
            arch = "tournament"
        chosen, note = archs.resolve(arch or self.cfg.default_arch, asked=arch is not None)
        if archs.get(chosen) is None:
            return SwarmRefused(archs.NOT_AVAILABLE.format(arch=chosen))
        n = agents if agents is not None else self.cfg.default_agents
        if n > self.cfg.max_agents:
            return SwarmRefused(
                f"At most {self.cfg.max_agents} agents in a swarm (swarm.max_agents); "
                f"you asked for {n}."
            )
        if n < 1:
            return SwarmRefused("A swarm needs at least 1 agent.")
        if chosen == "lead" and n < 2:
            return SwarmRefused("A lead swarm needs at least 2 agents: a lead and an explorer.")
        setup = self._tournament_setup(chosen, score_cmd, direction, holdout, score_runs)
        if isinstance(setup, SwarmRefused):
            return setup
        score_cmd = " ".join(score_cmd.split()) if score_cmd and setup is not None else None
        runner = self._runner()
        if runner is None:
            return SwarmRefused(NOT_RUNNING)
        if self._paused():
            return SwarmRefused("Resonant is paused. /resume first.")
        if self.member_slots() < 1:
            return SwarmRefused(
                "No worker slots are left for swarm members: they never take the last "
                f"{caps.FREE_FOR_RUNS} (raise claude.max_concurrent)."
            )
        for model in (self.cfg.explorer_model, self.cfg.lead_model):
            if model not in runner.worker_models:
                return SwarmRefused(
                    f"The swarm's model {model!r} isn't in claude.worker_models "
                    f"({', '.join(runner.worker_models)})."
                )
        if repo_store.find(self.conn, self.cfg.repo) is None:
            return SwarmRefused(
                f"The research repo {self.cfg.repo!r} isn't registered: add it with "
                f"/repo add <owner/name> as {self.cfg.repo}."
            )
        if (why := await runner.swarm_ready()) is not None:
            return SwarmRefused(why)
        minutes = for_minutes
        if minutes is None and until is None:
            minutes = self.cfg.default_minutes
        now = self.clock()
        slug = f"{now.astimezone(self.tz).date().isoformat()}-{slugify(goal)}"
        swarm = swarms_store.create(
            self.conn,
            principal=principal,
            goal=goal,
            arch=cast(swarms_store.Arch, chosen),
            max_agents=n,
            slug=slug,
            max_seconds=None if minutes is None else minutes * 60,
            stop_at=until,
            max_tokens=tokens if tokens is not None else self.cfg.default_tokens,
            max_usd=usd if usd is not None else self.cfg.default_usd,
            explorer_model=self.cfg.explorer_model,
            lead_model=self.cfg.lead_model,
            score_cmd=score_cmd,
            channel_ref=channel_ref,
        )
        spec = NewTask(
            kind=TASK_KIND,
            runner=NAME,
            priority=PRIORITY_OWNER,
            principal=principal,
            channel_ref=None if channel_ref is None else dict(channel_ref),
            checkpoint={"swarm": swarm.code, **({"tainted": True} if outside else {})},
            title=f"swarm {swarm.code}",
        )
        task_id = self._create_task(spec)
        with atomic(self.conn):
            swarms_store.set_task(self.conn, swarm.code, task_id)
            audit(self.conn, "swarm.start", swarm=swarm.code, task_id=task_id, agents=n,
                  arch=chosen, requested_by=principal)  # fmt: skip
        state: dict[str, Any] = {}
        if setup is not None:  # PER-395: what the tournament keeps for the whole swarm
            where = str(runner.tournament_dir(swarm.code))
            state["setup"] = replace(setup, dir=where).json()
        self._save(swarm.code, _Plan(last_tick=now.isoformat(), state=state))
        text = prompts.caps_text(swarm.max_seconds, swarm.stop_at, swarm.max_tokens,
                                 swarm.max_usd, self.tz)  # fmt: skip
        if note is not None:  # the configured default isn't available yet: said in the log
            log.info("swarm arch fallback", extra={"swarm": swarm.code, "why": note})
        if not self.allowed():  # PER-391: made pending; it launches when the switch is on
            return SwarmStarted(swarm.code, prompts.queued_line(swarm.code, n, chosen, text))
        return SwarmStarted(swarm.code, prompts.start_line(swarm.code, n, chosen, text))

    def _tournament_setup(
        self,
        arch: str,
        score_cmd: str | None,
        direction: str | None,
        holdout: Sequence[str],
        score_runs: int | None,
    ) -> tournament.Setup | SwarmRefused | None:
        """PER-395: a tournament's setup, or why it is refused (no scoring command, a bad
        option); None for any other architecture (refused if it was given their options)."""
        given = score_cmd is not None or direction is not None or holdout or score_runs
        if arch != "tournament":
            if given:
                return SwarmRefused(
                    "score=, direction=, holdout= and score_runs= are for arch=tournament."
                )
            return None
        if score_cmd is None or not score_cmd.strip():
            return SwarmRefused(tournament.NEEDS_SCORE)
        if len(score_cmd) > tournament.SCORE_MAX:
            return SwarmRefused(
                f"That scoring command is too long (at most {tournament.SCORE_MAX} characters)."
            )
        if direction not in (None, "max", "min"):
            return SwarmRefused("direction is max (higher is better) or min (lower is better).")
        if len(holdout) > tournament.HOLDOUT_MAX:
            return SwarmRefused(f"At most {tournament.HOLDOUT_MAX} held-out paths.")
        paths: list[str] = []
        for raw in holdout:
            p = tournament.clean_path(raw)
            if p is None:
                return SwarmRefused(
                    f"{prompts.clip(raw, 60)!r} isn't a held-out path: a path relative to "
                    "the research repo's root, like bench/data."
                )
            paths.append(p)
        runs = 1 if score_runs is None else score_runs
        if not 1 <= runs <= tournament.SCORE_RUNS_MAX:
            return SwarmRefused(f"score_runs is 1 to {tournament.SCORE_RUNS_MAX}.")
        t = self.cfg.tournament
        return tournament.Setup(
            direction="min" if direction == "min" else "max",
            holdout=tuple(dict.fromkeys(paths)),
            score_runs=runs,
            k=t.candidates_per_agent,
            keep=t.keep,
            patience=t.patience,
            timeout_s=t.score_timeout_s,
        )

    # -- the loop runner ---------------------------------------------------------------------

    async def step(self, task: Task, events: list[Event], ctx: StepContext) -> StepOutcome:
        code = task.checkpoint.get("swarm")
        swarm = swarms_store.get(self.conn, code) if isinstance(code, str) else None
        if swarm is None:
            return Fail("swarm not found")
        if swarm.state == "pending" and self.allowed():  # PER-391: held while the switch is off
            await self._launch(swarm)
        await self.tick(swarm.code)
        await self._sweep(swarm.code)
        now = swarms_store.get(self.conn, swarm.code)
        checkpoint = dict(task.checkpoint)
        where = tournament.cursor(self._load(swarm.code).state)
        if swarm.arch == "tournament" and where is not None:  # PER-395: the cursor
            checkpoint["tournament"] = where
        if now is None or (not now.active and not self._wrapping(now.code)):
            if "tournament" in checkpoint:  # its last cursor stays with the task
                return Done({"swarm": swarm.code, "state": None if now is None else now.state,
                             "tournament": checkpoint["tournament"]}, checkpoint)  # fmt: skip
            return Done({"swarm": swarm.code, "state": None if now is None else now.state})
        return Wait("resource", checkpoint,
                    self.clock() + timedelta(seconds=self.tick_s))  # fmt: skip

    async def _launch(self, swarm: Swarm) -> None:
        """The first step: the angles (one lead one-shot; the fallback on any trouble), then
        the architecture's first members."""
        async with self._lock(swarm.code):
            swarm = self._get(swarm.code)
            if swarm.state != "pending":
                return
            arch = archs.get(swarm.arch)
            assert arch is not None  # refused at start
            if isinstance(arch, Driven) and not arch.split:  # PER-392: lead plans for itself
                angles = arch.labels(swarm.max_agents)
            else:
                angles = await self.planner.angles(swarm.goal, swarm.max_agents, swarm.lead_model)
            if not angles:
                angles = fallback_angles(swarm.max_agents)
            plan = self._load(swarm.code)
            plan.angles = angles[: swarm.max_agents]
            plan.last_tick = self.clock().isoformat()
            self._save(swarm.code, plan)
            with atomic(self.conn):
                swarms_store.set_state(self.conn, swarm.code, "running")
            if isinstance(arch, Driven):
                started, why = await self._advance(self._get(swarm.code), arch)
            else:
                started, why = 0, None
                for spec in arch.plan_initial(self._view(self._get(swarm.code))):
                    code, refused = await self._start_member(self._get(swarm.code), spec)
                    started += code is not None
                    why = why or refused
            if not started:
                await self._end(swarm.code, "failed", why or "no member could start")

    async def tick(self, code: str) -> None:
        """Count the active time, resume after a usage reset, stop at a cap, start the
        members an architecture asks for, and finish a concluding swarm. Idempotent."""
        async with self._lock(code):
            swarm = swarms_store.get(self.conn, code)
            if swarm is not None and swarm.state == "cancelled" and self._wrapping(code):
                await self._maybe_finish(code)  # PER-394: a cancelled swarm's wrap-up
                return
            if swarm is None or not swarm.active or swarm.state == "pending":
                return
            if self._task_cancelled(swarm):
                await self._cancel_locked(swarm, by=None)
                return
            now = self.clock()
            self._accrue(swarm, now)
            swarm = self._get(code)
            allowed = self.allowed()
            if swarm.state == "running" and not allowed:  # PER-391: the switch is off
                self._hold(swarm)
                swarm = self._get(code)
            elif swarm.state == "paused":
                wake = _at(self._load(code).wake)
                spent = caps.spent(swarm, swarms_store.members(self.conn, code))
                past_end = self._cap(swarm, spent, now) is not None
                if allowed and (wake is None or now >= wake) and not past_end:
                    self._resume(code)  # (past a cap: it concludes below, nobody woken)
                else:  # PER-391: the switch names the pause while it is off
                    self._set_pause(swarm, "usage_reset" if allowed else "switch_off")
                swarm = self._get(code)
            # a swarm parked for a usage reset still passes its end; one the switch holds
            # concludes once the switch is back on (PER-391)
            if swarm.state == "running" or (swarm.state == "paused" and allowed):
                used = caps.spent(swarm, swarms_store.members(self.conn, code))
                cap = self._cap(swarm, used, now)
                if cap is not None:
                    self._parked.pop(code, None)
                    await self._stop_locked(swarm, cap)
                elif swarm.state == "running":
                    await self._refill(swarm)
                    # PER-398: a member parked (its run ``waiting``) just before the switch-on
                    # wake, whose task's wait wasn't recorded yet, would sleep ``HOLD_S``
                    self._wake_members(code)
            await self._maybe_finish(code)

    # -- hooks from the runner ---------------------------------------------------------------

    def on_usage(self, run: Run, delta: Usage) -> None:
        """A member's token count changed (``ClaudeRunner.on_usage``): stop its swarm at once
        when that reached a cap (the stop runs in the background)."""
        if run.swarm_id is None:
            return
        swarm = swarms_store.get(self.conn, run.swarm_id)
        if swarm is None or swarm.state != "running" or swarm.code in self._stopping:
            return
        extra = self._unaccrued(swarm, self.clock())
        used = caps.spent(swarm, swarms_store.members(self.conn, swarm.code), extra)
        cap = self._cap(swarm, used, self.clock())
        if cap is None and not self._task_cancelled(swarm):
            return
        self._stopping.add(swarm.code)
        self._spawn(self._stop(swarm.code, cap))

    def admit(self, run: Run, working: Mapping[str, str]) -> Admission:
        """Whether a member's step may start now (``runners.claude.SwarmHooks``)."""
        assert run.swarm_id is not None
        swarm = swarms_store.get(self.conn, run.swarm_id)
        concluding = self.concluder is not None and self.concluder.is_conclude_run(run)
        if swarm is None or not swarm.active or (swarm.state == "concluding" and not concluding):
            return "stop"  # (PER-394: a concluding swarm's verifier and synthesis go on)
        if self._task_cancelled(swarm):
            self._spawn(self.cancel(swarm.code))
            return "stop"
        if not self.allowed():  # PER-391: held until the switch is on (which wakes it)
            return self.clock() + timedelta(seconds=HOLD_S)
        if swarm.state == "paused":
            wake = _at(self._load(swarm.code).wake)  # fresh, not the live sessions' cache
            if wake is not None and wake > self.clock():
                self._parked[swarm.code] = wake
                return wake
            self._parked.pop(swarm.code, None)  # due: this member goes, the tick resumes it
        counts = Counter(s for c, s in working.items() if c != run.code)
        waiting = self._waiting_swarms()
        return "go" if caps.admit(swarm.code, counts, waiting, self.member_slots()) else "busy"

    def parked(self, run: Run) -> datetime | None:
        """Until when the member's swarm waits for a usage reset, else None. Asked while
        a member's session works (every poll): it also notices, now and then, that the
        swarm's task was cancelled."""
        if run.swarm_id is None:
            return None
        code = run.swarm_id.upper()
        self._check_task_soon(code)
        if not self.allowed():  # PER-391: the switch is off: stop after the current step
            return self.clock() + timedelta(seconds=HOLD_S)
        wake = self._parked.get(code)
        if wake is None:
            swarm = swarms_store.get(self.conn, code)
            if swarm is None or swarm.state != "paused":
                return None
            wake = _at(self._load(code).wake)
            if wake is None:
                return None
            self._parked[code] = wake
        return wake if wake > self.clock() else None

    def on_member_limit(self, run: Run, wake: datetime) -> None:
        """A member hit a usage limit: the whole swarm parks until ``wake`` (the latest of
        its members' resets); its active time stops counting."""
        assert run.swarm_id is not None
        swarm = swarms_store.get(self.conn, run.swarm_id)
        if swarm is None or swarm.state not in ("running", "paused"):
            return
        self._accrue(swarm, self.clock())
        plan = self._load(swarm.code)
        old = _at(plan.wake)
        if swarm.state == "paused" and old is not None and old >= wake:
            return
        plan.wake = wake.isoformat()
        self._save(swarm.code, plan)
        self._parked[swarm.code] = wake
        reason = "usage_reset" if self.allowed() else "switch_off"  # PER-391: the switch wins
        with atomic(self.conn):
            swarms_store.set_state(self.conn, swarm.code, "paused", pause_reason=reason)
            audit(self.conn, "swarm.paused", swarm=swarm.code, run=run.code,
                  wake=wake.isoformat())  # fmt: skip

    async def on_member_end(self, run: Run) -> None:
        """A member ended: the architecture may start its next member (while caps remain), a
        concluding swarm may finish. In the background: a member the engine itself stopped
        ends inside the engine's own locked call."""
        if run.swarm_id is not None:
            self._spawn(self.tick(run.swarm_id))

    # -- the switch (PER-391) ----------------------------------------------------------------

    async def set_allowed(self, allowed: bool, *, by: str, via: switch.Via) -> SwitchResult:
        """Turn swarm research on or off (``/swarm on|off``, ``set_swarm_allowed``, the
        dashboard's ``POST /api/swarm/allowed``): the flag, then every active swarm, oldest
        first. Off pauses the running ones; on resumes the paused ones (a usage reset still
        pending keeps one parked) and wakes the pending ones' tasks so they launch now."""
        if allowed and not switch.is_allowed(self.conn):
            # PER-398: before the flag: a member woken in between must not find a 24 h
            # usage wait that was the switch's (every paused swarm: one parked for a usage
            # reset and then switched off too)
            for s in swarms_store.list_active(self.conn):
                if s.state == "paused":
                    self._forgive_wait(s.code)
        changed = switch.set_allowed(self.conn, allowed, actor=by, via=via)
        moved: list[str] = []
        started: list[str] = []
        for s in swarms_store.list_active(self.conn):
            if allowed:
                await self.tick(s.code)
                after = swarms_store.get(self.conn, s.code)
                if s.state == "pending":
                    started.append(s.code)
                elif s.state == "paused" and after is not None and after.state != "paused":
                    moved.append(s.code)
                if s.task_id is not None and self._wake_task is not None:
                    self._wake_task(s.task_id)  # its next step now: a pending one launches
                continue
            async with self._lock(s.code):
                cur = swarms_store.get(self.conn, s.code)
                if cur is None or self.allowed():  # PER-398: turned back on while we waited
                    continue
                if cur.state == "running":
                    self._hold(cur)
                    moved.append(cur.code)
                elif cur.state == "paused":
                    self._set_pause(cur, "switch_off")
        text = self._switch_text(allowed, changed, moved, started)
        return SwitchResult(allowed, changed, [*moved, *started], text)

    def _switch_text(
        self, allowed: bool, changed: bool, moved: Sequence[str], started: Sequence[str] = ()
    ) -> str:
        codes = ", ".join(moved)
        if not allowed:
            head = "Swarm research is off." if changed else "Swarm research was already off."
            if moved:
                head += (f" Paused {codes}: each member stops after its current step and"
                         " resumes from there.")  # fmt: skip
            return head + " /swarm on to allow swarms again."
        head = "Swarm research is on." if changed else "Swarm research was already on."
        if not self.cfg.enabled:
            head += " Swarms are still off in the config: " + ENABLE_HOW
        else:
            if moved:
                head += f" Resuming {codes}."
            if started:
                head += f" Starting {', '.join(started)}."
        if self._paused():
            head += " Resonant is paused: nothing runs until /resume."
        return head

    def switch_line(self) -> str:
        """``/swarm status``'s first line: the switch and the member slots in use."""
        working = sum(
            1
            for s in swarms_store.list_active(self.conn)
            for m in swarms_store.members(self.conn, s.code)
            if m.status == "running"
        )
        if not self.cfg.enabled:
            state = "Swarms are off in the config (swarm.enabled)"
        else:
            state = f"Swarm research is {'on' if switch.is_allowed(self.conn) else 'off'}"
        return f"{state} · {working} of {self.member_slots()} member slots in use."

    def _hold(self, swarm: Swarm) -> None:
        """PER-391: a running swarm paused by the switch: its time counted up to now, then no
        more. Its members stop after their current step (``parked``)."""
        self._accrue(swarm, self.clock())
        with atomic(self.conn):
            if swarms_store.set_state(self.conn, swarm.code, "paused", pause_reason="switch_off"):
                audit(self.conn, "swarm.paused", swarm=swarm.code, reason="switch_off")

    def _forgive_wait(self, code: str) -> None:
        """The time a parked member waited while the switch was off isn't usage-limit waiting
        (the runner fails a run past 24 h of that, ``MAX_WAIT_S``): its wait starts again
        now, so a weekend off never costs a member its session."""
        for m in swarms_store.members(self.conn, code):
            if m.status == "waiting" and m.wait_reason == "usage_reset":
                runs_store.update(self.conn, m.code, waiting_since=self.clock())

    def _set_pause(self, swarm: Swarm, reason: swarms_store.PauseReason) -> None:
        if swarm.state == "paused" and swarm.pause_reason != reason:
            with atomic(self.conn):
                swarms_store.set_state(self.conn, swarm.code, "paused", pause_reason=reason)

    # -- stopping ----------------------------------------------------------------------------

    async def cancel(self, code: str, *, by: str | None = None) -> str:
        """Cancel a swarm and every member (``/cancel G3``): the reply, in one line."""
        code = code.upper()
        async with self._lock(code):
            swarm = swarms_store.get(self.conn, code)
            if swarm is None:
                return f"No swarm {code}."
            if not swarm.active:
                return f"{code} isn't running ({swarm.state})."
            n = await self._cancel_locked(swarm, by=by)
        return f"Cancelled {code}: stopped {n} member{'' if n == 1 else 's'}."

    async def _cancel_locked(self, swarm: Swarm, *, by: str | None) -> int:
        reason = CANCEL_REASON if by is None else status.cancelled_reason(by)
        self._stop_scoring(swarm.code)
        with atomic(self.conn):
            swarms_store.set_state(self.conn, swarm.code, "cancelled", stop_reason="cancelled")
            audit(self.conn, "swarm.cancelled", swarm=swarm.code, by=by)
        if self.concluder is not None:  # PER-394: it still publishes what exists
            self.concluder.begin(swarm.code, cancelled=True)
        n = await self._stop_members(swarm.code, reason)
        task = task_store.get_task(self.conn, swarm.task_id) if swarm.task_id else None
        if self.concluder is not None:
            if task is None or task.status in ("cancelled", "done", "failed"):
                self._spawn(self._wrap_up(swarm.code))  # no task left to drive it
        elif task is not None and task.status in ("queued", "waiting") and self._cancel_task:
            self._cancel_task(task.id)  # never its running step: that is this call's caller
        self._parked.pop(swarm.code, None)
        return n

    async def _stop(self, code: str, cap: caps.Cap | None) -> None:
        try:
            async with self._lock(code):
                swarm = swarms_store.get(self.conn, code)
                if swarm is None or swarm.state != "running":
                    return
                if cap is None:  # its task was cancelled
                    await self._cancel_locked(swarm, by=None)
                    return
                await self._stop_locked(swarm, cap)
                await self._maybe_finish(code)
        finally:
            self._stopping.discard(code)

    async def _stop_locked(self, swarm: Swarm, why: str) -> None:
        """The first cap (or the architecture's end): concluding, and every member stopped
        at its next step the way ``cancel_run`` stops a run."""
        with atomic(self.conn):
            if not swarms_store.set_state(self.conn, swarm.code, "concluding", stop_reason=why):
                return
            audit(self.conn, "swarm.cap", swarm=swarm.code, cap=why)
        self._stop_scoring(swarm.code)  # PER-395: a candidate being scored stays unscored
        if self.concluder is not None:
            self.concluder.begin(swarm.code)
        await self._stop_members(swarm.code, CAP_REASON)

    async def _stop_members(self, code: str, reason: str) -> int:
        runner = self._runner()
        n = 0
        for m in swarms_store.members(self.conn, code):
            if not m.active:
                continue
            if runner is None:
                runs_store.cancel(self.conn, m.code, reason)
                n += 1
                continue
            res = await runner.cancel_run(m.code, reason=reason)
            n += isinstance(res, Cancelled)
        return n

    async def _maybe_finish(self, code: str) -> None:
        """A concluding swarm with no active member is done: its one end line. PER-394: with
        a concluder, once no explorer is active its conclude step goes on (the verifier and
        the synthesis are members too), and its report is the end text; a cancelled swarm's
        wrap-up sends its report the same way."""
        swarm = swarms_store.get(self.conn, code)
        if swarm is None:
            return
        wrapping = swarm.state == "cancelled" and self._wrapping(code)
        if swarm.state != "concluding" and not wrapping:
            return
        members = swarms_store.members(self.conn, code)
        if self.concluder is None:
            if not any(m.active for m in members):
                await self._end(code, "done", swarm.stop_reason)
            return
        if any(m.active and not self.concluder.is_conclude_run(m) for m in members):
            return
        text = await self.concluder.advance(swarm)
        if text is None:
            return
        if wrapping:
            await self._say(swarm, text)
        else:
            await self._end(code, "done", swarm.stop_reason, text=text)

    async def _end(
        self,
        code: str,
        state: Literal["done", "failed"],
        why: str | None,
        *,
        text: str | None = None,
    ) -> None:
        """The swarm's end: its row, its audit line and one text (``text``: PER-394's report;
        else the start failure or the code-built end line)."""
        swarm = self._get(code)
        members = swarms_store.members(self.conn, code)
        used = caps.spent(swarm, members)
        plan = self._load(code)
        notes: list[tuple[str, str | None]] = []
        for i in range(len(plan.angles)):
            mine = [m for m in members if plan.angle_of.get(m.code) == i]
            if mine:
                notes.append((mine[-1].code, mine[-1].last_note or mine[-1].summary))
        with atomic(self.conn):
            swarms_store.set_state(self.conn, code, state, stop_reason=why)
            audit(self.conn, f"swarm.{state}", swarm=code, reason=why, members=len(members),
                  tokens=used.tokens)  # fmt: skip
        self._parked.pop(code, None)
        if text is None and state == "failed":
            text = f"{code} couldn't start: {prompts.clip(why or 'no member started', 200)}."
        elif text is None:
            text = prompts.end_line(code, why, len(members), used.tokens, used.usd,
                                    used.seconds, notes)  # fmt: skip
            if swarm.arch == "tournament":  # PER-395: no conclude step, so nothing was rerun
                text += "\n" + tournament.report_line(plan.state, [])
        await self._say(swarm, text)

    async def _say(self, swarm: Swarm, text: str) -> None:
        """The swarm's end text, once (its dedupe key), in the thread it was asked in."""
        thread = thread_of(swarm.channel_ref, to=swarm.principal)
        try:
            await self.channel.send(swarm.principal, text, thread=thread,
                                    dedupe_key=f"swarm:{swarm.code}:end")  # fmt: skip
        except ChannelError as e:
            log.warning("swarm end line not sent", extra={"swarm": swarm.code,
                                                          "error": type(e).__name__})  # fmt: skip

    def _wrapping(self, code: str) -> bool:
        """PER-394: the swarm's conclude step began and hasn't sent its report."""
        return self.concluder is not None and self.concluder.pending(code)

    async def _wrap_up(self, code: str) -> None:
        """PER-394: a cancelled swarm whose task is gone: tick its wrap-up until it reports."""
        for _ in range(WRAP_UP_TICKS):
            await asyncio.sleep(self.tick_s)
            await self.tick(code)
            if not self._wrapping(code):
                return

    def _cap(self, swarm: Swarm, used: caps.Spent, now: datetime) -> caps.Cap | None:
        """The cap that stops the explorers: with a concluder, at its reserve (PER-394)."""
        if self.concluder is not None:
            return caps.explore_hit(swarm, used, now)
        return caps.hit(swarm, used, now)

    # -- members -----------------------------------------------------------------------------

    async def _refill(self, swarm: Swarm) -> None:
        """Start what the architecture asks for, for each angle whose members all ended (the
        run's end hook, or a restart that missed it)."""
        arch = archs.get(swarm.arch)
        if arch is None:
            return
        self._settle_start(swarm.code)  # PER-398: a start a kill left in flight
        plan = self._load(swarm.code)
        members = swarms_store.members(self.conn, swarm.code)
        if len(members) >= MEMBERS_PER_AGENT * swarm.max_agents:
            if not any(m.active for m in members):
                await self._stop_locked(swarm, "finished")
            return
        if isinstance(arch, Driven):
            await self._advance(swarm, arch)
            return
        view = self._view(swarm, members, plan)
        for angle in range(len(plan.angles)):
            if view.active_on(angle) or angle in plan.dropped:
                continue
            mine = [m for m in members if plan.angle_of.get(m.code) == angle]
            if not mine:  # never started (a refusal, or a restart mid-launch): its first one
                first = [x for x in arch.plan_initial(view) if x.angle == angle]
                for spec in first[:1]:
                    await self._start_member(self._get(swarm.code), spec)
                continue
            specs = arch.on_member_end(view, mine[-1])
            if not specs and failed(mine[-1]) and view.fails.get(angle, 0) >= MAX_FAILS:
                plan = self._load(swarm.code)
                plan.dropped.append(angle)
                self._save(swarm.code, plan)
                with atomic(self.conn):
                    audit(self.conn, "swarm.angle_dropped", swarm=swarm.code, angle=angle,
                          run=mine[-1].code)  # fmt: skip
            for spec in specs:
                await self._start_member(self._get(swarm.code), spec)
        if arch.is_finished(self._view(self._get(swarm.code))) and not any(
            m.active for m in swarms_store.members(self.conn, swarm.code)
        ):
            await self._stop_locked(self._get(swarm.code), "finished")

    async def _start_member(self, swarm: Swarm, spec: MemberSpec) -> tuple[str | None, str | None]:
        """Start one member: its run code, or why not (None and None: no time left)."""
        runner = self._runner()
        if runner is None:
            return None, NOT_RUNNING
        members = swarms_store.members(self.conn, swarm.code)
        used = caps.spent(swarm, members)
        left = (caps.remaining_s(swarm, used, self.clock()) if self.concluder is None
                else caps.reserve_left_s(swarm, used, self.clock()))  # fmt: skip
        if left is not None and left < caps.MIN_MEMBER_S:
            return None, None
        seconds = left
        if spec.max_seconds is not None:  # PER-392: its own time, under the swarm's
            seconds = spec.max_seconds if left is None else min(left, spec.max_seconds)
        res: Started | Refused | None = None
        if spec.resume is not None and self._wrapping_up(spec.resume):
            return None, "its last turn is still wrapping up"  # asked again next tick
        lead = spec.role in ("lead", "sublead")
        ask = spec.ask
        if spec.resume is not None:  # PER-392: the same run and session, its next turn
            self._intend(swarm.code, spec, spec.resume)
            res = await runner.resume_member(spec.resume, spec.ask, max_seconds=seconds)
            if not isinstance(res, Started):
                self._intend(swarm.code, None)
                if not self._ended(spec.resume):  # PER-398: never a second run in its slot
                    log.warning("swarm member not resumed; asked again next tick",
                                extra={"swarm": swarm.code, "run": spec.resume,
                                       "why": res.reason})  # fmt: skip
                    return None, res.reason
                log.warning("swarm member not resumed; a new one instead",
                            extra={"swarm": swarm.code, "run": spec.resume,
                                   "why": res.reason})  # fmt: skip
                res = None
                if lead:  # a new session: the resumed turn's ask assumed the old one
                    ask = prompts.fresh_session(swarm.code, swarm.goal, spec.ask)
        if res is None:
            self._intend(swarm.code, spec, None)
            res = await runner.start_run(
                self.cfg.repo,
                ask,
                swarm.principal,
                report="digest",
                swarm_id=swarm.code,
                role=spec.role,
                model=swarm.lead_model if lead else swarm.explorer_model,
                max_seconds=seconds,
            )
        if not isinstance(res, Started):
            self._intend(swarm.code, None)
            log.warning("swarm member not started", extra={"swarm": swarm.code,
                                                           "why": res.reason})  # fmt: skip
            return None, res.reason
        code = res.code
        plan = self._load(swarm.code)
        plan.angle_of[code] = spec.angle
        slot = str(spec.angle)
        plan.turns[slot] = plan.turns.get(slot, 0) + 1
        plan.starting = None
        self._save(swarm.code, plan)
        with atomic(self.conn):
            audit(self.conn, "swarm.member", swarm=swarm.code, run=code, angle=spec.angle,
                  replaces=spec.replaces, resumed=code == spec.resume,
                  role=spec.role)  # fmt: skip
        return code, None

    def _intend(self, code: str, spec: MemberSpec | None, resume: str | None = None) -> None:
        """PER-398: the start about to be awaited, saved first (``plan.starting``): a daemon
        killed before the turn count is saved finds it (:meth:`_settle_start`) rather than
        issue the turn again. None: nothing in flight."""
        plan = self._load(code)
        if spec is None:
            plan.starting = None
        else:
            before = runs_store.get(self.conn, resume) if resume is not None else None
            plan.starting = {"slot": spec.angle, "resume": resume,
                             "task": before.task_id if before is not None else None}  # fmt: skip
        self._save(code, plan)

    def _settle_start(self, code: str) -> None:
        """PER-398: a start left in flight by a kill: counted when it went through (a resumed
        run under a new task, or a new member no slot holds yet), else dropped, so the
        architecture asks for it again (``Slots.again``), never twice."""
        plan = self._load(code)
        intent = plan.starting
        if intent is None:
            return
        plan.starting = None
        slot, resume = intent.get("slot"), intent.get("resume")
        got: str | None = None
        if isinstance(slot, int) and isinstance(resume, str):
            run = runs_store.get(self.conn, resume)
            if run is not None and run.task_id is not None and run.task_id != intent.get("task"):
                got = run.code
        elif isinstance(slot, int):
            orphans = [m.code for m in swarms_store.members(self.conn, code)
                       if m.code not in plan.angle_of]  # fmt: skip
            got = orphans[-1] if orphans else None
        if got is not None and isinstance(slot, int):
            plan.angle_of[got] = slot
            plan.turns[str(slot)] = plan.turns.get(str(slot), 0) + 1
        self._save(code, plan)
        with atomic(self.conn):
            audit(self.conn, "swarm.start_settled", swarm=code, slot=slot, run=got)

    def _ended(self, code: str) -> bool:
        """PER-398: the run is over and so is its task (nothing can still pick it up)."""
        run = runs_store.get(self.conn, code)
        return run is not None and not run.active and not self._wrapping_up(code)

    async def _advance(self, swarm: Swarm, arch: Driven) -> tuple[int, str | None]:
        """PER-392: a driven architecture's decision: its state saved first, then what it
        asked for started (or resumed), then its end, if it asked for one. How many started,
        and the first refusal."""
        plan = self._load(swarm.code)
        view = self._view(swarm, swarms_store.members(self.conn, swarm.code), plan)
        adv = arch.advance(view)
        plan.state = view.state
        self._save(swarm.code, plan)
        if isinstance(arch, tournament.Tournament):  # PER-395: its files, then its scoring
            await self._tournament_files(swarm, plan.state)
            if adv.stop is None and self._next_job(self._get(swarm.code)) is not None:
                self._start_scoring(swarm.code)
        started, why = 0, None
        for spec in adv.start:
            code, refused = await self._start_member(self._get(swarm.code), spec)
            started += code is not None
            why = why or refused
        if adv.stop is not None:
            with atomic(self.conn):
                audit(self.conn, "swarm.arch_stop", swarm=swarm.code, arch=arch.name,
                      reason=adv.stop)  # fmt: skip
            await self._stop_locked(self._get(swarm.code), adv.stop)
            if self._get(swarm.code).stop_reason == adv.stop:
                plan = self._load(swarm.code)
                plan.stop_outside = True  # PER-398: the architecture's words quote members
                self._save(swarm.code, plan)
        return started, why

    # -- a tournament's scoring (PER-395) ---------------------------------------------------

    async def _tournament_files(self, swarm: Swarm, state: Mapping[str, Any]) -> None:
        where = tournament.setup_of(state).dir
        if where is None:
            return
        try:
            await asyncio.to_thread(scoring.write_rounds, Path(where), swarm.slug,
                                    tournament.round_files(state))  # fmt: skip
        except OSError as e:
            log.warning("tournament round files not written",
                        extra={"swarm": swarm.code, "error": str(e)[:200]})  # fmt: skip

    def _start_scoring(self, code: str) -> None:
        """The swarm's pending candidates scored in the background (one job at a time): a
        scoring run can take minutes, and the swarm's lock must stay free for a cancel."""
        job = self._scoring.get(code)
        if job is not None and not job.done():
            return
        try:
            task = asyncio.ensure_future(self._score_pending(code))
        except RuntimeError:  # no running loop
            return
        self._scoring[code] = task
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def scoring_now(self, code: str) -> bool:
        """A candidate of the swarm is being scored (its background job is live)."""
        job = self._scoring.get(code.upper())
        return job is not None and not job.done()

    def _stop_scoring(self, code: str) -> None:
        job = self._scoring.pop(code, None)
        if job is not None and not job.done() and job is not asyncio.current_task():
            job.cancel()

    async def _score_pending(self, code: str) -> None:
        """Score the pending candidates one by one while the swarm runs, each result saved as
        it lands (a pause stops between candidates: nothing scored twice, nothing lost), then
        tick so the round goes on (only when one was: with too little time left to score, the
        cap's own tick comes, not a loop of them)."""
        done = 0
        while True:
            async with self._lock(code):
                swarm = swarms_store.get(self.conn, code)
                if swarm is None or swarm.state != "running":
                    return
                job = self._next_job(swarm)
            if job is None:
                break
            try:
                res = await self.scorer.score(job)
            except Exception:  # never retried forever: it is recorded as failed
                log.exception("tournament scoring crashed", extra={"swarm": code,
                                                                  "cand": job.cid})  # fmt: skip
                res = scoring.Result("failed", why="Resonant couldn't score it")
            async with self._lock(code):
                swarm = swarms_store.get(self.conn, code)
                if swarm is None or swarm.state not in ("running", "paused"):
                    return  # stopped meanwhile: the candidate stays unscored
                plan = self._load(code)
                if not tournament.record(plan.state, job.cid, res.json()):
                    continue
                self._save(code, plan)
                done += 1
                with atomic(self.conn):
                    if res.usd > 0:  # the paid calls inside scoring: a spend record
                        swarms_store.add_usage(self.conn, code, 0, res.usd)
                        swarms_store.add_post(self.conn, code, job.author, "spend",
                                              f"{res.usd:.4f} USD: scoring {job.cid} "
                                              "(recorded by Resonant)")  # fmt: skip
                    audit(self.conn, "swarm.scored", swarm=code, candidate=job.cid,
                          status=res.status, score=res.score, runs=len(res.records),
                          why=res.why, usd=res.usd)  # fmt: skip
        if done:
            self._spawn(self.tick(code))

    def _next_job(self, swarm: Swarm) -> scoring.Job | None:
        """The first pending candidate, with each run's time limit (at most
        ``score_timeout_s``, and the swarm's time left shared by its runs); None when there
        is none, or too little time is left to score one (the cap is near)."""
        plan = self._load(swarm.code)
        pending = tournament.jobs(plan.state)
        setup = tournament.setup_of(plan.state)
        if not pending or setup.dir is None:
            return None
        c = pending[0]
        members = swarms_store.members(self.conn, swarm.code)
        used = caps.spent(swarm, members, self._unaccrued(swarm, self.clock()))
        left = (caps.remaining_s(swarm, used, self.clock()) if self.concluder is None
                else caps.reserve_left_s(swarm, used, self.clock()))  # fmt: skip
        per = setup.timeout_s
        if left is not None:
            per = min(per, left / setup.score_runs - scoring.GRACE_S)
            if per < MIN_SCORE_S:
                return None
        author = runs_store.get(self.conn, str(c.get("author") or ""))
        parents = [p for p in cast(list[Any], c.get("parent") or []) if isinstance(p, str)]
        main = cast(dict[str, Any], plan.state.get("setup") or {}).get("main")
        return scoring.Job(
            swarm=swarm.code,
            slug=swarm.slug,
            cid=str(c["id"]),
            author=author.code if author is not None else str(c.get("author") or "-"),
            workspace=author.workspace if author is not None else None,
            parent=parents[0] if parents else None,
            score_cmd=swarm.score_cmd or "",
            holdout=setup.holdout,
            runs=setup.score_runs,
            timeout_s=per,
            dir=Path(setup.dir),
            direction=setup.direction,
            main=main if isinstance(main, str) else None,
        )

    # -- helpers -----------------------------------------------------------------------------

    def _view(
        self, swarm: Swarm, members: Sequence[Run] | None = None, plan: _Plan | None = None
    ) -> SwarmView:
        plan = plan or self._load(swarm.code)
        if members is None:
            members = swarms_store.members(self.conn, swarm.code)
        fails = Counter(plan.angle_of[m.code] for m in members
                        if m.code in plan.angle_of and failed(m))  # fmt: skip
        now = self.clock()
        budget = caps.budget(swarm, caps.spent(swarm, members, self._unaccrued(swarm, now)), now)
        turns = {int(k): v for k, v in plan.turns.items() if k.lstrip("-").isdigit()}
        code = swarm.code

        def posts(after: int | None) -> list[swarms_store.Post]:
            return swarms_store.posts(self.conn, code, after_id=after, limit=POSTS_READ)

        return SwarmView(swarm, tuple(plan.angles), tuple(members), dict(plan.angle_of),
                         dict(fails), can_continue=swarm.state == "running", state=plan.state,
                         turns=turns, budget=budget, read_file=files.read_member_file,
                         posts=posts)  # fmt: skip

    def _unaccrued(self, swarm: Swarm, now: datetime) -> float:
        """Active seconds since the last count: at most two ticks (a daemon that was down, or
        a swarm that was paused, doesn't count that time)."""
        if swarm.state != "running":
            return 0.0
        last = _at(self._load(swarm.code).last_tick)
        if last is None:
            return 0.0
        return min(max(0.0, (now - last).total_seconds()), 2 * self.tick_s)

    def _accrue(self, swarm: Swarm, now: datetime) -> None:
        extra = self._unaccrued(swarm, now)
        plan = self._load(swarm.code)
        plan.last_tick = now.isoformat()
        with atomic(self.conn):
            if extra > 0:
                swarms_store.add_usage(self.conn, swarm.code, 0, 0.0, seconds=extra)
            kv_set(self.conn, PLAN_KV + swarm.code, plan.json())

    def _resume(self, code: str) -> None:
        self._resume_prompts(code)
        plan = self._load(code)
        plan.wake = None
        plan.last_tick = self.clock().isoformat()
        self._parked.pop(code, None)
        with atomic(self.conn):
            kv_set(self.conn, PLAN_KV + code, plan.json())
            swarms_store.set_state(self.conn, code, "running")
            audit(self.conn, "swarm.resumed", swarm=code)
        self._wake_members(code)

    def _resume_prompts(self, code: str) -> None:
        """PER-392: a driven architecture's next-turn prompts for the parked members of a
        swarm that resumes (a board agent's: the posts it missed), its state saved."""
        swarm = swarms_store.get(self.conn, code)
        arch = archs.get(swarm.arch) if swarm is not None else None
        if swarm is None or not isinstance(arch, Driven):
            return
        plan = self._load(code)
        members = swarms_store.members(self.conn, code)
        view = self._view(swarm, members, plan)
        told = arch.on_resume(view)
        plan.state = view.state
        with atomic(self.conn):
            for m in members:
                if m.code in told and m.active and m.status != "running":
                    runs_store.update(self.conn, m.code, resume_prompt=told[m.code])
            kv_set(self.conn, PLAN_KV + code, plan.json())

    def _wake_members(self, code: str) -> None:
        """PER-391: the members parked while the swarm was paused take their next step now
        (each asks ``admit`` again), not at their own wake time."""
        if self._wake_task is None:
            return
        for m in swarms_store.members(self.conn, code):
            task = task_store.get_task(self.conn, m.task_id) if m.active and m.task_id else None
            if task is not None and task.status == "waiting" and task.wait_reason == "usage_reset":
                self._wake_task(task.id)

    def _wrapping_up(self, code: str) -> bool:
        """PER-392: the member's run ended but its task hasn't yet (its end hook runs inside
        its last step): a resume waits for the next tick rather than start a new run."""
        run = runs_store.get(self.conn, code)
        task = task_store.get_task(self.conn, run.task_id) if run and run.task_id else None
        return task is not None and task.status in ("queued", "running", "waiting")

    def _waiting_swarms(self) -> set[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT swarm_id FROM runs WHERE swarm_id IS NOT NULL AND status = 'queued'"
        ).fetchall()
        return {str(r["swarm_id"]) for r in rows}

    def _check_task_soon(self, code: str) -> None:
        """At most every ``TASK_CHECK_S``: a swarm whose task was cancelled is cancelled."""
        now = time.monotonic()
        if now - self._task_checked.get(code, 0.0) < TASK_CHECK_S:
            return
        self._task_checked[code] = now
        swarm = swarms_store.get(self.conn, code)
        if swarm is not None and swarm.active and self._task_cancelled(swarm):
            self._spawn(self.cancel(code))

    async def _sweep(self, but: str) -> None:
        """Every other active swarm whose task was cancelled is cancelled too (its own step
        never runs again)."""
        for other in swarms_store.list_active(self.conn):
            if other.code != but and self._task_cancelled(other):
                await self.cancel(other.code)

    def _task_cancelled(self, swarm: Swarm) -> bool:
        """The swarm's task was cancelled (``/cancel`` of the task, a cancel_task call): the
        swarm goes with it."""
        if swarm.task_id is None:
            return False
        task = task_store.get_task(self.conn, swarm.task_id)
        return task is not None and task.status == "cancelled"

    def _paused(self) -> bool:
        try:
            return killswitch.is_paused(self.conn)
        except killswitch.PausedStateUnknownError:
            return True

    def _get(self, code: str) -> Swarm:
        swarm = swarms_store.get(self.conn, code)
        assert swarm is not None
        return swarm

    def _load(self, code: str) -> _Plan:
        return _Plan.of(kv_get(self.conn, PLAN_KV + code.upper()))

    def _save(self, code: str, plan: _Plan) -> None:
        with atomic(self.conn):
            kv_set(self.conn, PLAN_KV + code.upper(), plan.json())

    def _lock(self, code: str) -> asyncio.Lock:
        return self._locks.setdefault(code.upper(), asyncio.Lock())

    def _spawn(self, coro: Any) -> None:
        try:
            job = asyncio.ensure_future(coro)
        except RuntimeError:  # no running loop (a sync caller in a test): nothing to do now
            coro.close()
            return
        self._background.add(job)
        job.add_done_callback(self._background.discard)

    async def aclose(self) -> None:
        for job in list(self._background):
            job.cancel()
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
