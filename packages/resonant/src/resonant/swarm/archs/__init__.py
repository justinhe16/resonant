"""A swarm's architectures (PER-390, PER-392): how its member runs are arranged.

One module per architecture, behind :class:`Architecture`: ``plan_initial`` (the members to
start first), ``on_member_end`` (the members to start when one ends, while caps remain) and
``is_finished`` (the swarm has nothing left to do on its own). The engine keeps the state
(:class:`SwarmView`) and starts what they return; an architecture starts nothing itself.

- ``independent`` (PER-390): explorers working alone, one per angle; the engine asks it per
  angle.
- ``lead`` and ``board`` (PER-392) are :class:`Driven`: the engine calls ``advance`` with the
  whole swarm on every tick while it runs, and saves the state it keeps (``SwarmView.state``)
  before it starts what ``advance`` returns. A member slot's turns are counted by the engine
  (``SwarmView.turns``: a start or a resume that went through), so a slot whose turn was asked
  for but never started (a crash, a refusal) is asked for again, and one that started is never
  started twice (``archs/driven.py``).
- ``tournament`` (PER-395) is :class:`Driven` too: explorers propose candidates, the engine
  scores each one by running the owner's scoring command (``swarm/score.py``), and the best
  are kept and evolved round by round (``archs/tournament.py``).

A member a driven architecture resumes (``MemberSpec.resume``) keeps its run, Claude session,
worktree and branch (``ClaudeRunner.resume_member``); its prompt is its next turn's message.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from resonant.store.runs import Role, Run
from resonant.store.swarms import Arch, Post, Swarm

NOT_AVAILABLE = (
    "The {arch} architecture isn't available yet; use lead, board, independent or tournament."
)


@dataclass(frozen=True)
class MemberSpec:
    """One member to start: its angle (an index into ``SwarmView.angles``; for a driven
    architecture, its slot) and its prompt. ``resume``: the ended run to resume with ``ask``
    as its next turn (None: a new run). ``max_seconds``: its own time, under the swarm's."""

    angle: int
    ask: str
    role: Role = "explorer"
    replaces: str | None = None  # the run it replaces after a failure, if any
    resume: str | None = None
    max_seconds: int | None = None


@dataclass(frozen=True)
class Budget:
    """What the swarm has left: seconds (the sooner of its active time and its end), tokens
    and dollars (None: no such cap), and ``fraction``, the smallest share left of any cap it
    has (None: it has none)."""

    seconds: int | None = None
    tokens: int | None = None
    usd: float | None = None
    fraction: float | None = None


def _no_file(_run: Run, _path: str) -> str | None:
    return None


def _no_posts(_after: int | None) -> Sequence[Post]:
    return ()


@dataclass(frozen=True)
class SwarmView:
    """What an architecture sees of a swarm: the row, its angles, its members (oldest first),
    each member's angle, the failures per angle and whether caps remain.

    PER-392, for a driven architecture: ``state`` (its own, a JSON object it may change; the
    engine saves it), ``turns`` (member turns started per slot), ``budget`` (what is left),
    ``read_file`` (a file a member wrote in its worktree, by path under it; None when it
    isn't there or isn't a plain file) and ``posts`` (the board after a post id)."""

    swarm: Swarm
    angles: tuple[str, ...]
    members: tuple[Run, ...] = ()
    angle_of: Mapping[str, int] = field(default_factory=dict[str, int])
    fails: Mapping[int, int] = field(default_factory=dict[int, int])
    can_continue: bool = True
    state: dict[str, Any] = field(default_factory=dict[str, Any])
    turns: Mapping[int, int] = field(default_factory=dict[int, int])
    budget: Budget = field(default_factory=Budget)
    read_file: Callable[[Run, str], str | None] = _no_file
    posts: Callable[[int | None], Sequence[Post]] = _no_posts

    def last_note(self, angle: int) -> str | None:
        """The latest note or summary of the angle's members."""
        for run in reversed(self.members):
            if self.angle_of.get(run.code) == angle and (run.last_note or run.summary):
                return run.last_note or run.summary
        return None

    def active_on(self, angle: int) -> bool:
        return any(r.active and self.angle_of.get(r.code) == angle for r in self.members)

    def last_run(self, angle: int) -> Run | None:
        """The angle's (slot's) latest run."""
        for run in reversed(self.members):
            if self.angle_of.get(run.code) == angle:
                return run
        return None


class Architecture(Protocol):
    name: Arch

    def plan_initial(self, swarm: SwarmView) -> list[MemberSpec]: ...

    def on_member_end(self, swarm: SwarmView, run: Run) -> list[MemberSpec]: ...

    def is_finished(self, swarm: SwarmView) -> bool: ...


@dataclass
class Advance:
    """What a driven architecture wants now: members to start (or resume), and the swarm's
    end (``stop``: its ``stop_reason``; the engine concludes it and stops its members)."""

    start: list[MemberSpec] = field(default_factory=list[MemberSpec])
    stop: str | None = None


class Driven(ABC):
    """PER-392: an architecture the engine drives as a whole (``lead``, ``board``).

    ``split``: the engine asks the lead model for one angle per agent first (False: the
    angles are :meth:`labels`, one per slot). ``advance`` is the whole decision; the PER-390
    interface is written in its terms for callers that only know that one (the engine calls
    ``advance`` itself, so the state it changes is saved)."""

    name: Arch
    split: bool = True

    @abstractmethod
    def advance(self, swarm: SwarmView) -> Advance: ...

    def labels(self, agents: int) -> list[str]:
        """The slots' names when the architecture doesn't split the goal (``split`` False)."""
        return [f"agent {i + 1}" for i in range(agents)]

    def on_resume(self, swarm: SwarmView) -> dict[str, str]:
        """The swarm resumes after a pause: the next-turn prompts of parked members (run code
        to prompt); none by default (they go on with what they had)."""
        return {}

    def plan_initial(self, swarm: SwarmView) -> list[MemberSpec]:
        return self.advance(swarm).start

    def on_member_end(self, swarm: SwarmView, run: Run) -> list[MemberSpec]:
        return self.advance(swarm).start

    def is_finished(self, swarm: SwarmView) -> bool:
        return self.advance(swarm).stop is not None


def get(arch: str) -> Architecture | Driven | None:
    """The architecture named ``arch``, or None when it isn't available yet."""
    from resonant.swarm.archs import board, independent, lead, tournament

    found: dict[str, Architecture | Driven] = {
        "independent": independent.ARCH,
        "lead": lead.ARCH,
        "board": board.ARCH,
        "tournament": tournament.ARCH,
    }
    return found.get(arch)


def resolve(arch: str, *, asked: bool) -> tuple[str, str | None]:
    """The architecture a swarm runs and why it isn't the one named: an asked-for one that
    isn't available is refused (the caller's job, :func:`get`); the configured default
    (``asked`` False) that isn't available falls back to ``independent``."""
    if asked or get(arch) is not None:
        return arch, None
    return "independent", f"{arch} isn't available yet, so independent"


def roster(arch: str, agents: int) -> list[tuple[Role, int]]:
    """Each role and how many members hold it at once (the README's, PER-392)."""
    if arch == "lead":
        from resonant.swarm.archs.rounds import layout

        lay = layout(agents)
        roles: list[tuple[Role, int]] = [("lead", 1)]
        if lay.subleads:
            roles.append(("sublead", len(lay.subleads)))
        return [*roles, ("explorer", len(lay.explorers))]
    return [("explorer", agents)]
