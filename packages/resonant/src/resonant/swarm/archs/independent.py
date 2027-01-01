"""``independent`` (PER-390): explorers working alone, one per angle.

The engine has the lead model split the goal into N distinct angles once; this starts one
explorer per angle. When an explorer ends and caps remain, the angle gets a new explorer
("continue: dig deeper or take an adjacent idea you noted"). One that fails (a crash, the disk
cap) is replaced once; a second failure of the same angle is recorded (the engine keeps the
count) and the angle is not retried. The swarm is finished on its own only when every angle
has failed twice; otherwise its caps stop it.
"""

from __future__ import annotations

from resonant.store.runs import Run
from resonant.store.swarms import Arch
from resonant.swarm import prompts
from resonant.swarm.archs import MemberSpec, SwarmView

MAX_FAILS = 2  # an angle whose explorers failed this many times is dropped
TIMED_OUT = "timed out at "  # runners.claude.TIMED_OUT: the swarm's own time, not a failure


def failed(run: Run) -> bool:
    """A failure that counts against the angle: not a stop by the swarm or the owner, and not
    the member's time (which is the swarm's remaining time)."""
    return run.status == "failed" and not (run.failure or "").startswith(TIMED_OUT)


class Independent:
    name: Arch = "independent"

    def plan_initial(self, swarm: SwarmView) -> list[MemberSpec]:
        n = len(swarm.angles)
        return [
            MemberSpec(i, prompts.member_ask(swarm.swarm.code, swarm.swarm.goal, a, i + 1, n))
            for i, a in enumerate(swarm.angles)
        ]

    def on_member_end(self, swarm: SwarmView, run: Run) -> list[MemberSpec]:
        angle = swarm.angle_of.get(run.code)
        if angle is None or not swarm.can_continue or run.status == "cancelled":
            return []
        if swarm.active_on(angle):  # already replaced (a repeated end)
            return []
        bad = failed(run)
        if bad and swarm.fails.get(angle, 0) >= MAX_FAILS:
            return []
        s = swarm.swarm
        ask = prompts.continue_ask(s.code, s.goal, swarm.angles[angle], swarm.last_note(angle),
                                   replaced=bad)  # fmt: skip
        return [MemberSpec(angle, ask, replaces=run.code if bad else None)]

    def is_finished(self, swarm: SwarmView) -> bool:
        return all(swarm.fails.get(i, 0) >= MAX_FAILS for i in range(len(swarm.angles)))


ARCH = Independent()
