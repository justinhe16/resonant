"""A driven architecture's member slots (PER-392). Pure.

A slot is one place in the swarm (the lead, a sub-lead, an explorer, a board agent) and holds
one run at a time; a run that ended well is resumed for the slot's next turn (same session,
worktree and branch), one that failed otherwise gets a new run. The architecture's state keeps,
per slot, ``issued`` (the turn count its latest ask needs) and ``asks`` (that ask); the engine
counts the turns that started (``SwarmView.turns``). So:

- ``pending``: asked for, not started yet (a crash between the save and the start, or a start
  that was refused): :meth:`Slots.again` asks for it again, exactly as before.
- ``ended``: its latest turn started and its run is no longer active: the architecture reads
  what it did and decides the slot's next turn (at most once: that decision issues a new ask).

A pause (PER-391) changes nothing here: parked members stay active, the engine doesn't call
``advance`` while the swarm is paused, and the counts carry on when it resumes.
"""

from __future__ import annotations

from typing import Any, cast

from resonant.store.runs import Role, Run
from resonant.swarm.archs import MemberSpec, SwarmView

TIMED_OUT = "timed out at "  # runners.claude.TIMED_OUT
TURN_LIMIT = "Claude hit the turn limit"  # runners.claude.TURN_LIMIT
MAX_FAILS = 2  # a slot (or the lead) whose runs failed this many times is given up


def resumable(run: Run) -> bool:
    """A run whose session can take another turn: it ended by itself, or its time or turn
    limit stopped it (``--max-turns`` ends a turn, not a run)."""
    if run.status == "done":
        return True
    failure = run.failure or ""
    return run.status == "failed" and failure.startswith((TIMED_OUT, TURN_LIMIT))


def summary(run: Run | None) -> str:
    """What a member's turn came to, for whoever reads it next: its closing summary, or
    ``no result: <why>``."""
    if run is None:
        return "no result: it never started"
    if run.status == "done" and run.summary:
        return run.summary
    if run.status == "done":
        return "no result: it ended without a summary"
    return f"no result: {run.failure or run.status}"


def codes_of(view: SwarmView, slot: int) -> set[str]:
    """Every run that held ``slot``."""
    return {c for c, s in view.angle_of.items() if s == slot}


def _spec(raw: Any, slot: int) -> MemberSpec | None:
    if not isinstance(raw, dict):
        return None
    d = cast(dict[str, Any], raw)
    ask, role = d.get("ask"), d.get("role")
    if not isinstance(ask, str) or role not in ("explorer", "lead", "sublead"):
        return None
    resume, replaces, seconds = d.get("resume"), d.get("replaces"), d.get("max_seconds")
    return MemberSpec(
        slot,
        ask,
        cast(Role, role),
        replaces if isinstance(replaces, str) else None,
        resume if isinstance(resume, str) else None,
        seconds if isinstance(seconds, int) else None,
    )


class Slots:
    """The slot bookkeeping in ``view.state`` (module docstring)."""

    def __init__(self, view: SwarmView) -> None:
        self.view = view
        self.issued = cast(dict[str, int], view.state.setdefault("issued", {}))
        self.asks = cast(dict[str, Any], view.state.setdefault("asks", {}))

    def asked(self, slot: int) -> bool:
        return self.issued.get(str(slot), 0) > 0

    def pending(self, slot: int) -> bool:
        return self.issued.get(str(slot), 0) > self.view.turns.get(slot, 0)

    def ended(self, slot: int) -> Run | None:
        """The slot's run when its latest turn started and ended; else None."""
        if not self.asked(slot) or self.pending(slot) or self.view.active_on(slot):
            return None
        return self.view.last_run(slot)

    def will_resume(self, slot: int) -> bool:
        last = self.view.last_run(slot)
        return last is not None and resumable(last)

    def issue(
        self,
        slot: int,
        ask: str,
        role: Role,
        *,
        max_seconds: int | None = None,
        fresh: bool = False,
    ) -> MemberSpec:
        """The slot's next turn: its run resumed when it can be (``fresh``: a new run)."""
        last = self.view.last_run(slot)
        resume = last.code if last is not None and not fresh and resumable(last) else None
        replaces = last.code if last is not None and resume is None else None
        spec = MemberSpec(slot, ask, role, replaces, resume, max_seconds)
        self.issued[str(slot)] = self.view.turns.get(slot, 0) + 1
        self.asks[str(slot)] = {
            "ask": ask,
            "role": role,
            "resume": resume,
            "replaces": replaces,
            "max_seconds": max_seconds,
        }
        return spec

    def again(self) -> list[MemberSpec]:
        """The asks that never started (none of them active)."""
        out: list[MemberSpec] = []
        for key in sorted(self.issued, key=int):
            slot = int(key)
            if self.pending(slot) and not self.view.active_on(slot):
                spec = _spec(self.asks.get(key), slot)
                if spec is not None:
                    out.append(spec)
        return out
