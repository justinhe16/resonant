"""``lead`` (PER-392): a lead plans rounds and Resonant runs them.

Slots (``rounds.layout``): 0 is the lead (``role="lead"``, the lead model); over 8 agents the
next ones are sub-leads (``role="sublead"``, the lead model, at most 5 explorers each); the
rest are explorers (the explorer model). Each coordinator (the lead, a sub-lead) goes round by
round, driven by the engine, never by the coordinator starting processes:

1. ``plan``: its turn ends with ``swarms/<slug>/plan/round-<n>.json``. The engine reads the
   file from its worktree and checks it (``rounds.parse``). A bad plan goes back once with
   the error; a second one ends the swarm (a sub-lead: its assignment, reported as "no
   result"). ``done`` ends the swarm (a sub-lead: reports up), except that the lead is asked
   once for adjacent directions while more than a quarter of every budget is left.
2. ``work``: one worker per assignment: an explorer resumed (or started) with its objective,
   boundaries, output and ``budget_minutes`` as its own time; a sub-lead with the assignment
   as its brief, running its own rounds until it writes ``done`` or the brief's minutes (in
   the swarm's active time, so a pause doesn't eat them) run out.
3. Every worker ended: the coordinator is resumed with each worker's summary (``no result:
   <why>`` when there is none), its result post ids and the board's new posts (ids and short
   bodies, not transcripts), then plans round n+1.

The lead is the single point of failure: a run that fails (not its time or turn limit, which
resume it) is replaced once from the last round's state; a second failure ends the swarm. A
cancelled lead ends it; a cancelled worker isn't assigned again. The swarm never ends on its
own otherwise: only a cap, a cancel, or the ``done`` rule.
"""

from __future__ import annotations

import math
from typing import Any, cast

from resonant.store.runs import Role, Run
from resonant.store.swarms import Arch
from resonant.swarm import prompts
from resonant.swarm.archs import Advance, Driven, SwarmView
from resonant.swarm.archs import rounds as r
from resonant.swarm.archs.driven import MAX_FAILS, Slots, codes_of, resumable, summary

MAX_TRIES = 2  # plans a coordinator may write for one round before it is given up
MORE_IF_LEFT = 0.25  # ``done`` with more than this share of every budget left: asked once


def _node(**extra: Any) -> dict[str, Any]:
    return {"round": 1, "phase": "plan", "tries": 0, "fails": 0, "tasks": {}, **extra}


class _Tick:
    """One ``advance``: the view, the layout, the slots and the coordinators' nodes."""

    def __init__(self, view: SwarmView) -> None:
        self.v = view
        self.s = view.swarm
        self.lay = r.layout(view.swarm.max_agents)
        self.names = r.labels(view.swarm.max_agents)
        self.slots = Slots(view)
        self.nodes = cast(dict[str, dict[str, Any]], view.state.setdefault("nodes", {}))
        self.dropped = cast(list[int], view.state.setdefault("dropped", []))
        self.out = Advance(start=self.slots.again())
        self.folder = prompts.folder(view.swarm.slug)
        posts = view.posts(None)
        self.last_post = posts[-1].id if posts else 0

    def run(self) -> Advance:
        if "0" not in self.nodes:
            self.nodes["0"] = _node(since=self.last_post)
            workers = self.lay.workers(r.LEAD)
            text = prompts.lead_first(
                self.s.code,
                self.s.goal,
                path=self._path(r.LEAD, 1),
                folder=self.folder,
                most=len(workers),
                subleads=bool(self.lay.subleads),
                budget=self._budget(),
            )
            self._issue(r.LEAD, text)
            return self.out
        for coord in reversed(self.lay.coordinators):  # sub-leads first: they report up
            node = self.nodes.get(str(coord))
            if node is None or self.out.stop is not None:
                continue
            if node["phase"] == "plan":
                self._planned(coord, node)
            elif node["phase"] == "work":
                self._worked(coord, node)
        return self.out

    # -- a coordinator's turn ended: its plan -------------------------------------------------

    def _planned(self, coord: int, node: dict[str, Any]) -> None:
        run = self.slots.ended(coord)
        if run is None:
            return
        n = int(node["round"])
        if run.status == "cancelled":
            self._give_up(coord, node, "was cancelled")
            return
        if not resumable(run):
            node["fails"] = int(node["fails"]) + 1
            if node["fails"] >= MAX_FAILS:
                self._give_up(coord, node, f"failed twice ({prompts.clip(run.failure or '', 120)})")
                return
            self._restart(coord, node, n)
            return
        workers = self._workers(coord)
        if not workers:
            self._give_up(coord, node, "has no workers left")
            return
        path = self._path(coord, n)
        got = r.parse(
            self.v.read_file(run, path),
            n=n,
            most=len(workers),
            max_minutes=self._max_minutes(coord),
        )
        if isinstance(got, str):
            node["tries"] = int(node["tries"]) + 1
            if node["tries"] >= MAX_TRIES:
                self._give_up(coord, node, f"wrote an invalid round {n} plan twice ({got})")
                return
            self._issue(
                coord,
                prompts.coord_invalid(
                    self.s.code,
                    n=n,
                    label=self.names[coord],
                    path=path,
                    error=got,
                    budget=self._budget(),
                ),
            )
            return
        if got.done:
            left = self.v.budget.fraction
            if (
                coord == r.LEAD
                and not node.get("more")
                and left is not None
                and left > MORE_IF_LEFT
            ):
                node["more"], node["tries"] = True, 0
                self._issue(
                    coord,
                    prompts.lead_more(
                        self.s.code, n=n, path=path, reason=got.reason, budget=self._budget()
                    ),
                )
                return
            self._finish(coord, node, got.reason, run)
            return
        node.update(tries=0, phase="work", tasks={})
        for worker, a in zip(workers, got.assignments, strict=False):
            node["tasks"][str(worker)] = {**a.json(), "since": self.last_post}
            if self.lay.role(worker) == "sublead":
                self._brief(worker, a)
            else:
                self._assign(worker, n, a)

    def _assign(self, worker: int, n: int, a: r.Assignment) -> None:
        text = prompts.explorer_ask(
            self.s.code,
            self.s.goal,
            n=n,
            label=self.names[worker],
            objective=a.objective,
            boundaries=a.boundaries,
            output=a.output,
            minutes=a.budget_minutes,
            budget=self._budget(),
            resumed=self.slots.will_resume(worker),
        )
        self._issue(worker, text, max_seconds=a.budget_minutes * 60)

    def _brief(self, worker: int, a: r.Assignment) -> None:
        deadline = self.s.active_seconds + a.budget_minutes * 60
        # PER-398: counted, so a re-briefed sub-lead writes (and is read) at a new path
        nth = int(self.nodes.get(str(worker), {}).get("brief_no", 0)) + 1
        self.nodes[str(worker)] = _node(brief=a.json(), deadline=deadline, since=self.last_post,
                                        brief_no=nth)  # fmt: skip
        k = self.lay.subleads.index(worker) + 1
        text = prompts.sublead_brief(
            self.s.code,
            self.s.goal,
            k=k,
            objective=a.objective,
            boundaries=a.boundaries,
            output=a.output,
            minutes=a.budget_minutes,
            path=self._path(worker, 1),
            folder=self.folder,
            most=len(self._workers(worker)),
            budget=self._budget(),
            resumed=self.slots.will_resume(worker),
        )
        self._issue(worker, text)

    # -- a round's workers all ended: the reports ---------------------------------------------

    def _worked(self, coord: int, node: dict[str, Any]) -> None:
        tasks = cast(dict[str, dict[str, Any]], node["tasks"])
        for key in tasks:
            w = int(key)
            if self.lay.role(w) == "sublead":
                if self.nodes.get(key, {}).get("phase") != "done":
                    return
            elif self.slots.ended(w) is None:
                return
        report = self._report(coord, node, tasks)
        n = int(node["round"]) + 1
        node.update(round=n, phase="plan", tasks={}, last=report[: prompts.REPORT_MAX])
        deadline = node.get("deadline")
        late = isinstance(deadline, (int, float)) and self.s.active_seconds >= deadline
        if coord != r.LEAD and late:
            node.update(phase="done", result=f"its time ran out after round {n - 1}. {report}")
            return
        text = prompts.coord_round(
            self.s.code,
            n=n,
            label=self.names[coord],
            path=self._path(coord, n),
            report=report,
            budget=self._budget(),
        )
        self._issue(coord, text)

    def _report(self, coord: int, node: dict[str, Any], tasks: dict[str, dict[str, Any]]) -> str:
        lines: list[str] = []
        for key, task in tasks.items():
            w = int(key)
            codes = codes_of(self.v, w)
            last = self.v.last_run(w)
            if self.lay.role(w) == "sublead":
                said = str(
                    self.nodes.get(key, {}).get("result") or "no result: it ended without one"
                )
            else:
                said = summary(last)
            since = task.get("since")
            results = [
                p.id
                for p in self.v.posts(since if isinstance(since, int) else None)
                if p.kind == "result" and p.run_code in codes
            ]
            lines.append(
                prompts.report_line(
                    self.names[w],
                    last.code if last else "-",
                    str(task.get("objective") or ""),
                    said,
                    results,
                )
            )
        since = node.get("since")
        new = self.v.posts(since if isinstance(since, int) else None)
        node["since"] = self.last_post
        posts = prompts.posts_text([(p.id, p.run_code, p.kind, p.body) for p in new])
        return "\n".join(lines) + "\n\n" + posts

    # -- ends ---------------------------------------------------------------------------------

    def _finish(self, coord: int, node: dict[str, Any], reason: str, run: Run) -> None:
        if coord == r.LEAD:
            self.out.stop = f"the lead finished: {prompts.clip(reason, 200)}"
            return
        said = f"done: {reason}"
        if run.summary:
            said += f" Summary: {run.summary}"
        node.update(phase="done", result=said)

    def _give_up(self, coord: int, node: dict[str, Any], why: str) -> None:
        if coord == r.LEAD:
            self.out.stop = f"the lead {why}"
            return
        node.update(phase="done", result=f"no result: the sub-lead {why}")

    def _restart(self, coord: int, node: dict[str, Any], n: int) -> None:
        brief = node.get("brief")
        text = prompts.coord_restart(
            self.s.code,
            self.s.goal,
            label=self.names[coord],
            n=n,
            path=self._path(coord, n),
            folder=self.folder,
            most=len(self._workers(coord)),
            last=node.get("last") if isinstance(node.get("last"), str) else None,
            brief=str(cast(dict[str, Any], brief).get("objective"))
            if isinstance(brief, dict)
            else None,
            budget=self._budget(),
        )
        self._issue(coord, text, fresh=True)

    # -- helpers ------------------------------------------------------------------------------

    def _issue(
        self, slot: int, text: str, *, max_seconds: int | None = None, fresh: bool = False
    ) -> None:
        role = cast(Role, self.lay.role(slot))
        self.out.start.append(
            self.slots.issue(slot, text, role, max_seconds=max_seconds, fresh=fresh)
        )

    def _workers(self, coord: int) -> list[int]:
        """The coordinator's workers still in the swarm (a cancelled one isn't)."""
        out: list[int] = []
        for w in self.lay.workers(coord):
            last = self.v.last_run(w)
            if last is not None and last.status == "cancelled" and w not in self.dropped:
                self.dropped.append(w)
            if w not in self.dropped:
                out.append(w)
        return out

    def _path(self, coord: int, n: int) -> str:
        nth = self.nodes.get(str(coord), {}).get("brief_no", 1)
        return r.plan_path(self.folder, coord, n, self.lay, nth if isinstance(nth, int) else 1)

    def _max_minutes(self, coord: int) -> int | None:
        """The most an assignment may take: the swarm's time left, and a sub-lead's brief."""
        left: list[float] = []
        if self.v.budget.seconds is not None:
            left.append(self.v.budget.seconds)
        deadline = self.nodes.get(str(coord), {}).get("deadline")
        if coord != r.LEAD and isinstance(deadline, (int, float)):
            left.append(deadline - self.s.active_seconds)
        return None if not left else max(r.BUDGET_MIN, math.floor(min(left) / 60))

    def _budget(self) -> str:
        b = self.v.budget
        return prompts.budget_line(b.seconds, b.tokens, b.usd)


class Lead(Driven):
    name: Arch = "lead"
    split = False  # the lead plans; no one-shot split

    def labels(self, agents: int) -> list[str]:
        return r.labels(agents)

    def advance(self, swarm: SwarmView) -> Advance:
        return _Tick(swarm).run()


ARCH = Lead()
