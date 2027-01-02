"""The ``lead`` architecture's round plans and fan-out (PER-392). Pure.

A coordinator (the lead, or a sub-lead) ends each planning turn with a plan file,
``swarms/<slug>/plan/round-<n>.json`` (a sub-lead's under ``plan/sublead-<k>/``, and from its
second brief on under ``plan/sublead-<k>/brief-<b>/``)::

    {"round": 2, "assignments": [{"objective": "...", "boundaries": "...",
                                  "output": "...", "budget_minutes": 30}]}

or ``{"round": 2, "done": true, "reason": "..."}`` when the goal is finished. :func:`parse`
checks it and says what is wrong in one line (the coordinator gets that line back once).

:func:`layout` is who coordinates whom: up to 8 agents, one lead and the rest explorers; more
than 8, the lead assigns to sub-leads, each owning at most 5 explorers (gains flatten at 3 to
5 agents per coordinator), two levels at most.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

LEAD = 0  # the lead's slot
SUBLEADS_OVER = 8  # more agents than this: the lead assigns to sub-leads
PER_COORDINATOR = 5  # explorers a sub-lead owns at most
FILE_MAX = 64 * 1024  # a plan file larger than this is refused
TEXT_MAX = 2000  # an assignment's objective, boundaries and output
REASON_MAX = 1000
BUDGET_MIN = 1  # budget_minutes, at least
FIELDS = ("objective", "boundaries", "output")


@dataclass(frozen=True)
class Assignment:
    objective: str
    boundaries: str
    output: str
    budget_minutes: int

    def json(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "boundaries": self.boundaries,
            "output": self.output,
            "budget_minutes": self.budget_minutes,
        }


@dataclass(frozen=True)
class Plan:
    round: int
    assignments: tuple[Assignment, ...] = ()
    done: bool = False
    reason: str = ""


def plan_path(folder: str, coordinator: int, n: int, layout: Layout, brief: int = 1) -> str:
    """Where coordinator ``coordinator`` writes round ``n``'s plan, under the swarm's folder.
    PER-398: a sub-lead briefed again (``brief`` 2 on) resumes in the same worktree, where its
    last brief's ``round-1.json`` is still there: each later brief has its own folder, so an
    old plan is never read as the new one."""
    if coordinator == LEAD:
        return f"{folder}plan/round-{n}.json"
    sub = f"sublead-{layout.subleads.index(coordinator) + 1}/"
    if brief > 1:
        sub += f"brief-{brief}/"
    return f"{folder}plan/{sub}round-{n}.json"


def parse(text: str | None, *, n: int, most: int, max_minutes: int | None) -> Plan | str:
    """Round ``n``'s plan, or what is wrong with it (one line, never the file's text). ``most``:
    the assignments it may hold (the coordinator's workers); ``max_minutes``: a larger
    ``budget_minutes`` is cut to it (the time left), not refused."""
    if text is None:
        return "there is no plan file (write it, then end your turn)"
    if len(text.encode()) > FILE_MAX:
        return f"the plan file is over {FILE_MAX // 1024} KB"
    try:
        raw: Any = json.loads(text)
    except ValueError as e:
        return f"the plan isn't valid JSON ({type(e).__name__} at line {getattr(e, 'lineno', '?')})"
    if not isinstance(raw, dict):
        return "the plan must be one JSON object"
    d = cast(dict[str, Any], raw)
    if d.get("round") != n or isinstance(d.get("round"), bool):
        return f'"round" must be {n}'
    done = d.get("done", False)
    if not isinstance(done, bool):
        return '"done" must be true or false'
    if done:
        reason = d.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return 'a plan with "done": true needs a "reason"'
        if len(reason) > REASON_MAX:
            return f'"reason" is over {REASON_MAX} characters'
        return Plan(n, done=True, reason=" ".join(reason.split()))
    items = d.get("assignments")
    if not isinstance(items, list) or not items:
        return 'the plan needs a non-empty "assignments" list (or "done": true with a "reason")'
    listed = cast(list[Any], items)
    if len(listed) > most:
        return f"the plan has {len(listed)} assignments; you have {most} to assign to"
    out: list[Assignment] = []
    for i, item in enumerate(listed, 1):
        got = _assignment(item, i, max_minutes)
        if isinstance(got, str):
            return got
        out.append(got)
    seen: set[str] = set()
    for i, a in enumerate(out, 1):
        key = " ".join(a.objective.lower().split())
        if key in seen:
            return f"assignment {i} has the same objective as an earlier one"
        seen.add(key)
    return Plan(n, tuple(out))


def _assignment(item: Any, i: int, max_minutes: int | None) -> Assignment | str:
    if not isinstance(item, dict):
        return f"assignment {i} must be an object"
    a = cast(dict[str, Any], item)
    texts: list[str] = []
    for key in FIELDS:
        value = a.get(key)
        if not isinstance(value, str) or not value.strip():
            return f'assignment {i} needs a non-empty "{key}"'
        if len(value) > TEXT_MAX:
            return f'assignment {i}\'s "{key}" is over {TEXT_MAX} characters'
        texts.append(" ".join(value.split()))
    minutes = a.get("budget_minutes")
    if not isinstance(minutes, int) or isinstance(minutes, bool) or minutes < BUDGET_MIN:
        return f'assignment {i} needs "budget_minutes", a whole number of at least {BUDGET_MIN}'
    if max_minutes is not None:
        minutes = max(BUDGET_MIN, min(minutes, max_minutes))
    return Assignment(texts[0], texts[1], texts[2], minutes)


@dataclass(frozen=True)
class Layout:
    """Who coordinates whom: ``subleads`` (slots) and each explorer's coordinator."""

    agents: int
    subleads: tuple[int, ...]
    owner: Mapping[int, int]  # explorer slot -> its coordinator's slot

    @property
    def explorers(self) -> tuple[int, ...]:
        return tuple(sorted(self.owner))

    @property
    def coordinators(self) -> tuple[int, ...]:
        return (LEAD, *self.subleads)

    def workers(self, coordinator: int) -> tuple[int, ...]:
        """The slots a coordinator assigns to: the lead's sub-leads (when it has any), else
        its explorers."""
        if coordinator == LEAD and self.subleads:
            return self.subleads
        return tuple(s for s in self.explorers if self.owner[s] == coordinator)

    def role(self, slot: int) -> str:
        if slot == LEAD:
            return "lead"
        return "sublead" if slot in self.subleads else "explorer"


def layout(agents: int) -> Layout:
    """The lead, sub-leads (over ``SUBLEADS_OVER`` agents: as few as give each at most
    ``PER_COORDINATOR`` explorers) and explorers of a ``lead`` swarm of ``agents``."""
    if agents < 2:
        raise ValueError("a lead swarm needs at least 2 agents")
    if agents <= SUBLEADS_OVER:
        return Layout(agents, (), dict.fromkeys(range(1, agents), LEAD))
    n_sub = math.ceil((agents - 1) / (PER_COORDINATOR + 1))
    subleads = tuple(range(1, n_sub + 1))
    explorers = range(n_sub + 1, agents)
    owner = {slot: subleads[i % n_sub] for i, slot in enumerate(explorers)}
    return Layout(agents, subleads, owner)


def labels(agents: int) -> list[str]:
    """Each slot's name (the swarm's angles for ``lead``: the end line names them)."""
    lay = layout(agents)
    names: list[str] = []
    for slot in range(agents):
        role = lay.role(slot)
        if role == "lead":
            names.append("lead")
        elif role == "sublead":
            names.append(f"sub-lead {lay.subleads.index(slot) + 1}")
        else:
            names.append(f"explorer {lay.explorers.index(slot) + 1}")
    return names
