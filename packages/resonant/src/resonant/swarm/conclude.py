"""A swarm's conclude step (PER-394): what a finished swarm leaves behind.

The engine (``swarm/engine.py``) calls :meth:`Concluder.advance` on every tick of a swarm that
is ``concluding`` (any architecture, any stop reason) or was cancelled, once none of its
explorers is active, until it returns the swarm's one report text. Each phase saves where it
got to in kv ``swarm.conclude:<code>``, so a restart carries on; a phase that fails says so in
the report and the next one still runs:

1. ``collect`` (code): every explorer's branch (``swarm/<G>/<R>``) onto the swarm's files in the
   daemon's mirror (``publish.collect``: paths in ``swarms/<date>-<slug>/`` only; anything else
   onto ``swarm/<G>/infra``), plus ``board.md`` (every post of this swarm's board) and the
   ``experiments/`` and ``results/`` folders; pushed as ``swarm/<G>/final``.
2. ``verify`` (one run, ``role="verifier"``, the lead model, thin guard, a clean context: it
   is given the goal and each headline record's id, command, cwd and metric name, never the
   claimed value or anyone's reasoning). It reruns each command in a fresh worktree and writes
   what it observed; ``swarm/verify.py`` turns that into ``verification.json`` (the verdict is
   code's, from the rerun alone).
3. ``synthesis`` (one run, ``role="synthesis"``, the lead model) at ``final`` with the
   verification: writes ``takeaways.md``, whose tags code then makes agree with the verdicts.
4. ``publish`` (code): ``verification.json``, ``takeaways.md`` (or a code-built one when there
   was no synthesis), ``README.md``, ``index.html`` and the swarm's ``swarms/INDEX.md`` line as
   one commit on ``main``, checked in the mirror (``publish.check_push``: the folder and one
   INDEX line only, no file over 5 MB, no secret) and pushed; a moved ``main`` is composed
   again and retried, three times in all. A failed check pushes nothing and the report names
   the file. A non-empty ``swarm/<G>/infra`` becomes a PR titled ``G3: infra changes``.
5. ``artifacts`` (best effort): the synthesis run, resumed, makes two private artifacts from the
   published takeaways and board with ``swarm.artifact_tools`` (its only connector; the runner
   allows it nothing else). No tools configured, or the run has none: skipped, and said.
6. the report (code): stop reason, agents, time, tokens, dollars, the three strongest
   takeaways with their tags, and the links.

Budget: the engine stopped the explorers at the reserve (``caps.explore_hit``). The verifier
and the synthesis share what is left of the real caps; when a real cap is reached while one
works, it is stopped, the runs left are skipped ("the reserve ran out") and the code steps
(publish and the report) still run. A cancelled swarm runs only the code steps: verification
and synthesis are skipped, and ``verification.json`` and the report say so.

Security: the verifier and the synthesis push nothing (their token is read-only); the daemon
reads the few files they write from their worktrees, bounded and without following symlinks,
and does every push itself, from the mirror it checked.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast
from zoneinfo import ZoneInfo

from resonant.config import SwarmConfig
from resonant.runner.checks import CheckFailed, GitError, GitRunner
from resonant.runner.workspace import RunnerError
from resonant.store import repos as repo_store
from resonant.store import runs as runs_store
from resonant.store import swarms as swarms_store
from resonant.store.audit import audit
from resonant.store.db import atomic, kv_get, kv_set, utcnow
from resonant.store.runs import Run
from resonant.store.swarms import Swarm
from resonant.swarm import caps, export, files, prompts, publish, verify
from resonant.swarm import score as scoring
from resonant.swarm.archs import tournament
from resonant.swarm.publish import Entry
from resonant.swarm.verify import Record, Verdict

if TYPE_CHECKING:
    from resonant.runners.claude import ClaudeRunner

log = logging.getLogger(__name__)

CONCLUDE_KV = "swarm.conclude:"
CONCLUDE_ROLES = ("verifier", "synthesis")
CAP_REASON = "swarm cap"  # a conclude run stopped at a real cap (the engine's reason too)
PUSH_TRIES = 3
MARGIN_S = 120  # time kept for the code steps after the last run
RUN_S = 30 * 60  # a conclude run's time when the swarm has no time cap (and its ceiling)
MIN_RUN_S = 120  # less than this left: the run is skipped
RECORDS_MAX = 500  # results records read
TAKEAWAYS_MAX = 256 * 1024
RAW_MAX = 256 * 1024
TOURNAMENT_HEADLINE = "headline-tournament.txt"  # PER-395: the winner's record, for the verifier
_ARTIFACT_URL = re.compile(r"https://claude\.ai/(?:code/)?artifact/[A-Za-z0-9_-]{1,80}")

Phase = Literal["collect", "verify", "synthesis", "publish", "artifacts", "report", "done"]


class Research(Protocol):
    """The research repo as the conclude step uses it: its mirror, and the daemon's own
    pushes and PR (``WorkspaceResearch``; tests can use the real one over a local bare repo)."""

    @property
    def base(self) -> str: ...

    @property
    def slug(self) -> str: ...

    def git(self) -> GitRunner: ...

    async def refresh(self) -> None: ...

    async def push(self, refspecs: Sequence[str]) -> None: ...

    async def open_pr(self, head: str, title: str, body: str) -> str: ...

    async def secrets(self) -> list[str]: ...


class WorkspaceResearch:
    """:class:`Research` through the runner's ``Workspace`` and secrets."""

    def __init__(self, runner: ClaudeRunner, repo: repo_store.Repo) -> None:
        self.runner = runner
        self.repo = repo

    @property
    def base(self) -> str:
        return self.repo.base

    @property
    def slug(self) -> str:
        return self.repo.slug

    def git(self) -> GitRunner:
        return self.runner.workspace.mirror_runner(self.repo.name)

    async def _secrets(self) -> Any:
        from resonant.secrets import load_runner_secrets

        return await load_runner_secrets(self.runner.secrets, claude=False)

    async def refresh(self) -> None:
        await self.runner.workspace.refresh_for(self.repo.name, await self._secrets())

    async def push(self, refspecs: Sequence[str]) -> None:
        await self.runner.workspace.push_mirror(self.repo.name, refspecs, await self._secrets())

    async def open_pr(self, head: str, title: str, body: str) -> str:
        return await self.runner.workspace.open_branch_pr(
            self.repo.name, head, title, body, await self._secrets()
        )

    async def secrets(self) -> list[str]:
        return await self.runner.publish_secrets()


@dataclass
class _State:
    phase: Phase = "collect"
    cancelled: bool = False
    out_of_budget: bool = False
    main: str | None = None
    files: dict[str, list[str]] = field(default_factory=dict[str, list[str]])  # path -> [mode, sha]
    infra: bool = False  # swarm/<G>/infra was pushed
    infra_pr: str | None = None
    headline: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    prechecked: dict[str, str] = field(default_factory=dict[str, str])
    verdicts: list[dict[str, Any]] | None = None
    skipped: str | None = None  # why verification was skipped
    verifier: str | None = None
    synthesis: str | None = None
    no_synthesis: str | None = None  # why there is no synthesis
    takeaways: str | None = None  # the synthesis's, tags fixed
    asked_artifacts: bool = False
    artifacts: list[list[str]] = field(default_factory=list[list[str]])  # [what, url]
    artifacts_skipped: str | None = None
    pushed: str | None = None  # the commit now on main
    blocked: list[str] = field(default_factory=list[str])
    notes: list[str] = field(default_factory=list[str])
    report: str | None = None

    @classmethod
    def of(cls, raw: Any) -> _State | None:
        if not isinstance(raw, dict):
            return None
        d = cast(dict[str, Any], raw)
        known = {f for f in cls.__dataclass_fields__}
        try:
            return cls(**{k: v for k, v in d.items() if k in known})
        except TypeError:
            return None

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def entries(self) -> dict[str, Entry]:
        return {p: Entry(v[0], v[1]) for p, v in self.files.items() if len(v) == 2}

    def put(self, path: str, entry: Entry) -> None:
        self.files[path] = [entry.mode, entry.sha]

    def verdict_list(self) -> list[Verdict]:
        out: list[Verdict] = []
        for d in self.verdicts or []:
            try:
                out.append(Verdict(**d))
            except TypeError:
                continue
        return out


def _concluding_run(run: Run) -> bool:
    return run.role in CONCLUDE_ROLES


class Concluder:
    """The conclude step of every swarm (module docstring). ``research`` gives the research
    repo (by default through the runner); ``clock`` is the engine's."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        cfg: SwarmConfig,
        runner: Callable[[], ClaudeRunner | None],
        research: Callable[[], Research | None] | None = None,
        timezone: str = "UTC",
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.conn = conn
        self.cfg = cfg
        self._runner = runner
        self._research = research or self._workspace_research
        self.tz = ZoneInfo(timezone)
        self.clock = clock

    def _workspace_research(self) -> Research | None:
        runner = self._runner()
        repo = repo_store.find(self.conn, self.cfg.repo)
        if runner is None or repo is None:
            return None
        return WorkspaceResearch(runner, repo)

    # -- the engine's side -------------------------------------------------------------------

    def begin(self, code: str, *, cancelled: bool = False) -> None:
        """Start (or mark cancelled) the conclude step of swarm ``code``."""
        st = self._load(code) or _State()
        if cancelled and not st.cancelled and st.phase != "done":
            st.cancelled = True
        self._save(code, st)

    def pending(self, code: str) -> bool:
        """The swarm's conclude step began and hasn't sent its report."""
        st = self._load(code)
        return st is not None and st.phase != "done"

    def is_conclude_run(self, run: Run) -> bool:
        return _concluding_run(run)

    async def advance(self, swarm: Swarm) -> str | None:
        """One step of the conclude step: the report text once it is done (again on every later
        call), else None (a run is working; call again on the next tick)."""
        st = self._load(swarm.code)
        if st is None:
            st = _State(cancelled=swarm.state == "cancelled")
        if swarm.state == "cancelled":
            st.cancelled = True
        if st.phase == "done":
            return st.report
        try:
            waiting = await self._advance(swarm, st)
        finally:
            self._save(swarm.code, st)
        if waiting:
            return None
        st.report = self._report(swarm, st)
        st.phase = "done"
        self._save(swarm.code, st)
        with atomic(self.conn):
            audit(self.conn, "swarm.concluded", swarm=swarm.code, pushed=st.pushed,
                  blocked=len(st.blocked), infra_pr=st.infra_pr)  # fmt: skip
        return st.report

    async def _advance(self, swarm: Swarm, st: _State) -> bool:
        """The phases in order, as far as they go now: True while a run works."""
        if await self._over_budget(swarm, st):
            return True  # a run was stopped; it ends before the next phase
        research = self._research()
        if st.phase == "collect":
            await self._phase(st, "collect", self._collect(swarm, st, research), then="report")
        if st.phase == "verify" and await self._phase(
            st, "verify", self._verify(swarm, st), then="synthesis"
        ):
            return True
        if st.phase == "synthesis" and await self._phase(
            st, "synthesis", self._synthesize(swarm, st, research), then="publish"
        ):
            return True
        if st.phase == "publish":
            await self._phase(st, "publish", self._publish(swarm, st, research), then="artifacts")
        return st.phase == "artifacts" and await self._phase(
            st, "artifacts", self._artifacts(swarm, st), then="report"
        )

    async def _phase(self, st: _State, name: str, work: Any, *, then: Phase) -> bool:
        """Run one phase; True: it waits for a run. A failure is noted and the next phase
        (``then``) runs."""
        try:
            return bool(await work)
        except (GitError, CheckFailed, RunnerError, OSError) as e:
            log.warning("swarm conclude step failed", extra={"phase": name, "error": str(e)[:300]})
            st.note(f"The {name} step failed: {verify.flat(str(e), 160)}.")
        except Exception:
            log.exception("swarm conclude step crashed", extra={"phase": name})
            st.note(f"The {name} step failed.")
        if name == "verify" and st.verdicts is None:
            st.verdicts = [v.json() for v in self._judge(st, None, "the verify step failed")]
        st.phase = then
        return False

    # -- budget ------------------------------------------------------------------------------

    def _used(self, swarm: Swarm) -> caps.Spent:
        return caps.spent(swarm, swarms_store.members(self.conn, swarm.code))

    def _left_s(self, swarm: Swarm) -> int | None:
        return caps.remaining_s(swarm, self._used(swarm), self.clock())

    def _usd_left(self, swarm: Swarm) -> float | None:
        return None if swarm.max_usd is None else swarm.max_usd - self._used(swarm).usd

    def _run_s(self, swarm: Swarm, share: float) -> int | None:
        """Seconds a conclude run gets: ``share`` of what is left less the margin (None: not
        enough left to start one)."""
        left = self._left_s(swarm)
        if left is None:
            return RUN_S
        avail = int(min(RUN_S, (left - MARGIN_S) * share))
        return avail if avail >= MIN_RUN_S else None

    async def _over_budget(self, swarm: Swarm, st: _State) -> bool:
        """A real cap was reached during a conclude run: it is stopped (True until it ends)
        and the runs left are skipped."""
        if st.out_of_budget or st.phase not in ("verify", "synthesis", "artifacts"):
            return self._active_run(st)
        if caps.hit(swarm, self._used(swarm), self.clock()) is None:
            return False
        st.out_of_budget = True
        st.note("The reserve ran out, so the rest of the conclude step was code only.")
        runner = self._runner()
        stopped = False
        for code in filter(None, (st.verifier, st.synthesis)):
            run = runs_store.get(self.conn, code)
            if run is not None and run.active and runner is not None:
                await runner.cancel_run(code, reason=CAP_REASON)
                stopped = True
        return stopped or self._active_run(st)

    def _active_run(self, st: _State) -> bool:
        for code in filter(None, (st.verifier, st.synthesis)):
            run = runs_store.get(self.conn, code)
            if run is not None and run.active:
                return True
        return False

    # -- 1. collect --------------------------------------------------------------------------

    async def _collect(self, swarm: Swarm, st: _State, research: Research | None) -> bool:
        if research is None:
            raise RunnerError(f"the research repo {self.cfg.repo!r} isn't reachable")
        await research.refresh()
        git = research.git()
        main = await publish.rev(git, f"refs/heads/{research.base}")
        if main is None:
            raise RunnerError(f"{research.base} isn't a branch of {research.slug}")
        folder = prompts.folder(swarm.slug)
        branches: list[tuple[str, str]] = []
        for m in swarms_store.members(self.conn, swarm.code):
            if _concluding_run(m):
                continue
            head = await publish.rev(git, f"refs/heads/{branch(swarm.code, m.code)}")
            if head is not None:
                branches.append((m.code, head))
        got = await publish.collect(git, main, folder, branches)
        st.main = main
        st.files = {}
        for path, e in got.files.items():
            st.put(path, e)
        for sub in ("experiments", "results"):
            if not any(p.startswith(f"{folder}{sub}/") for p in st.files):
                empty = await publish.hash_blob(git, b"")
                st.put(f"{folder}{sub}/.gitkeep", Entry("100644", empty))
        if swarm.arch == "tournament":
            await self._tournament_files(swarm, st, git)
        board = export.board_md(swarm.code, swarm.goal, self._posts(swarm.code), self.tz)
        st.put(f"{folder}board.md", Entry("100644", await publish.hash_blob(git, board.encode())))
        if got.conflicts:
            st.note(f"{len(got.conflicts)} file(s) two members both wrote were kept side by side "
                    f"({', '.join(got.conflicts[:3])}).")  # fmt: skip
        if got.skipped:
            st.note(f"Branches that couldn't be read: {', '.join(got.skipped)}.")
        if got.infra:
            await self._push_infra(swarm, st, research, main, got.infra)
        await self._push_final(swarm, st, research)
        if st.cancelled:
            st.skipped = st.no_synthesis = "the swarm was cancelled"
            st.verdicts = [v.json() for v in self._judge(st, None, st.skipped)]
            st.phase = "publish"
        else:
            st.phase = "verify"
        return False

    async def _tournament_files(self, swarm: Swarm, st: _State, git: GitRunner) -> None:
        """PER-395: the tournament's own files over the members' (the round files, the results
        records the engine's scoring wrote, each scored candidate as it was scored) and
        ``results/headline-tournament.txt`` naming the winner's record, so the verifier
        reruns the winner."""
        state = self._tournament(swarm.code)
        where = tournament.setup_of(state).dir
        if where is None:
            return
        got = await asyncio.to_thread(scoring.published, Path(where), swarm.slug)
        for path, data in got.items():
            st.put(path, Entry("100644", await publish.hash_blob(git, data)))
        w = tournament.winner(state)
        records = [r for r in cast(list[Any], (w or {}).get("records") or []) if isinstance(r, str)]
        if records:
            text = f"# the tournament's winner, {w['id'] if w else ''}\n{records[0]}\n"
            path = f"{prompts.folder(swarm.slug)}results/{TOURNAMENT_HEADLINE}"
            st.put(path, Entry("100644", await publish.hash_blob(git, text.encode())))

    def _tournament(self, code: str) -> dict[str, Any]:
        """PER-395: the tournament's state (the engine's plan)."""
        raw = kv_get(self.conn, tournament.PLAN_KV + code.upper())
        state = cast(dict[str, Any], raw).get("state") if isinstance(raw, dict) else None
        return cast(dict[str, Any], state) if isinstance(state, dict) else {}

    async def _push_infra(
        self,
        swarm: Swarm,
        st: _State,
        research: Research,
        main: str,
        changes: dict[str, Entry | None],
    ) -> None:
        """The members' changes outside the folder, on ``swarm/<G>/infra``: checked like the
        folder (a file that runs in CI on a push, a secret or a big file holds it back)."""
        from resonant.runner.checks import classify_path

        git = research.git()
        secrets = await research.secrets()
        held: list[str] = []
        for path, e in changes.items():
            refusal, _flagged = classify_path(path)
            if refusal:
                held.append(f"{path} ({refusal})")
            elif e is not None and (why := await _blob_problem(git, e, secrets)):
                held.append(f"{path} {why}")
        if held:
            st.note(f"The infra changes weren't pushed: {'; '.join(held[:3])}.")
            return
        sha = await publish.compose_infra(git, main, changes, f"{swarm.code}: infra changes")
        await research.push([f"+{sha}:refs/heads/{infra_branch(swarm.code)}"])
        st.infra = True

    async def _push_final(self, swarm: Swarm, st: _State, research: Research) -> None:
        """``swarm/<G>/final`` as the swarm's files now stand (where the verifier and the
        synthesis start)."""
        assert st.main is not None
        git = research.git()
        head = await publish.compose(git, st.main, prompts.folder(swarm.slug), st.entries(),
                                     f"{swarm.code}: collected")  # fmt: skip
        await research.push([f"+{head}:refs/heads/{final_branch(swarm.code)}"])

    # -- 2. verify ---------------------------------------------------------------------------

    def _judge(self, st: _State, raw: Any, skipped: str | None) -> list[Verdict]:
        records = [Record(**d) for d in st.headline]
        return verify.judge(records, raw, skipped=skipped, prechecked=st.prechecked)

    async def _records(self, git: GitRunner, st: _State, folder: str) -> list[Record]:
        results = f"{folder}results/"
        records: list[Record] = []
        named: list[str] = []
        for path, e in sorted(st.entries().items()):
            if not path.startswith(results) or e.mode not in ("100644", "100755"):
                continue
            name = path.rsplit("/", 1)[-1]
            if verify.HEADLINE_FILE.fullmatch(name):
                data = await publish.read_blob(git, e.sha, verify.RECORD_MAX)
                if data is not None:
                    named += verify.headline_ids([data.decode(errors="replace")])
            elif name.endswith(".json") and len(records) < RECORDS_MAX:
                data = await publish.read_blob(git, e.sha, verify.RECORD_MAX)
                rec = None if data is None else verify.parse_record(data.decode(errors="replace"),
                                                                    path)  # fmt: skip
                if rec is not None:
                    records.append(rec)
        return verify.headline(records, verify.headline_ids(["\n".join(named)]))

    async def _verify(self, swarm: Swarm, st: _State) -> bool:
        folder = prompts.folder(swarm.slug)
        if st.verifier is None and st.cancelled:
            st.skipped = "the swarm was cancelled"
            st.verdicts = [v.json() for v in self._judge(st, None, st.skipped)]
            st.phase = "synthesis"
            return False
        if st.verifier is None:
            research = self._research()
            if research is None:
                raise RunnerError("the research repo isn't reachable")
            hl = await self._records(research.git(), st, folder)
            st.headline = [asdict(r) for r in hl]
            if not hl:
                st.verdicts = []
                st.phase = "synthesis"
                return False
            seconds = self._run_s(swarm, 0.5)
            if st.out_of_budget or seconds is None:
                st.skipped = "not enough of the reserve was left"
                st.verdicts = [v.json() for v in self._judge(st, None, st.skipped)]
                st.phase = "synthesis"
                return False
            per = max(60, seconds // max(1, len(hl)))
            st.prechecked = {r.id: why for r in hl if (why := verify.precheck(r, per)) is not None}
            todo = [r for r in hl if r.id not in st.prechecked]
            if not todo:
                st.verdicts = [v.json() for v in self._judge(st, {}, None)]
                st.phase = "synthesis"
                return False
            listed = [(r.id, r.command, r.cwd, r.metric) for r in todo]
            ask = prompts.verifier_ask(swarm.code, swarm.goal, folder, listed, per_record_s=per,
                                       usd_left=self._usd_left(swarm))  # fmt: skip
            code, why = await self._start(swarm, "verifier", ask, seconds)
            if code is None:
                st.skipped = f"the verifier couldn't start ({why})"
                st.verdicts = [v.json() for v in self._judge(st, None, st.skipped)]
                st.phase = "synthesis"
                return False
            st.verifier = code
            self._save(swarm.code, st)  # at once: a crash now must not start a second one
            return True
        run = runs_store.get(self.conn, st.verifier)
        if run is not None and run.active:
            return True
        text = None if run is None else files.read_member_file(run, f"{folder}verification.json",
                                                              RAW_MAX)  # fmt: skip
        raw = verify.parse_raw(text)
        skipped = None
        if raw is None and st.cancelled:
            skipped = st.skipped = "the swarm was cancelled"
        elif raw is None and st.out_of_budget:
            skipped = st.skipped = "the reserve ran out before the verifier finished"
        st.verdicts = [v.json() for v in self._judge(st, raw, skipped)]
        st.phase = "synthesis"
        return False

    async def _start(
        self, swarm: Swarm, role: Literal["verifier", "synthesis"], ask: str, seconds: int
    ) -> tuple[str | None, str | None]:
        from resonant.runners.claude import Started

        runner = self._runner()
        if runner is None:
            return None, "the Claude runner isn't running"
        res = await runner.start_run(self.cfg.repo, ask, swarm.principal, report="digest",
                                     swarm_id=swarm.code, role=role, model=swarm.lead_model,
                                     max_seconds=seconds)  # fmt: skip
        if not isinstance(res, Started):
            return None, verify.flat(res.reason, 160)
        with atomic(self.conn):
            audit(self.conn, "swarm.member", swarm=swarm.code, run=res.code, role=role)
        return res.code, None

    # -- 3. synthesis ------------------------------------------------------------------------

    async def _synthesize(self, swarm: Swarm, st: _State, research: Research | None) -> bool:
        folder = prompts.folder(swarm.slug)
        if st.synthesis is None:
            if st.cancelled:
                st.no_synthesis = "the swarm was cancelled"
                st.phase = "publish"
                return False
            if st.out_of_budget:
                st.no_synthesis = "the reserve ran out"
                st.phase = "publish"
                return False
            seconds = self._run_s(swarm, 0.6 if self.cfg.artifact_tools else 1.0)
            if seconds is None:
                st.no_synthesis = "not enough of the reserve was left"
                st.phase = "publish"
                return False
            if research is None:
                raise RunnerError("the research repo isn't reachable")
            await self._put_verification(swarm, st, research.git())
            await self._push_final(swarm, st, research)
            members = [(m.code, m.role or "member", m.summary or m.last_note or "")
                       for m in swarms_store.members(self.conn, swarm.code)
                       if not _concluding_run(m)]  # fmt: skip
            ask = prompts.synthesis_ask(swarm.code, swarm.goal, folder, members,
                                        stop=_stop_words(swarm.stop_reason))  # fmt: skip
            code, why = await self._start(swarm, "synthesis", ask, seconds)
            if code is None:
                st.no_synthesis = f"the synthesis couldn't start ({why})"
                st.phase = "publish"
                return False
            st.synthesis = code
            self._save(swarm.code, st)
            return True
        run = runs_store.get(self.conn, st.synthesis)
        if run is not None and run.active:
            return True
        text = None if run is None else files.read_member_file(run, f"{folder}takeaways.md",
                                                              TAKEAWAYS_MAX)  # fmt: skip
        if text is None or not text.strip():
            st.no_synthesis = (
                "the reserve ran out before the synthesis finished"
                if st.out_of_budget
                else "the synthesis wrote no takeaways.md"
            )
        elif len(text.encode()) > TAKEAWAYS_MAX:
            st.no_synthesis = "the synthesis's takeaways.md was too long"
        else:
            st.takeaways = verify.fix_tags(text, st.verdict_list())
        st.phase = "publish"
        return False

    async def _put_verification(self, swarm: Swarm, st: _State, git: GitRunner) -> None:
        text = verify.verification_json(swarm.code, prompts.folder(swarm.slug),
                                        st.verdict_list(), skipped=st.skipped,
                                        at=self.clock())  # fmt: skip
        sha = await publish.hash_blob(git, text.encode())
        st.put(f"{prompts.folder(swarm.slug)}verification.json", Entry("100644", sha))

    # -- 4. publish --------------------------------------------------------------------------

    async def _publish(self, swarm: Swarm, st: _State, research: Research | None) -> bool:
        if research is None:
            raise RunnerError("the research repo isn't reachable")
        git = research.git()
        folder = prompts.folder(swarm.slug)
        verdicts = st.verdict_list()
        members = swarms_store.members(self.conn, swarm.code)
        takeaways = st.takeaways or export.fallback_takeaways(
            swarm, verdicts, members, why=st.no_synthesis or "no synthesis ran",
            skipped=st.skipped,
        )  # fmt: skip
        if swarm.arch == "tournament":  # PER-395: the code-built section, in any takeaways
            block = tournament.section(swarm, self._tournament(swarm.code), st.verdicts or [])
            takeaways = tournament.with_section(takeaways, block)
        st.takeaways = takeaways
        used = self._used_text(swarm)
        stop = _stop_words(swarm.stop_reason)
        readme = export.readme_md(swarm, members, used, self.tz,
                                  outcome=export.outcome_of(takeaways), stop=stop)  # fmt: skip
        board = await self._blob_text(git, st.files.get(f"{folder}board.md"))
        page = export.page_html(f"Research swarm {swarm.code}", verify.flat(swarm.goal, 300),
                                takeaways, board)  # fmt: skip
        await self._put_verification(swarm, st, git)
        for name, text in (("takeaways.md", takeaways), ("README.md", readme),
                           ("index.html", page)):  # fmt: skip
            st.put(f"{folder}{name}", Entry("100644", await publish.hash_blob(git, text.encode())))
        row = export.index_row(swarm, "stopped" if st.cancelled else "done")
        secrets = await research.secrets()
        tried: str | None = None
        for _ in range(PUSH_TRIES):
            await research.refresh()
            main = await publish.rev(git, f"refs/heads/{research.base}")
            if main is None:
                raise RunnerError(f"{research.base} isn't a branch of {research.slug}")
            head = await publish.compose(git, main, folder, st.entries(),
                                         f"{swarm.code}: {verify.flat(swarm.goal, 60)}",
                                         row=row)  # fmt: skip
            problems = await publish.check_push(git, main, head, folder, secrets)
            if problems:
                st.blocked = [str(p) for p in problems]
                break
            try:
                await research.push([f"{head}:refs/heads/{research.base}"])
            except (GitError, RunnerError) as e:  # main moved: compose again on it
                tried = verify.flat(str(e), 160)
                continue
            st.pushed = head
            break
        else:
            st.note(f"The push to {research.base} failed {PUSH_TRIES} times ({tried}).")
        if st.infra and st.infra_pr is None:
            try:
                st.infra_pr = await research.open_pr(
                    infra_branch(swarm.code), f"{swarm.code}: infra changes",
                    f"Changes research swarm {swarm.code} made outside its folder "
                    f"({folder}). Review before merging; nothing here was merged.",
                )  # fmt: skip
            except RunnerError as e:
                st.note(f"The infra PR couldn't be opened: {verify.flat(str(e), 160)}.")
        st.phase = "artifacts"
        return False

    async def _blob_text(self, git: GitRunner, entry: list[str] | None) -> str:
        if entry is None or len(entry) != 2:
            return ""
        data = await publish.read_blob(git, entry[1], publish.MAX_FILE)
        return "" if data is None else data.decode(errors="replace")

    def _used_text(self, swarm: Swarm) -> export.Used:
        got = self._used(swarm)
        return export.Used(got.seconds, got.tokens, got.usd)

    # -- 5. artifacts ------------------------------------------------------------------------

    async def _artifacts(self, swarm: Swarm, st: _State) -> bool:
        from resonant.runners.claude import Started

        folder = prompts.folder(swarm.slug)
        if not st.asked_artifacts:
            why = self._no_artifacts(st)
            runner = self._runner()
            if why is None and runner is None:
                why = "the Claude runner isn't running"
            if why is not None or runner is None or st.synthesis is None:
                st.artifacts_skipped = why
                st.phase = "report"
                return False
            run = runs_store.get(self.conn, st.synthesis)
            if run is None or not files.write_member_file(run, f"{folder}takeaways.md",
                                                          st.takeaways or ""):  # fmt: skip
                st.artifacts_skipped = "the synthesis's worktree is gone"
                st.phase = "report"
                return False
            seconds = self._run_s(swarm, 1.0)
            if seconds is None:
                st.artifacts_skipped = "not enough of the reserve was left"
                st.phase = "report"
                return False
            ask = prompts.artifacts_ask(swarm.code, folder, self.cfg.artifact_tools)
            res = await runner.resume_member(st.synthesis, ask, max_seconds=seconds)
            if not isinstance(res, Started):
                if "wrapping up" in res.reason:
                    return True  # its last turn's task is still ending: next tick
                st.artifacts_skipped = f"the synthesis couldn't be resumed ({res.reason})"
                st.phase = "report"
                return False
            st.asked_artifacts = True
            return True
        run = runs_store.get(self.conn, st.synthesis or "")
        if run is not None and run.active:
            return True
        text = None if run is None else files.read_member_file(run, f"{folder}artifacts.json",
                                                              RAW_MAX)  # fmt: skip
        st.artifacts, st.artifacts_skipped = _artifact_links(text, st.out_of_budget)
        st.phase = "report"
        return False

    def _no_artifacts(self, st: _State) -> str | None:
        if not self.cfg.artifact_tools:
            return "the artifacts connector isn't set up (swarm.artifact_tools)"
        if st.cancelled:
            return "the swarm was cancelled"
        if st.out_of_budget:
            return "the reserve ran out"
        if st.synthesis is None or st.no_synthesis is not None:
            return "there was no synthesis"
        if st.pushed is None:
            return "nothing was published"
        return None

    # -- 6. the report -----------------------------------------------------------------------

    def _report(self, swarm: Swarm, st: _State) -> str:
        verdicts = st.verdict_list()
        top = verify.top_findings(st.takeaways or "", verdicts)
        folder = prompts.folder(swarm.slug)
        research = self._research()
        base = research.base if research is not None else "main"
        slug = research.slug if research is not None else self.cfg.repo
        links = export.Links(
            folder=f"https://github.com/{slug}/tree/{base}/{folder}" if st.pushed else None,
            page=f"https://github.com/{slug}/blob/{base}/{folder}index.html" if st.pushed else None,
            infra_pr=st.infra_pr,
            artifacts=[(w, u) for w, u in st.artifacts],
            artifacts_skipped=None if st.artifacts else (st.artifacts_skipped or "none made"),
        )
        notes = list(st.notes)
        if st.blocked:
            notes.insert(0, f"Not published to {base}: {'; '.join(st.blocked[:5])}.")
        elif st.pushed is None:
            notes.insert(0, f"Nothing was published to {base}.")
        if st.skipped:
            notes.append(f"Verification was skipped: {st.skipped}.")
        stop = "cancelled" if st.cancelled else swarm.stop_reason
        agents = sum(1 for m in swarms_store.members(self.conn, swarm.code)
                     if not _concluding_run(m))  # fmt: skip
        lead: list[str] = []
        if swarm.arch == "tournament":  # PER-395: the winner, its score, and the rerun
            lead.append(tournament.report_line(self._tournament(swarm.code), st.verdicts or []))
        return export.report_text(swarm, stop=stop, agents=agents, used=self._used_text(swarm),
                                  top=top, links=links, notes=notes, lead=lead)  # fmt: skip

    # -- helpers -----------------------------------------------------------------------------

    def _posts(self, code: str) -> list[swarms_store.Post]:
        """Every post of the swarm's board, oldest first."""
        out: list[swarms_store.Post] = []
        after: int | None = None
        while True:
            page = swarms_store.posts(self.conn, code, after_id=after, limit=1000)
            out += page
            if len(page) < 1000:
                return out
            after = page[-1].id

    def _load(self, code: str) -> _State | None:
        return _State.of(kv_get(self.conn, CONCLUDE_KV + code.upper()))

    def _save(self, code: str, st: _State) -> None:
        with atomic(self.conn):
            kv_set(self.conn, CONCLUDE_KV + code.upper(), asdict(st))


def branch(swarm_id: str, code: str) -> str:
    return f"swarm/{swarm_id.upper()}/{code.upper()}"


def final_branch(swarm_id: str) -> str:
    return f"swarm/{swarm_id.upper()}/final"


def infra_branch(swarm_id: str) -> str:
    return f"swarm/{swarm_id.upper()}/infra"


def _stop_words(why: str | None) -> str:
    return export.STOP_WORDS.get(why or "", why or "done")


async def _blob_problem(git: GitRunner, e: Entry, secrets: Sequence[str]) -> str | None:
    if e.mode == "120000":
        return "is a symlink"
    data = await publish.read_blob(git, e.sha, publish.MAX_FILE)
    if data is None:
        return "is over 5 MB"
    if publish.secret_in(secrets, data.decode(errors="replace")):
        return "holds a secret"
    return None


def _artifact_links(text: str | None, out_of_budget: bool) -> tuple[list[list[str]], str | None]:
    """What the synthesis's ``artifacts.json`` says: the links that are claude.ai artifact
    links (anything else is dropped), and why there are none."""
    if text is None:
        return [], ("the reserve ran out" if out_of_budget
                    else "the synthesis didn't say what it made")  # fmt: skip
    try:
        raw: Any = json.loads(text)
    except ValueError:
        return [], "the synthesis's artifacts.json didn't parse"
    if not isinstance(raw, dict):
        return [], "the synthesis's artifacts.json didn't parse"
    d = cast(dict[str, Any], raw)
    links: list[list[str]] = []
    for what in ("takeaways", "board"):
        url = d.get(what)
        if isinstance(url, str) and _ARTIFACT_URL.fullmatch(url.strip()):
            links.append([what, url.strip()])
    skipped = d.get("skipped")
    why = verify.flat(skipped, 160) if isinstance(skipped, str) and skipped.strip() else None
    if not links:
        return [], why or "the synthesis made none"
    return links, None
