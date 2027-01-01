"""A swarm's architectures (PER-390): how its member runs are arranged.

One module per architecture, behind :class:`Architecture`: ``plan_initial`` (the members to
start first), ``on_member_end`` (the members to start when one ends, while caps remain) and
``is_finished`` (the swarm has nothing left to do on its own). The engine keeps the state
(:class:`SwarmView`) and starts what they return; an architecture starts nothing itself.

Only ``independent`` (explorers working alone, one per angle) is implemented; ``lead``,
``board`` and ``tournament`` are refused with "not available yet" (:func:`get`), and the
configured default ``lead`` falls back to ``independent`` (:func:`resolve`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from resonant.store.runs import Role, Run
from resonant.store.swarms import Arch, Swarm

NOT_AVAILABLE = "The {arch} architecture isn't available yet; use independent."


@dataclass(frozen=True)
class MemberSpec:
    """One member to start: its angle (an index into ``SwarmView.angles``) and its prompt."""

    angle: int
    ask: str
    role: Role = "explorer"
    replaces: str | None = None  # the run it replaces after a failure, if any


@dataclass(frozen=True)
class SwarmView:
    """What an architecture sees of a swarm: the row, its angles, its members (oldest first),
    each member's angle, the failures per angle and whether caps remain."""

    swarm: Swarm
    angles: tuple[str, ...]
    members: tuple[Run, ...] = ()
    angle_of: Mapping[str, int] = field(default_factory=dict[str, int])
    fails: Mapping[int, int] = field(default_factory=dict[int, int])
    can_continue: bool = True

    def last_note(self, angle: int) -> str | None:
        """The latest note or summary of the angle's members."""
        for run in reversed(self.members):
            if self.angle_of.get(run.code) == angle and (run.last_note or run.summary):
                return run.last_note or run.summary
        return None

    def active_on(self, angle: int) -> bool:
        return any(r.active and self.angle_of.get(r.code) == angle for r in self.members)


class Architecture(Protocol):
    name: Arch

    def plan_initial(self, swarm: SwarmView) -> list[MemberSpec]: ...

    def on_member_end(self, swarm: SwarmView, run: Run) -> list[MemberSpec]: ...

    def is_finished(self, swarm: SwarmView) -> bool: ...


def get(arch: str) -> Architecture | None:
    """The architecture named ``arch``, or None when it isn't available yet."""
    from resonant.swarm.archs import independent

    found: dict[str, Architecture] = {"independent": independent.ARCH}
    return found.get(arch)


def resolve(arch: str, *, asked: bool) -> tuple[str, str | None]:
    """The architecture a swarm runs and why it isn't the one named: an asked-for one that
    isn't available is refused (the caller's job, :func:`get`); the configured default
    (``asked`` False) that isn't available yet falls back to ``independent``."""
    if asked or get(arch) is not None:
        return arch, None
    return "independent", f"{arch} isn't available yet, so independent"
