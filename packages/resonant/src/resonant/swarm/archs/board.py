"""``board`` (PER-392): long-lived explorers, no lead; they steer themselves on the board.

Each agent starts with the goal, a distinct starting angle (the lead model's one-shot split,
as in ``independent``) and the board rules (``prompts.BOARD_RULES``): read the board since the
last post seen, pick a thread, check it isn't claimed by an open ``exploring`` post, claim it,
work, post the ``result``, repeat. When an agent's turn ends (its own stop, or its time or
turn limit) and caps remain, the engine resumes the same session with the posts it hasn't
seen (ids and short bodies) and the budget left. An agent whose run failed otherwise gets a
new run in its place; one that failed twice is dropped (the swarm ends on its own only when
every agent is dropped). A cancelled agent isn't restarted.

About one post in five should be a ``critique`` replying to another agent's ``result``: the
engine counts from the board (:func:`ratio`) and an agent far below it (:func:`behind`) gets
a reminder in its next resume prompt. A paused swarm's parked agents resume with the posts
they missed while it was paused (:meth:`Board.on_resume`).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import cast

from resonant.store.runs import Run
from resonant.store.swarms import Arch, Post
from resonant.swarm import prompts
from resonant.swarm.archs import Advance, Driven, SwarmView
from resonant.swarm.archs.driven import MAX_FAILS, TURN_LIMIT, Slots, codes_of, resumable

TARGET = 5  # about one post in this many should be a critique
REMIND_AFTER = 5  # posts an agent makes before its ratio is judged
FAR_BELOW = 0.5  # under this share of the target ratio is "far below"


@dataclass(frozen=True)
class Ratio:
    posts: int  # the agent's posts
    critiques: int  # its critiques that reply to another agent's result


def ratio(posts: Sequence[Post], authors: Collection[str]) -> Ratio:
    """An agent's posts and the critiques among them that reply to another agent's
    ``result`` (``authors``: every run that held its place)."""
    by_id = {p.id: p for p in posts}
    mine = [p for p in posts if p.run_code in authors]
    crit = 0
    for p in mine:
        target = by_id.get(p.reply_to) if p.reply_to is not None else None
        if p.kind == "critique" and target is not None and target.kind == "result":
            crit += target.run_code not in authors
    return Ratio(len(mine), crit)


def behind(r: Ratio) -> bool:
    """Far below one critique in ``TARGET`` posts, once it has posted ``REMIND_AFTER``."""
    return r.posts >= REMIND_AFTER and r.critiques * TARGET < r.posts * FAR_BELOW


def _why(run: Run) -> str:
    if (run.failure or "").startswith(TURN_LIMIT):
        return "Your last turn hit its turn limit; pick up where you stopped."
    if run.status == "failed":
        return "Your last turn ran out of its time; pick up where you stopped."
    return "Your last turn ended."


class Board(Driven):
    name: Arch = "board"
    split = True

    def advance(self, swarm: SwarmView) -> Advance:
        v = swarm
        slots = Slots(v)
        out = Advance(start=slots.again())
        seen = cast(dict[str, int], v.state.setdefault("seen", {}))
        fails = cast(dict[str, int], v.state.setdefault("fails", {}))
        dropped = cast(list[int], v.state.setdefault("dropped", []))
        posts = list(v.posts(None))
        last = posts[-1].id if posts else 0
        of = len(v.angles)
        budget = prompts.budget_line(v.budget.seconds, v.budget.tokens, v.budget.usd)
        for slot in range(of):
            key = str(slot)
            if slot in dropped or slots.pending(slot) or v.active_on(slot):
                continue

            if not slots.asked(slot):
                seen[key] = last
                out.start.append(slots.issue(slot, self._first(v, slot, budget), "explorer"))
                continue
            run = slots.ended(slot)
            if run is None:
                continue
            if run.status == "cancelled":
                dropped.append(slot)
                continue
            if not resumable(run):
                fails[key] = fails.get(key, 0) + 1
                if fails[key] >= MAX_FAILS:
                    dropped.append(slot)
                    continue
                seen[key] = last
                text = self._first(v, slot, budget, replaced=True)
                out.start.append(slots.issue(slot, text, "explorer", fresh=True))
                continue
            text = self._resume(v, slot, posts, seen, budget, why=_why(run))
            out.start.append(slots.issue(slot, text, "explorer"))
        if of and len(dropped) >= of:
            out.stop = "finished"
        return out

    def on_resume(self, swarm: SwarmView) -> dict[str, str]:
        """Each parked agent's next turn carries the posts it missed while paused."""
        seen = cast(dict[str, int], swarm.state.setdefault("seen", {}))
        posts = list(swarm.posts(None))
        budget = prompts.budget_line(swarm.budget.seconds, swarm.budget.tokens, swarm.budget.usd)
        out: dict[str, str] = {}
        for slot in range(len(swarm.angles)):
            run = swarm.last_run(slot)
            if run is None or not run.active or run.status == "running":
                continue
            out[run.code] = self._resume(swarm, slot, posts, seen, budget, why="", paused=True)
        return out

    def _first(self, v: SwarmView, slot: int, budget: str, *, replaced: bool = False) -> str:
        s = v.swarm
        return prompts.board_first(
            s.code,
            s.goal,
            angle=v.angles[slot],
            n=slot + 1,
            of=len(v.angles),
            folder=prompts.folder(s.slug),
            budget=budget,
            replaced=replaced,
        )

    def _resume(
        self,
        v: SwarmView,
        slot: int,
        posts: Sequence[Post],
        seen: dict[str, int],
        budget: str,
        *,
        why: str,
        paused: bool = False,
    ) -> str:
        key = str(slot)
        authors = codes_of(v, slot)
        new = [p for p in posts if p.id > seen.get(key, 0) and p.run_code not in authors]
        seen[key] = posts[-1].id if posts else seen.get(key, 0)
        mine = ratio(posts, authors)
        s = v.swarm
        return prompts.board_resume(
            s.code,
            s.goal,
            angle=v.angles[slot],
            n=slot + 1,
            of=len(v.angles),
            posts=prompts.posts_text([(p.id, p.run_code, p.kind, p.body) for p in new]),
            why=why,
            remind=(mine.posts, mine.critiques) if behind(mine) else None,
            budget=budget,
            paused=paused,
        )


ARCH = Board()
