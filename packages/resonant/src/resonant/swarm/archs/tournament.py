"""``tournament`` (PER-395): candidates scored by a real measurement, the best kept and evolved.

For goals with a number to optimize. The owner gives a scoring command (``score=`` on
``/swarm``, ``score_cmd`` on ``start_swarm``; ``swarms.score_cmd``), a shell command run in a
candidate's folder that prints one JSON line ``{"score": <number>, ...}``, and ``direction``
(``max``, the default, or ``min``). Pure: the engine scores (``swarm/score.py``) and writes
the files; this module decides.

Slots are explorers (``agent 1`` .. ``agent N``, no split), one run each, resumed every round.
A round goes:

1. ``propose``: each explorer is asked for ``candidates_per_agent`` (K) candidates with ids
   Resonant gives (``r<round>-a<agent>-<j>``), each a folder
   ``swarms/<slug>/candidates/<id>/`` with an ``idea.md`` whose ``Parent:`` line names the
   survivor it mutates, the two it combines, or ``none`` (a fresh idea), plus whatever the
   scoring command needs. Round 0 is all fresh; from round 1 one candidate a round is asked
   to be fresh (rotating over the explorers), so the swarm doesn't collapse onto one line.
2. ``score``: once every explorer's turn ended, each candidate with an ``idea.md`` is
   registered (``pending``) and the engine scores them one by one, recording each result
   here as it lands (:func:`record`): ``scored`` (the mean of ``score_runs`` runs),
   ``failed`` (it failed, timed out, printed no score) or ``disqualified`` (it changed the
   scoring command's files or a held-out path). A pause stops scoring between candidates:
   finished ones keep their scores, the rest stay pending.
3. rank: the previous survivors and the round's scored candidates by score (ties: the earlier
   candidate), the top ``keep`` (default: half the round's candidates, at least 2) survive.
   ``rounds/round-<n>.json`` lists every candidate of the round with its parent, author, score,
   status and whether it survived (:func:`round_files`). Then the next round's asks carry the
   survivors (idea, score, diff from parent) and the round's results.

Board posts (``proposal``, ``critique``) are welcome and never touch a ranking: only scores do.
The swarm ends at a cap, a cancel, when every explorer dropped out (a slot whose runs failed
twice, or was cancelled), or when the best score hasn't improved for ``patience`` rounds: the
first time, the next round asks every explorer for fresh directions instead; after that, it
concludes. The cursor (``round``, ``best_score``, ``stale_rounds``, :func:`cursor`) also goes
to the swarm's task checkpoint.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

from resonant.store.swarms import Arch, Swarm
from resonant.swarm import prompts
from resonant.swarm.archs import Advance, Driven, SwarmView
from resonant.swarm.archs.driven import MAX_FAILS, Slots, resumable

Direction = Literal["max", "min"]
Status = Literal["pending", "scored", "failed", "disqualified"]

PLAN_KV = "swarm.plan:"  # engine.PLAN_KV: the plan whose ``state`` this module keeps
IDEA = "idea.md"
IDEA_MAX = 1500  # an idea's text kept (and shown to the explorers)
IDEA_SHOWN = 600
DIFF_SHOWN = 1500
SURVIVORS_SHOWN = 10
RESULTS_SHOWN = 40
HOLDOUT_MAX = 20
PATH_MAX = 300
SCORE_RUNS_MAX = 10
SCORE_MAX = 500  # the scoring command's characters (tools.swarms.SCORE_MAX)
_ID = re.compile(r"r\d{1,4}-a\d{1,3}-\d{1,2}")
_PARENT = re.compile(r"^\s*(?:[-*]\s*)?\**parents?\**\s*:\s*(.*)$", re.IGNORECASE)
_PATH_BAD = re.compile(r"[\x00-\x1f\x7f\\]")
EXAMPLE = (
    '/swarm make the parser faster arch=tournament score="python3 bench/score.py" '
    "direction=min holdout=bench/data"
)
NEEDS_SCORE = (
    "A tournament swarm needs a scoring command: a shell command run in each candidate's "
    'folder that prints one JSON line like {"score": 12.5}. For example: ' + EXAMPLE
)


# --- setup -----------------------------------------------------------------------------------


def clean_path(text: str) -> str | None:
    """A held-out path as the engine keeps it (relative to the research repo's root, no
    ``..``, no leading ``/``, no trailing ``/``), or None when it isn't one."""
    p = text.strip()
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    if not p or len(p) > PATH_MAX or p.startswith("/") or _PATH_BAD.search(p):
        return None
    parts = p.split("/")
    if any(part in ("", ".", "..") for part in parts) or parts[0] == ".git":
        return None
    return p


@dataclass(frozen=True)
class Setup:
    """What a tournament swarm was started with (kept in its state, so a config change never
    moves a running swarm)."""

    direction: Direction = "max"
    holdout: tuple[str, ...] = ()
    score_runs: int = 1
    k: int = 2  # candidates per agent a round
    keep: int | None = None
    patience: int = 3
    timeout_s: float = 600.0
    dir: str | None = None  # the daemon-side tournament folder (``score.tournament_dir``)

    @classmethod
    def of(cls, raw: Any) -> Setup:
        if not isinstance(raw, dict):
            return cls()
        d = cast(dict[str, Any], raw)
        hold = [h for h in cast(list[Any], d.get("holdout") or []) if isinstance(h, str)]

        def num(key: str, default: int, low: int) -> int:
            v = d.get(key)
            return v if isinstance(v, int) and not isinstance(v, bool) and v >= low else default

        keep = d.get("keep")
        secs = d.get("timeout_s")
        where = d.get("dir")
        return cls(
            "min" if d.get("direction") == "min" else "max",
            tuple(hold),
            num("score_runs", 1, 1),
            num("k", 2, 1),
            keep if isinstance(keep, int) and not isinstance(keep, bool) and keep >= 1 else None,
            num("patience", 3, 1),
            float(secs) if isinstance(secs, int | float) and not isinstance(secs, bool)
            and secs > 0 else 600.0,
            where if isinstance(where, str) else None,
        )  # fmt: skip

    def json(self) -> dict[str, Any]:
        return {"direction": self.direction, "holdout": list(self.holdout),
                "score_runs": self.score_runs, "k": self.k, "keep": self.keep,
                "patience": self.patience, "timeout_s": self.timeout_s,
                "dir": self.dir}  # fmt: skip

    @property
    def better_word(self) -> str:
        return "higher" if self.direction == "max" else "lower"


def setup_of(state: Mapping[str, Any]) -> Setup:
    return Setup.of(state.get("setup"))


# --- ranking (pure) --------------------------------------------------------------------------


def better(a: float, b: float, direction: Direction) -> bool:
    """``a`` is strictly better than ``b``."""
    return a > b if direction == "max" else a < b


def mean(scores: Sequence[float]) -> float | None:
    """The mean of repeated scores (None: none)."""
    return None if not scores else math.fsum(scores) / len(scores)


def rank(cands: Sequence[Mapping[str, Any]], direction: Direction) -> list[str]:
    """Scored candidates' ids, best first; a tie goes to the earlier candidate (``n``)."""
    scored = [c for c in cands if c.get("status") == "scored" and _score(c) is not None]

    def key(c: Mapping[str, Any]) -> tuple[float, int]:
        s = cast(float, _score(c))
        return (-s if direction == "max" else s, int(c.get("n") or 0))

    return [str(c["id"]) for c in sorted(scored, key=key)]


def keep_count(setup: Setup, agents: int) -> int:
    """Survivors a round: ``keep``, else half the round's candidates, at least 2."""
    if setup.keep is not None:
        return setup.keep
    return max(2, (agents * setup.k) // 2)


def _score(c: Mapping[str, Any]) -> float | None:
    v = c.get("score")
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
        return None
    return float(v)


def cand_id(n: int, slot: int, j: int) -> str:
    return f"r{n}-a{slot + 1}-{j}"


def cand_dir(folder: str, cid: str) -> str:
    """A candidate's folder, relative to the research repo's root (ends with ``/``)."""
    return f"{folder}candidates/{cid}/"


def parents_of(idea: str, known: Sequence[str]) -> list[str]:
    """The ``Parent:`` line of an ``idea.md``: the known candidate ids it names (at most two,
    in order); none (a fresh idea) when it says ``none`` or names none."""
    for line in idea.splitlines()[:20]:
        m = _PARENT.match(line)
        if m is None:
            continue
        found: list[str] = []
        for cid in _ID.findall(m.group(1)):
            if cid in known and cid not in found:
                found.append(cid)
        return found[:2]
    return []


def idea_text(idea: str) -> str:
    """An ``idea.md`` as one line (at most ``IDEA_MAX``), without its ``Parent:`` line."""
    lines = idea.splitlines()
    for i, line in enumerate(lines[:20]):
        if _PARENT.match(line):
            del lines[i]
            break
    return " ".join(" ".join(lines).split())[:IDEA_MAX]


def kind_of(parents: Sequence[str]) -> str:
    return {0: "fresh", 1: "mutate"}.get(len(parents), "combine")


# --- the state's records ---------------------------------------------------------------------


def cands(state: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw = state.get("cands")
    return cast(dict[str, dict[str, Any]], raw) if isinstance(raw, dict) else {}


def jobs(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The candidates waiting for a score, in the order they were made."""
    pending = [c for c in cands(state).values() if c.get("status") == "pending"]
    return sorted(pending, key=lambda c: int(c.get("n") or 0))


def record(state: dict[str, Any], cid: str, result: Mapping[str, Any]) -> bool:
    """A scoring result (``score.Result.json()``) for a pending candidate; False when it
    isn't pending (already scored: never twice)."""
    c = cands(state).get(cid)
    if c is None or c.get("status") != "pending":
        return False
    status = result.get("status")
    if status not in ("scored", "failed", "disqualified"):
        status = "failed"
    scores = [float(s) for s in cast(list[Any], result.get("scores") or [])
              if isinstance(s, int | float) and not isinstance(s, bool)]  # fmt: skip
    score = mean(scores) if status == "scored" else None
    if status == "scored" and (score is None or not math.isfinite(score)):
        status, score = "failed", None
    why = result.get("why")
    c.update(
        status=status,
        score=score,
        scores=scores,
        why=prompts.clip(why, 300) if isinstance(why, str) and why else None,
        records=[r for r in cast(list[Any], result.get("records") or []) if isinstance(r, str)],
        diff=result.get("diff") if isinstance(result.get("diff"), str) else None,
        usd=float(u) if isinstance(u := result.get("usd"), int | float) else 0.0,
    )
    main = result.get("main")
    setup = state.get("setup")
    if isinstance(main, str) and isinstance(setup, dict) and "main" not in setup:
        cast(dict[str, Any], setup)["main"] = main  # every later candidate is scored at it
    return True


def cursor(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """The engine's cursor for the task checkpoint, or None before the first round."""
    if "round" not in state:
        return None
    return {"round": state.get("round"), "best_score": state.get("best"),
            "stale_rounds": state.get("stale", 0)}  # fmt: skip


def winner(state: Mapping[str, Any]) -> dict[str, Any] | None:
    best = state.get("best_id")
    return cands(state).get(best) if isinstance(best, str) else None


def lineage(state: Mapping[str, Any], cid: str) -> list[dict[str, Any]]:
    """The candidate and its first parents back to a fresh idea, oldest first."""
    all_ = cands(state)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    cur: str | None = cid
    while cur is not None and cur in all_ and cur not in seen:
        seen.add(cur)
        c = all_[cur]
        out.append(c)
        ps = [p for p in cast(list[Any], c.get("parent") or []) if isinstance(p, str)]
        cur = ps[0] if ps else None
    return list(reversed(out))


def round_doc(state: Mapping[str, Any], n: int) -> dict[str, Any] | None:
    """``rounds/round-<n>.json``: the round's candidates and survivors, once it is ranked."""
    kept = cast(dict[str, Any], state.get("kept") or {}).get(str(n))
    if not isinstance(kept, list):
        return None
    survivors = [s for s in cast(list[Any], kept) if isinstance(s, str)]
    rows = sorted((c for c in cands(state).values() if c.get("round") == n),
                  key=lambda c: int(c.get("n") or 0))  # fmt: skip
    setup = setup_of(state)
    hist: dict[str, Any] = {}
    for h in cast(list[Any], state.get("history") or []):
        if isinstance(h, dict) and cast(dict[str, Any], h).get("round") == n:
            hist = cast(dict[str, Any], h)
    return {
        "round": n,
        "direction": setup.direction,
        "fresh_directions": bool(hist.get("fresh")),
        "best": hist.get("best"),
        "best_so_far": hist.get("overall"),
        "survivors": survivors,
        "candidates": [
            {
                "id": c["id"],
                "parent": list(cast(list[Any], c.get("parent") or [])),
                "kind": c.get("kind"),
                "author": c.get("author"),
                "score": c.get("score"),
                "scores": list(cast(list[Any], c.get("scores") or [])),
                "status": c.get("status"),
                "why": c.get("why"),
                "records": list(cast(list[Any], c.get("records") or [])),
                "survived": c["id"] in survivors,
            }
            for c in rows
        ],
    }


def round_files(state: Mapping[str, Any]) -> dict[str, str]:
    """Every ranked round's file, by its path under the swarm's folder."""
    out: dict[str, str] = {}
    for key in cast(dict[str, Any], state.get("kept") or {}):
        if key.isdigit() and (doc := round_doc(state, int(key))) is not None:
            out[f"rounds/round-{key}.json"] = json.dumps(doc, indent=2) + "\n"
    return out


# --- the architecture ------------------------------------------------------------------------


class Tournament(Driven):
    name: Arch = "tournament"
    split = False  # every explorer proposes toward the same number: no one-shot split

    def advance(self, swarm: SwarmView) -> Advance:
        v = swarm
        st = v.state
        slots = Slots(v)
        out = Advance(start=slots.again())
        setup = setup_of(st)
        if "round" not in st:
            st.update(round=0, phase="propose", cands={}, survivors=[], best=None,
                      best_id=None, stale=0, fresh_asked=False, fresh_round=None, history=[],
                      kept={}, fails={}, dropped=[], next_n=0)  # fmt: skip
            self._ask_all(v, slots, setup, out)
            return out
        live = self._live(v)
        if st.get("phase") == "propose":
            if any(slots.pending(s) or v.active_on(s) for s in live):
                return out  # a turn is still going (or still to start)
            self._register(v, setup, live)
            st["phase"] = "score"
        if jobs(st):
            return out  # the engine scores them; it calls again after each
        self._rank(v, setup, live)
        live = self._live(v)
        stale, patience = int(st.get("stale") or 0), setup.patience
        if not live:
            out.stop = "finished: every explorer dropped out"
        elif stale >= patience and st.get("fresh_asked"):
            out.stop = f"no better score in {stale} round{'' if stale == 1 else 's'}"
        else:
            if stale >= patience:
                st["fresh_asked"] = True
                st["fresh_round"] = int(st["round"]) + 1
            st["round"] = int(st["round"]) + 1
            st["phase"] = "propose"
            self._ask_all(v, slots, setup, out)
        return out

    # -- a round --------------------------------------------------------------------------

    def _live(self, v: SwarmView) -> list[int]:
        dropped = cast(list[int], v.state.setdefault("dropped", []))
        return [s for s in range(len(v.angles)) if s not in dropped]

    def _register(self, v: SwarmView, setup: Setup, live: Sequence[int]) -> None:
        """Every explorer's turn ended: its candidates (those with an ``idea.md``) wait for a
        score; an explorer whose run failed twice, or was cancelled, drops out."""
        st = v.state
        n = int(st["round"])
        all_ = cands(st)
        fails = cast(dict[str, int], st.setdefault("fails", {}))
        dropped = cast(list[int], st.setdefault("dropped", []))
        folder = prompts.folder(v.swarm.slug)
        known = list(all_)
        for slot in live:
            run = v.last_run(slot)
            if run is None:
                continue
            if run.status == "cancelled":
                dropped.append(slot)
            elif not resumable(run):
                fails[str(slot)] = fails.get(str(slot), 0) + 1
                if fails[str(slot)] >= MAX_FAILS:
                    dropped.append(slot)
            for j in range(1, setup.k + 1):
                cid = cand_id(n, slot, j)
                idea = v.read_file(run, cand_dir(folder, cid) + IDEA)
                if idea is None or cid in all_:
                    continue
                parent = [] if self._fresh(st, n, slot, j, live) else parents_of(idea, known)
                nth = int(st.get("next_n") or 0)
                st["next_n"] = nth + 1
                all_[cid] = {"id": cid, "round": n, "slot": slot, "author": run.code,
                             "parent": parent, "kind": kind_of(parent),
                             "idea": idea_text(idea), "status": "pending",
                             "score": None, "scores": [], "why": None, "records": [],
                             "diff": None, "n": nth}  # fmt: skip
        st["cands"] = all_

    def _rank(self, v: SwarmView, setup: Setup, live: Sequence[int]) -> None:
        st = v.state
        n = int(st["round"])
        kept = cast(dict[str, Any], st.setdefault("kept", {}))
        if str(n) in kept:
            return
        all_ = cands(st)
        round_ = [c for c in all_.values() if c.get("round") == n]
        prev = [all_[s] for s in cast(list[str], st.get("survivors") or []) if s in all_]
        pool = {c["id"]: c for c in [*prev, *round_]}
        order = rank(list(pool.values()), setup.direction)
        survivors = order[: keep_count(setup, max(1, len(live)))]
        top = rank(round_, setup.direction)
        round_best = _score(all_[top[0]]) if top else None
        best = st.get("best")
        best = float(best) if isinstance(best, int | float) else None
        if round_best is not None and (best is None or better(round_best, best, setup.direction)):
            st.update(best=round_best, best_id=top[0], stale=0)
        else:
            st["stale"] = int(st.get("stale") or 0) + 1
        st["survivors"] = survivors
        kept[str(n)] = survivors
        history = cast(list[Any], st.setdefault("history", []))
        history.append({"round": n, "best": round_best, "best_id": top[0] if top else None,
                        "overall": st.get("best"), "fresh": st.get("fresh_round") == n,
                        "candidates": len(round_), "scored": len(top)})  # fmt: skip

    def _fresh(self, st: Mapping[str, Any], n: int, slot: int, j: int, live: Sequence[int]) -> bool:
        """The candidate must be a fresh idea: all of round 0 and of the fresh-directions
        round, and candidate 1 of one explorer a round (rotating) otherwise."""
        if n == 0 or st.get("fresh_round") == n or not st.get("survivors"):
            return True
        return j == 1 and bool(live) and slot == live[n % len(live)]

    def _ask_all(self, v: SwarmView, slots: Slots, setup: Setup, out: Advance) -> None:
        st = v.state
        n = int(st["round"])
        live = self._live(v)
        for slot in live:
            if slots.pending(slot) or v.active_on(slot):
                continue
            text = self._ask(v, setup, slot, n, live, resumed=slots.will_resume(slot))
            out.start.append(slots.issue(slot, text, "explorer"))

    def _ask(
        self, v: SwarmView, setup: Setup, slot: int, n: int, live: Sequence[int], *, resumed: bool
    ) -> str:
        st = v.state
        folder = prompts.folder(v.swarm.slug)
        all_ = cands(st)
        todo = [
            (cand_dir(folder, cand_id(n, slot, j)), self._fresh(st, n, slot, j, live))
            for j in range(1, setup.k + 1)
        ]
        survivors = [all_[s] for s in cast(list[str], st.get("survivors") or []) if s in all_]
        shown = [
            (c["id"], _score(c), str(c.get("author") or "-"),
             ", ".join(cast(list[str], c.get("parent") or [])) or "none",
             prompts.clip(str(c.get("idea") or ""), IDEA_SHOWN),
             str(c.get("diff") or "")[:DIFF_SHOWN])
            for c in survivors[:SURVIVORS_SHOWN]
        ]  # fmt: skip
        last = [c for c in all_.values() if c.get("round") == n - 1]
        results = [
            (c["id"], _score(c), str(c.get("status")), c.get("why"),
             c["id"] in cast(list[str], st.get("survivors") or []))
            for c in sorted(last, key=lambda c: int(c.get("n") or 0))[:RESULTS_SHOWN]
        ]  # fmt: skip
        b = v.budget
        return prompts.tournament_ask(
            v.swarm.code,
            v.swarm.goal,
            n=n,
            agent=slot + 1,
            of=len(v.angles),
            score_cmd=v.swarm.score_cmd or "",
            better=setup.better_word,
            holdout=setup.holdout,
            todo=todo,
            survivors=shown,
            results=results,
            fresh_round=st.get("fresh_round") == n and n > 0,
            stale=int(st.get("stale") or 0),
            budget=prompts.budget_line(b.seconds, b.tokens, b.usd),
            resumed=resumed,
        )


ARCH = Tournament()


# --- the conclude step's section -------------------------------------------------------------

HEADING = "## Tournament"


def _num(v: Any) -> str:
    return "none" if isinstance(v, bool) or not isinstance(v, int | float) else f"{v:g}"


def rerun_words(verdict: Mapping[str, Any] | None) -> str:
    """What the verifier's rerun of the winner's record came to."""
    if verdict is None:
        return "not rerun"
    status = verdict.get("status")
    if status == "verified":
        return f"reproduced (rerun {_num(verdict.get('observed'))})"
    if status == "failed_to_reproduce":
        why = verdict.get("why")
        return (f"not reproduced (rerun {_num(verdict.get('observed'))})"
                + (f": {why}" if isinstance(why, str) and why else ""))  # fmt: skip
    why = verdict.get("why")
    return f"not checkable ({why})" if isinstance(why, str) and why else "not checkable"


def winner_verdict(
    state: Mapping[str, Any], verdicts: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    w = winner(state)
    records = cast(list[Any], w.get("records") or []) if w is not None else []
    if not records:
        return None
    return next((v for v in verdicts if v.get("id") == records[0]), None)


def section(swarm: Swarm, state: Mapping[str, Any], verdicts: Sequence[Mapping[str, Any]]) -> str:
    """The code-built ``## Tournament`` section of ``takeaways.md``: the winner, its lineage,
    the score per round, the verifier's rerun of the winner, and what was dropped."""
    setup = setup_of(state)
    runs = f"{setup.score_runs} runs each, ranked by the mean" if setup.score_runs > 1 else "1 run"
    lines = [HEADING, "",
             f"Scored by `{prompts.clip(swarm.score_cmd or '', 300)}` in each candidate's folder "
             f"({setup.better_word} is better; {runs}).", ""]  # fmt: skip
    w = winner(state)
    if w is None:
        lines.append("No candidate was scored, so there is no winner.")
    else:
        lines.append(
            f"Winner: `{w['id']}` by {w.get('author') or '-'}, score {_num(w.get('score'))} "
            f"(round {w.get('round')}). The verifier's rerun: "
            f"{rerun_words(winner_verdict(state, verdicts))}."
        )
        line = " → ".join(f"`{c['id']}` ({_num(c.get('score'))})" for c in lineage(state, w["id"]))
        lines += ["", f"Lineage: {line}"]
        idea = str(w.get("idea") or "")
        if idea:
            lines += ["", f"Its idea: {prompts.clip(idea, 600)}"]
    hist = [cast(dict[str, Any], h) for h in cast(list[Any], state.get("history") or [])
            if isinstance(h, dict)]  # fmt: skip
    if hist:
        lines += ["", "| round | best this round | best so far | scored | candidates |",
                  "|------:|----------------:|------------:|-------:|-----------:|"]  # fmt: skip
        for h in hist:
            tag = " (fresh directions)" if h.get("fresh") else ""
            lines.append(f"| {h.get('round')}{tag} | {_num(h.get('best'))} | "
                         f"{_num(h.get('overall'))} | {h.get('scored', 0)} | "
                         f"{h.get('candidates', 0)} |")  # fmt: skip
    dropped = [c for c in sorted(cands(state).values(), key=lambda c: int(c.get("n") or 0))
               if c.get("status") in ("failed", "disqualified")]  # fmt: skip
    if dropped:
        lines += ["", "Dropped:"]
        lines += [f"- `{c['id']}` {c.get('status')}: {c.get('why') or 'no reason recorded'}"
                  for c in dropped[:RESULTS_SHOWN]]  # fmt: skip
    return "\n".join(lines) + "\n"


def with_section(md: str, block: str) -> str:
    """``takeaways.md`` with the code-built Tournament section in place of any written one
    (after the headline claims, before ``## Findings``, or at the end)."""
    out: list[str] = []
    skipping = False
    for line in md.splitlines():
        if line.strip().lower() == HEADING.lower():
            skipping = True
            continue
        if skipping and line.startswith("## "):
            skipping = False
        if not skipping:
            out.append(line)
    lines = out
    for n, line in enumerate(lines):
        if line.strip().lower().startswith("## findings"):
            return "\n".join([*lines[:n], block.rstrip(), "", *lines[n:]]).rstrip() + "\n"
    return "\n".join(lines).rstrip() + "\n\n" + block


def report_line(state: Mapping[str, Any], verdicts: Sequence[Mapping[str, Any]]) -> str:
    """The report's line: the winner, its score, and whether the verifier reproduced it."""
    w = winner(state)
    if w is None:
        return "Tournament: no candidate was scored, so there is no winner."
    return (f"Tournament winner: {w['id']} by {w.get('author') or '-'}, score "
            f"{_num(w.get('score'))}; the verifier's rerun: "
            f"{rerun_words(winner_verdict(state, verdicts))}.")  # fmt: skip
