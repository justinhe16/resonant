"""Research swarm tools (PER-390): ``start_swarm`` (L3), ``list_swarms`` (L0) and
``cancel_swarm`` (L3). ``/swarm <goal> [arch=…] [agents=N] [for=4h] [until=08:00]
[tokens=400M] [usd=10]`` reaches ``start_swarm``; ``/runs G3`` and ``/cancel G3`` reach the
run tools, which hand a swarm code to these (``tools/runs.py``).

Global builtins like ``start_run``: only principals who can request global tools (the owner)
call them. The handlers call the swarm engine (``components.runners["swarm"]``, found at call
time: it is built after the tools are registered) and return code-built ``text``.

- ``start_swarm{goal, arch?, agents?, for_minutes?, until?, tokens?, usd?, score_cmd?, direction?,
  holdout?, score_runs?, report?}``: one decision for the whole swarm. The members it starts are
  the engine's runs, not side effects of the asking task (``MAX_SIDE_EFFECTS`` counts this one
  call). Omitted caps take ``swarm.*`` defaults; ``agents`` over ``swarm.max_agents`` is refused
  with the ceiling; ``until`` is ``HH:MM`` local (earlier than now: tomorrow) or an ISO time. With
  ``swarm.enabled: false`` it answers ``started: false`` and how to turn it on. ``text`` is the
  swarm's one start line (``On it: G3 · 4 agents · independent · until 4h or 400M tokens.``).
  PER-395: ``arch: tournament`` needs ``score_cmd`` (a shell command run in each candidate's
  folder that prints one JSON line ``{"score": n}``), with ``direction`` (max or min), ``holdout``
  (paths copied from main over each candidate's) and ``score_runs``; a ``score_cmd`` with no
  ``arch`` means a tournament.
- ``list_swarms{code?}``: active swarms first, or one with its members (status, tokens).
- ``cancel_swarm{code}``: cancels the swarm and every member.
- ``set_swarm_allowed{allowed}`` (L2, PER-391): the allow-swarm switch (``swarm/switch.py``),
  for "pause the swarms" and "swarms are ok again"; ``/swarm on|off`` reach it typed. Off
  pauses every running swarm and holds new ones; on resumes them with the budget they had
  left. Owner only (``principals.ADMIN_TOOLS``: an approver may neither request nor approve
  it). ``/swarm status`` is ``list_swarms``, whose text starts with the switch's line.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

from resonant.executor import CallContext, ToolFailed, ToolHandler
from resonant.store import swarms as swarms_store
from resonant.store import system_texts
from resonant.store import tasks as task_store
from resonant.store.runs import Run
from resonant.store.swarms import Swarm
from resonant.swarm import args as swarm_args
from resonant.swarm import prompts
from resonant.swarm.args import fmt_minutes, fmt_tokens
from resonant.tools.base import BuiltinContext
from resonant_sdk import Effect, Level, ToolSpec

if TYPE_CHECKING:
    from resonant.swarm.engine import SwarmEngine

ENGINE = "swarm"  # ``swarm.engine.NAME``
ARCHS = ("lead", "board", "independent", "tournament")
AGENTS_MAX = 1000  # the schema's bound: the engine refuses past swarm.max_agents, in words
SCORE_MAX = 500
SWARMS_MAX = 8  # swarms listed
MEMBERS_SHOWN = 20
SWARM_CODE = re.compile(r"G(\d{1,9})", re.ASCII | re.IGNORECASE)


def swarm_code(value: object) -> str | None:
    """``G3`` for ``"g3"`` or ``" G3 "``; None if it isn't a swarm code."""
    if not isinstance(value, str):
        return None
    m = SWARM_CODE.fullmatch(value.strip())
    return f"G{int(m.group(1))}" if m else None


def _code_schema() -> dict[str, Any]:
    return {"type": "string", "pattern": "^[Gg][0-9]{1,9}$", "description": "swarm code like G3"}


START_SWARM = ToolSpec(
    name="start_swarm",
    description=(
        "Start a research swarm: several Claude workers with one goal and shared caps, working "
        "without asking the owner anything, stopped at the first cap (time, end time, tokens "
        "or dollars). For 'spin up a swarm of 5 to explore Y until 8am', 'have a swarm "
        "compare three approaches to X for 30 minutes'. `goal` in the owner's words; `agents` "
        "(how many explorers), `for_minutes` (active time), `until` (HH:MM local, or ISO), "
        "`tokens` (e.g. 400000000), `usd`: set only what the owner said; the rest take the "
        "configured defaults. `arch`: leave it out unless the owner names one. For a goal "
        "with a number to optimize, the owner may give a scoring command: `score_cmd` (a shell "
        'command run in each candidate\'s folder that prints one JSON line like {"score": '
        "12.5}), `direction` (max or min), `holdout` (paths the score reads that candidates "
        "must not change), `score_runs` (runs per candidate, averaged): that is the "
        "tournament architecture."
    ),
    args_schema={
        "type": "object",
        "properties": {
            "goal": {"type": "string", "minLength": 1, "maxLength": prompts.GOAL_MAX},
            "arch": {"type": "string", "enum": list(ARCHS)},
            "agents": {"type": "integer", "minimum": 1, "maximum": AGENTS_MAX},
            "for_minutes": {"type": "integer", "minimum": 1, "maximum": swarm_args.MINUTES_MAX},
            "until": {"type": "string", "minLength": 1, "maxLength": 40},
            "tokens": {
                "type": ["integer", "string"],
                "minimum": 1,
                "minLength": 1,
                "maxLength": 20,
                "description": "a token cap: a count, or like 400M",
            },
            "usd": {"type": "number", "exclusiveMinimum": 0},
            "score_cmd": {"type": "string", "minLength": 1, "maxLength": SCORE_MAX},
            "direction": {"type": "string", "enum": ["max", "min"]},
            "holdout": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 300},
                "maxItems": 20,
            },
            "score_runs": {"type": "integer", "minimum": 1, "maximum": 10},
            "report": {"type": "string", "enum": ["now", "digest"]},
        },
        "required": ["goal"],
        "additionalProperties": False,
    },
    effect=Effect.WRITE,
    level=Level.L3,
    timeout_s=180.0,  # the sandbox check before the first swarm of the day
    approval_summary='start a swarm: "{goal}"[ with {agents} agents][ for {for_minutes}m]',
)
LIST_SWARMS = ToolSpec(
    name="list_swarms",
    description=(
        "Research swarms, active ones first: code, state, goal, members, tokens and time used "
        "against the caps. Give `code` for one swarm and its members. Read only."
    ),
    args_schema={
        "type": "object",
        "properties": {"code": _code_schema()},
        "additionalProperties": False,
    },
    effect=Effect.READ,
    timeout_s=15.0,
)
CANCEL_SWARM = ToolSpec(
    name="cancel_swarm",
    description="Stop a research swarm and every one of its workers.",
    args_schema={
        "type": "object",
        "properties": {"code": _code_schema()},
        "required": ["code"],
        "additionalProperties": False,
    },
    effect=Effect.WRITE,
    level=Level.L3,
    timeout_s=60.0,
    approval_summary="cancel {code}",
)
SET_SWARM_ALLOWED = ToolSpec(
    name="set_swarm_allowed",
    description=(
        "Turn swarm research on or off. Off (allowed: false) pauses every running research "
        "swarm (its workers stop after their current step and keep their work) and holds new "
        "ones, so the owner's Claude usage is free for their own work; on (allowed: true) "
        "resumes them with the budget they had left. For 'pause the swarms', 'I need my "
        "Claude usage', 'swarms are ok again'."
    ),
    args_schema={
        "type": "object",
        "properties": {"allowed": {"type": "boolean"}},
        "required": ["allowed"],
        "additionalProperties": False,
    },
    effect=Effect.WRITE,
    level=Level.L2,
    timeout_s=60.0,
    approval_summary="turn swarm research on or off",  # + (allowed=true|false)
)
SPECS: tuple[ToolSpec, ...] = (START_SWARM, LIST_SWARMS, CANCEL_SWARM, SET_SWARM_ALLOWED)


# --- what a swarm looks like -------------------------------------------------------------


def _tokens(run: Run) -> int:
    """All four kinds of a run's tokens (``runners.metering.Usage.tokens``; not imported:
    the runners package imports the router, which imports this)."""
    return sum(v or 0 for v in (run.tokens_in, run.tokens_out, run.tokens_cache_read,
                                run.tokens_cache_write))  # fmt: skip


def member_json(run: Run) -> dict[str, Any]:
    return {
        "code": run.code,
        "status": run.status,
        "role": run.role,
        "tokens": _tokens(run),
        "note": prompts.clip(run.last_note, prompts.NOTE_MAX) if run.last_note else None,
    }


def swarm_json(swarm: Swarm, members: Sequence[Run]) -> dict[str, Any]:
    tokens = sum(_tokens(m) for m in members)
    usd = sum(m.cost_usd or 0.0 for m in members)
    return {
        "code": swarm.code,
        "state": swarm.state,
        "arch": swarm.arch,
        "goal": prompts.clip(swarm.goal, 120),
        "agents": swarm.max_agents,
        "members": len(members),
        "active_members": sum(1 for m in members if m.active),
        "working_members": sum(1 for m in members if m.status == "running"),
        "tokens_used": max(swarm.tokens_used, tokens),
        "max_tokens": swarm.max_tokens,
        "usd_used": round(max(swarm.usd_used, usd), 4),
        "max_usd": swarm.max_usd,
        "active_minutes": round(swarm.active_seconds / 60, 1),
        "max_minutes": None if swarm.max_seconds is None else swarm.max_seconds // 60,
        "stop_at": None if swarm.stop_at is None else swarm.stop_at.isoformat(),
        "stop_reason": swarm.stop_reason,
        "pause_reason": swarm.pause_reason,
    }


def swarm_text(swarm: Swarm, members: Sequence[Run], *, full: bool) -> str:
    """``/runs G3``: the swarm's line, and with ``full`` its members with status and tokens."""
    d = swarm_json(swarm, members)
    state = swarm.state + (f" ({swarm.stop_reason})" if swarm.stop_reason else "")
    bits = [swarm.code, state, swarm.arch, f"{d['working_members']}/{len(members)} members working"]
    tok = fmt_tokens(d["tokens_used"])
    bits.append(f"{tok} of {fmt_tokens(swarm.max_tokens)} tokens" if swarm.max_tokens else tok)
    if swarm.max_usd is not None:
        bits.append(f"${d['usd_used']:.2f} of ${swarm.max_usd:g}")
    minutes = fmt_minutes(swarm.active_seconds / 60)
    if swarm.max_seconds is not None:
        minutes += f" of {fmt_minutes(swarm.max_seconds / 60)}"
    bits.append(minutes)
    lines = [" · ".join(bits), f'  "{d["goal"]}"']
    if full:
        for m in members[-MEMBERS_SHOWN:]:
            line = f"- {m.code} {m.status} · {fmt_tokens(_tokens(m))} tokens"
            if m.last_note:
                line += f" · {prompts.clip(m.last_note, prompts.NOTE_MAX)}"
            lines.append(line)
    return "\n".join(lines)


def recent(conn: sqlite3.Connection, limit: int) -> list[Swarm]:
    """Active swarms first (oldest first), then the latest ended ones."""
    active = swarms_store.list_active(conn)
    rows = conn.execute(
        "SELECT code FROM swarms WHERE state IN ('done', 'cancelled', 'failed')"
        " ORDER BY seq DESC LIMIT ?",
        (limit,),
    ).fetchall()
    ended = [s for s in (swarms_store.get(conn, r["code"]) for r in rows) if s is not None]
    return [*active, *ended][:limit]


def list_one(conn: sqlite3.Connection, code: str) -> dict[str, Any]:
    """``list_swarms{code}`` and ``list_runs{code: G3}``: the swarm and its members."""
    swarm = swarms_store.get(conn, code)
    if swarm is None:
        return {"swarms": [], "count": 0, "code": code, "text": f"No swarm {code}."}
    members = swarms_store.members(conn, code)
    return {
        "swarm": swarm_json(swarm, members),
        "runs": [member_json(m) for m in members],
        "count": 1,
        "code": code,
        "text": swarm_text(swarm, members, full=True),
    }


# --- handlers ----------------------------------------------------------------------------


def _int(value: object, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolFailed(f"start_swarm: {name} is a whole number")
    return value


def handlers(ctx: BuiltinContext) -> dict[str, ToolHandler]:
    from resonant.tools.runs import WithContext  # runs imports this module

    def engine() -> SwarmEngine | None:
        components = ctx.state.components
        found = components.runners.get(ENGINE) if components is not None else None
        return cast("SwarmEngine | None", found)

    def missing() -> str:
        return "Swarms aren't running here (the Claude runner isn't set up)."

    async def _start_swarm(args: dict[str, Any], call: CallContext | None = None) -> dict[str, Any]:
        allowed = {"goal", "arch", "agents", "for_minutes", "until", "tokens", "usd",
                   "score_cmd", "direction", "holdout", "score_runs", "report"}  # fmt: skip
        if unknown := set(args) - allowed:
            raise ToolFailed(f"start_swarm: unknown arguments: {sorted(unknown)}")
        goal = args.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            raise ToolFailed("start_swarm: goal is a required string")
        arch = args.get("arch")
        if arch is not None and arch not in ARCHS:
            raise ToolFailed(f"start_swarm: arch is one of {', '.join(ARCHS)}")
        agents = _int(args.get("agents"), "agents")
        minutes = _int(args.get("for_minutes"), "for_minutes")
        tokens_arg = args.get("tokens")
        usd_arg = args.get("usd")
        score = args.get("score_cmd")
        if score is not None and not isinstance(score, str):
            raise ToolFailed("start_swarm: score_cmd is a string")
        direction = args.get("direction")
        if direction is not None and direction not in ("max", "min"):
            raise ToolFailed("start_swarm: direction is max or min")
        holdout_arg: object = args.get("holdout")
        holdout: list[str] = []
        if holdout_arg is not None:
            if not isinstance(holdout_arg, list):
                raise ToolFailed("start_swarm: holdout is a list of paths")
            for item in cast(list[object], holdout_arg):
                if not isinstance(item, str):
                    raise ToolFailed("start_swarm: holdout is a list of paths")
                holdout.append(item)
        score_runs = _int(args.get("score_runs"), "score_runs")
        found = engine()
        if found is None:
            return {"started": False, "text": missing()}
        try:
            tokens = None
            if isinstance(tokens_arg, str):
                tokens = swarm_args.tokens(tokens_arg)
            elif tokens_arg is not None:
                tokens = _int(tokens_arg, "tokens")
            usd = None
            if usd_arg is not None:
                if isinstance(usd_arg, bool) or not isinstance(usd_arg, int | float):
                    raise ValueError("usd is a dollar amount")
                usd = swarm_args.usd(str(usd_arg))
            until_arg = args.get("until")
            until = None
            if until_arg is not None:
                if not isinstance(until_arg, str):
                    raise ValueError("until is a time like 08:00")
                until = found.until_of(until_arg)
        except ValueError as e:
            return {"started": False, "text": f"Not started: {e}."}
        # the swarm's lines go to the thread it was asked in (the calling task's)
        task = task_store.get_task(ctx.conn, call.task_id) if call is not None else None
        ref = None if task is None else task.channel_ref
        # PER-398: a goal asked for after outside text, or by someone other than the owner,
        # is outside text wherever the swarm shows it
        outside = (call is not None and call.origin == "tainted") or (
            task is not None
            and (
                system_texts.tainted(task.checkpoint)
                or (task.principal is not None and task.principal != ctx.principals.owner)
            )
        )
        result = await found.start(
            goal,
            ctx.principals.owner,
            arch=arch,
            agents=agents,
            for_minutes=minutes,
            until=until,
            tokens=tokens,
            usd=usd,
            score_cmd=score,
            direction=direction,
            holdout=holdout,
            score_runs=score_runs,
            channel_ref=ref,
            outside=outside,
        )
        from resonant.swarm.engine import SwarmRefused  # the engine imports the runner

        if isinstance(result, SwarmRefused):
            return {"started": False, "text": result.reason}
        return {"started": True, "code": result.code, "text": result.text}

    async def _list_swarms(args: dict[str, Any]) -> dict[str, Any]:
        if unknown := set(args) - {"code"}:
            raise ToolFailed(f"list_swarms: unknown arguments: {sorted(unknown)}")
        if args.get("code") is not None:
            code = swarm_code(args["code"])
            if code is None:
                raise ToolFailed("list_swarms: code must be a swarm code like G3")
            return list_one(ctx.conn, code)
        shown = recent(ctx.conn, SWARMS_MAX)
        out = [swarm_json(s, swarms_store.members(ctx.conn, s.code)) for s in shown]
        lines = [swarm_text(s, swarms_store.members(ctx.conn, s.code), full=False) for s in shown]
        text = "\n".join(lines) or "No swarms yet."
        found = engine()
        if found is None:
            return {"swarms": out, "count": len(out), "text": text}
        # PER-391: ``/swarm status``: the switch first
        return {"swarms": out, "count": len(out), "allowed": found.allowed(),
                "text": f"{found.switch_line()}\n{text}"}  # fmt: skip

    async def _cancel_swarm(args: dict[str, Any]) -> dict[str, Any]:
        if unknown := set(args) - {"code"}:
            raise ToolFailed(f"cancel_swarm: unknown arguments: {sorted(unknown)}")
        code = swarm_code(args.get("code"))
        if code is None:
            raise ToolFailed("cancel_swarm: code must be a swarm code like G3")
        return await cancel(ctx, code)

    async def _set_swarm_allowed(
        args: dict[str, Any], call: CallContext | None = None
    ) -> dict[str, Any]:
        if unknown := set(args) - {"allowed"}:
            raise ToolFailed(f"set_swarm_allowed: unknown arguments: {sorted(unknown)}")
        allowed = args.get("allowed")
        if not isinstance(allowed, bool):
            raise ToolFailed("set_swarm_allowed: allowed is true or false")
        owner = ctx.principals.owner
        task = task_store.get_task(ctx.conn, call.task_id) if call is not None else None
        # the gate's ADMIN_TOOLS too; PER-398: closed when the asking task can't be found
        if task is None or task.principal != owner:
            raise ToolFailed("set_swarm_allowed: only the owner turns swarm research on or off")
        found = engine()
        if found is None:
            return {"allowed": False, "changed": False, "swarms": [], "text": missing()}
        res = await found.set_allowed(allowed, by=owner, via="text")
        return {"allowed": res.allowed, "changed": res.changed, "swarms": res.swarms,
                "text": res.text}  # fmt: skip

    return {
        SET_SWARM_ALLOWED.name: cast(ToolHandler, WithContext(_set_swarm_allowed)),
        START_SWARM.name: cast(ToolHandler, WithContext(_start_swarm)),
        LIST_SWARMS.name: _list_swarms,
        CANCEL_SWARM.name: _cancel_swarm,
    }


async def cancel(ctx: BuiltinContext, code: str) -> dict[str, Any]:
    """``cancel_swarm{code}`` and ``cancel_run{code: G3}``."""
    components = ctx.state.components
    found = components.runners.get(ENGINE) if components is not None else None
    if found is None:
        return {"cancelled": False, "code": code, "text": f"No swarm {code}."}
    engine = cast("SwarmEngine", found)
    before = swarms_store.get(ctx.conn, code)
    text = await engine.cancel(code, by=ctx.principals.owner)
    after = swarms_store.get(ctx.conn, code)
    done = before is not None and before.active and after is not None and not after.active
    return {"cancelled": done, "code": code, "text": text}
