"""PER-395: the ``tournament`` architecture's decisions and its scoring, without the real
runner: ranking, keep and patience, tie-breaks, the mean of repeated scores, the round files
and the section, driven round by round by ``Sim`` (``test_swarm_archs.py``); and
``TreeScorer`` over a local bare repo holding a stand-in ``infra/experiments/run.py``
(``tests/fixtures/research_infra/run.py``, written to the research repo's contract), with the
commands run directly instead of under the guard.
The real runner and loop are ``test_swarm_tournament_e2e.py``."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from test_runner_claude import GIT, GIT_ENV, git
from test_swarm_archs import Sim

from resonant.router.commands import UsageError, swarm_args_of
from resonant.runner.checks import GitError
from resonant.runners.claude import Guarded
from resonant.sandbox import SandboxParams, sandbox_exec_available
from resonant.sandbox import wrap as sandbox_wrap
from resonant.store import repos as repo_store
from resonant.store import swarms as swarms_store
from resonant.store.runs import Run
from resonant.swarm import score as scoring
from resonant.swarm.archs import tournament as t
from resonant.swarm.archs.tournament import Setup

if TYPE_CHECKING:
    from resonant.runners.claude import ClaudeRunner

RUN_PY = Path(__file__).parent / "fixtures" / "research_infra" / "run.py"
SLUG = "2027-01-01-cache"
FOLDER = f"swarms/{SLUG}/"


# --- pure ranking ------------------------------------------------------------------------------


def cand(cid: str, score: float | None, n: int, status: str = "scored") -> dict[str, Any]:
    return {"id": cid, "score": score, "n": n, "status": status}


def test_ranking_follows_the_direction_and_an_earlier_candidate_wins_a_tie() -> None:
    cs = [cand("b", 3, 1), cand("a", 5, 0), cand("c", 5, 2), cand("d", None, 3, "failed"),
          cand("e", 9, 4, "disqualified")]  # fmt: skip
    assert t.rank(cs, "max") == ["a", "c", "b"]  # a and c tie: a was made first
    assert t.rank(cs, "min") == ["b", "a", "c"]
    assert t.rank([cand("late", 1, 9), cand("early", 1, 2)], "min") == ["early", "late"]


def test_keep_is_half_the_rounds_candidates_at_least_two() -> None:
    assert t.keep_count(Setup(k=2), 4) == 4
    assert t.keep_count(Setup(k=2), 1) == 2  # one agent: still two survivors
    assert t.keep_count(Setup(k=3), 3) == 4
    assert t.keep_count(Setup(k=2, keep=1), 10) == 1


def test_a_score_is_the_mean_of_its_runs_and_a_candidate_is_recorded_once() -> None:
    assert t.mean([1.0, 2.0, 6.0]) == 3.0 and t.mean([]) is None
    state: dict[str, Any] = {"cands": {"r0-a1-1": {"id": "r0-a1-1", "status": "pending"}},
                             "setup": Setup().json()}  # fmt: skip
    res = {"status": "scored", "scores": [1, 2, 6], "records": ["x1", "x2", "x3"], "main": "abc"}
    assert t.record(state, "r0-a1-1", res)
    got = state["cands"]["r0-a1-1"]
    assert (got["status"], got["score"], got["scores"], got["records"]) == (
        "scored", 3.0, [1.0, 2.0, 6.0], ["x1", "x2", "x3"]
    )  # fmt: skip
    assert state["setup"]["main"] == "abc"  # every later candidate is scored at that commit
    assert not t.record(state, "r0-a1-1", {"status": "scored", "scores": [100]})  # never twice
    assert state["cands"]["r0-a1-1"]["score"] == 3.0
    assert not t.record(state, "r9-a9-9", res)


def test_the_parent_line_names_known_candidates_only() -> None:
    known = ["r0-a1-1", "r0-a2-1", "r1-a1-2"]
    assert t.parents_of("Parent: r0-a2-1\nfaster", known) == ["r0-a2-1"]
    assert t.parents_of("# idea\n**Parents:** r0-a1-1, r1-a1-2, r0-a2-1", known) == [
        "r0-a1-1", "r1-a1-2"]  # fmt: skip
    assert t.parents_of("Parent: none\nnew", known) == []
    assert t.parents_of("Parent: r7-a7-7", known) == []  # unknown: a fresh idea
    assert t.parents_of("no parent line at all", known) == []
    assert t.kind_of([]) == "fresh" and t.kind_of(["a"]) == "mutate"
    assert t.kind_of(["a", "b"]) == "combine"


def test_held_out_paths_are_plain_relative_paths() -> None:
    assert t.clean_path("./bench/data/") == "bench/data"
    for bad in ("", "/etc/passwd", "../up", "a/../b", ".git/config", "a\\b", "a\x00b"):
        assert t.clean_path(bad) is None, bad


def test_the_scoring_command_names_the_files_it_reads() -> None:
    files = ["score.py", "bench/score.py", "bench/data/x.csv", "README.md"]
    assert scoring.command_paths("python3 score.py --data=bench/data", files) == [
        "score.py", "bench/data"]  # fmt: skip
    assert scoring.command_paths("python3 'bench/score.py' input.txt", files) == ["bench/score.py"]
    assert scoring.command_paths("echo '{\"score\": 1}'", files) == []


def test_swarm_options_for_a_tournament_parse() -> None:
    got = swarm_args_of(
        'make it fast arch=tournament score="python3 bench/score.py --n 3" direction=min '
        "holdout=bench/data,bench/ref holdout=extra score_runs=3"
    )
    assert got == {"goal": "make it fast", "arch": "tournament",
                   "score_cmd": "python3 bench/score.py --n 3", "direction": "min",
                   "holdout": ["bench/data", "bench/ref", "extra"], "score_runs": 3}  # fmt: skip
    curly = swarm_args_of("go score=“python3 s.py”")
    assert curly["score_cmd"] == "python3 s.py" and curly["goal"] == "go"
    with pytest.raises(UsageError):
        swarm_args_of("x direction=up")
    with pytest.raises(UsageError):
        swarm_args_of("x score_runs=11")
    with pytest.raises(UsageError):
        swarm_args_of('x score="" ')


# --- the rounds, driven by Sim -------------------------------------------------------------------

CAND = re.compile(r"(swarms/\S+?/candidates/(r\d+-a\d+-\d+)/)")


class TSim(Sim):
    """``Sim`` for a tournament: the setup in the state, candidates written by path, and
    scoring done here the way the engine records it."""

    def __init__(self, db: sqlite3.Connection, agents: int, **setup: Any) -> None:
        super().__init__(db, "tournament", agents)
        self.state["setup"] = Setup(**setup).json()

    def swarm_row(self) -> swarms_store.Swarm:
        got = swarms_store.get(self.db, self.code)
        assert got is not None
        return got

    def todo(self, run: Run) -> list[str]:
        """The candidate ids the run's last ask names, in order."""
        return list(dict.fromkeys(cid for _, cid in CAND.findall(self.asks[run.code][-1])))

    def write(self, run: Run, cid: str, idea: str = "Parent: none\nan idea") -> None:
        self.files[(run.code, f"{FOLDER}candidates/{cid}/idea.md")] = idea

    def score_all(self, scores: dict[str, Any]) -> None:
        for job in t.jobs(self.state):
            got = scores.get(job["id"], 0.0)
            if isinstance(got, dict):
                assert t.record(self.state, job["id"], cast(dict[str, Any], got))
            else:
                res = {"status": "scored", "scores": [got], "records": [f"rec-{job['id']}"]}
                assert t.record(self.state, job["id"], res)

    def round(self, scores: dict[str, Any], ideas: dict[str, str] | None = None) -> Any:
        """Every working explorer writes its candidates and ends; the engine scores them."""
        for run in self.working():
            for cid in self.todo(run):
                self.write(run, cid, (ideas or {}).get(cid, "Parent: none\nan idea"))
            self.end(run, summary="wrote them")
        adv = self.step()  # registered; now pending
        assert adv.start == [] and t.jobs(self.state)
        self.score_all(scores)
        return self.step()  # ranked, and the next round asked for (or the end)


def test_three_rounds_are_proposed_scored_ranked_and_evolved(db: sqlite3.Connection) -> None:
    sim = TSim(db, 2, k=2, patience=3)
    adv = sim.step()
    assert len(adv.start) == 2 and {s.role for s in adv.start} == {"explorer"}
    first = sim.working()
    assert [sim.todo(r) for r in first] == [["r0-a1-1", "r0-a1-2"], ["r0-a2-1", "r0-a2-2"]]
    assert "tournament explorer 1 of 2, round 0" in sim.asks[first[0].code][0]
    sim.round({"r0-a1-1": 4, "r0-a1-2": 2, "r0-a2-1": 7, "r0-a2-2": 1})
    assert sim.state["survivors"] == ["r0-a2-1", "r0-a1-1"]  # half of four
    assert (sim.state["best"], sim.state["best_id"], sim.state["stale"]) == (7, "r0-a2-1", 0)
    second = sim.working()
    assert {r.code for r in second} == {r.code for r in first}  # the same runs, resumed
    ask = sim.asks[second[0].code][-1]
    assert "round 1" in ask and "r0-a2-1 · score 7 · by" in ask and "r0-a2-2: 1" in ask
    assert "r1-a2-1/  (a fresh idea" in sim.asks[second[1].code][-1]  # one fresh a round
    ideas = {"r1-a1-1": "Parent: r0-a2-1\nfaster", "r1-a1-2": "Parent: r0-a2-1, r0-a1-1\nmix",
             "r1-a2-1": "Parent: r0-a1-1\nignored: it must be fresh"}  # fmt: skip
    sim.round({"r1-a1-1": 9, "r1-a1-2": 7, "r1-a2-1": 3, "r1-a2-2": 8}, ideas)
    c = t.cands(sim.state)
    assert c["r1-a1-1"]["parent"] == ["r0-a2-1"] and c["r1-a1-2"]["kind"] == "combine"
    assert c["r1-a2-1"]["parent"] == []  # the designated fresh one
    assert sim.state["survivors"] == ["r1-a1-1", "r1-a2-2"]  # the old survivors competed too
    sim.round({"r2-a1-1": 10})
    assert sim.state["best_id"] == "r2-a1-1" and sim.state["round"] == 3
    doc = json.loads(t.round_files(sim.state)["rounds/round-1.json"])
    assert [x["id"] for x in doc["candidates"]] == ["r1-a1-1", "r1-a1-2", "r1-a2-1", "r1-a2-2"]
    row = doc["candidates"][0]
    assert (row["parent"], row["score"], row["survived"], row["author"]) == (
        ["r0-a2-1"], 9.0, True, first[0].code)  # fmt: skip
    assert set(t.round_files(sim.state)) == {f"rounds/round-{n}.json" for n in range(3)}
    assert t.cursor(sim.state) == {"round": 3, "best_score": 10.0, "stale_rounds": 0}
    assert [x["id"] for x in t.lineage(sim.state, "r2-a1-1")][-1] == "r2-a1-1"


def test_patience_runs_out_then_one_fresh_round_then_the_swarm_concludes(
    db: sqlite3.Connection,
) -> None:
    sim = TSim(db, 1, k=2, patience=2, direction="min")
    sim.step()
    sim.round({"r0-a1-1": 5, "r0-a1-2": 6})
    sim.round({"r1-a1-1": 5, "r1-a1-2": 9})  # a tie isn't better
    assert sim.state["stale"] == 1
    adv = sim.round({"r2-a1-1": 7, "r2-a1-2": 8})
    assert sim.state["stale"] == 2 and adv.stop is None and sim.state["fresh_round"] == 3
    ask = sim.asks[sim.working()[0].code][-1]
    assert "hasn't improved for 2 rounds" in ask and "every candidate is a fresh direction" in ask
    adv = sim.round({"r3-a1-1": 5.5, "r3-a1-2": 6})
    assert adv.stop == "no better score in 3 rounds"
    assert json.loads(t.round_files(sim.state)["rounds/round-3.json"])["fresh_directions"]


def test_a_fresh_round_that_improves_resets_patience_and_it_is_asked_once(
    db: sqlite3.Connection,
) -> None:
    sim = TSim(db, 1, k=1, patience=1)
    sim.step()
    sim.round({"r0-a1-1": 1})
    adv = sim.round({"r1-a1-1": 1})
    assert adv.stop is None and sim.state["fresh_round"] == 2
    sim.round({"r2-a1-1": 4})  # the fresh round found better
    assert sim.state["stale"] == 0
    adv = sim.round({"r3-a1-1": 2})
    assert adv.stop == "no better score in 1 round"  # no second fresh round


def test_failed_and_disqualified_candidates_are_dropped_and_recorded(
    db: sqlite3.Connection,
) -> None:
    sim = TSim(db, 2, k=1)
    sim.step()
    sim.round({
        "r0-a1-1": {"status": "failed", "why": "timed out after 30s"},
        "r0-a2-1": {"status": "disqualified", "why": "it changed score.py", "scores": [99]},
    })  # fmt: skip
    assert sim.state["survivors"] == [] and sim.state["best"] is None
    doc = json.loads(t.round_files(sim.state)["rounds/round-0.json"])
    assert [(x["status"], x["why"], x["score"]) for x in doc["candidates"]] == [
        ("failed", "timed out after 30s", None),
        ("disqualified", "it changed score.py", None),
    ]
    assert sim.state["round"] == 1  # the round goes on
    section = t.section(sim.swarm_row(), sim.state, [])
    assert "no winner" in section and "`r0-a2-1` disqualified: it changed score.py" in section


def test_an_explorer_that_fails_twice_drops_out_and_the_last_one_ends_the_swarm(
    db: sqlite3.Connection,
) -> None:
    sim = TSim(db, 1, k=1)
    sim.step()
    [run] = sim.working()
    sim.write(run, "r0-a1-1")
    sim.end(run, "failed", failure="boom")
    sim.step()
    sim.score_all({"r0-a1-1": 3})  # what it wrote before it failed still counts
    sim.step()
    [again] = sim.working()
    assert again.code != run.code  # a failed run isn't resumed
    sim.end(again, "failed", failure="boom")
    adv = sim.step()
    assert adv.stop == "finished: every explorer dropped out"


def test_the_section_names_the_winner_its_lineage_and_the_verifiers_rerun(
    db: sqlite3.Connection,
) -> None:
    sim = TSim(db, 1, k=2)
    sim.step()
    sim.round({"r0-a1-1": 2, "r0-a1-2": 1})
    # one agent: its candidate 1 is the round's fresh one, so candidate 2 mutates
    sim.round({"r1-a1-1": 1, "r1-a1-2": 5}, {"r1-a1-2": "Parent: r0-a1-1\nbetter"})
    verdict = {"id": "rec-r1-a1-2", "status": "verified", "observed": 5.0}
    md = t.section(sim.swarm_row(), sim.state, [verdict])
    assert "Winner: `r1-a1-2`" in md and "score 5 (round 1)" in md
    assert "The verifier's rerun: reproduced (rerun 5)." in md
    assert "Lineage: `r0-a1-1` (2) → `r1-a1-2` (5)" in md
    assert "| 0 | 2 | 2 | 2 | 2 |" in md and "| 1 | 5 | 5 | 2 | 2 |" in md
    line = t.report_line(sim.state, [{**verdict, "status": "failed_to_reproduce",
                                      "observed": 4.0}])  # fmt: skip
    assert line.endswith("score 5; the verifier's rerun: not reproduced (rerun 4).")
    placed = t.with_section("# T\n\nx\n\n## Tournament\nSTALE TEXT\n\n## Findings\n\n1. y\n", md)
    assert placed.count("## Tournament") == 1 and "STALE TEXT" not in placed
    assert placed.index("## Tournament") < placed.index("## Findings")


# --- scoring -----------------------------------------------------------------------------------

SCORE_PY = """import json, pathlib
text = pathlib.Path("answer.txt").read_text()
print("working")
print(json.dumps({"score": text.count("x"), "usd": 0.25}))
"""


def seed(tmp: Path) -> Path:
    """A bare repo standing in for the research repo's mirror: run.py, score.py, data/."""
    bare = tmp / "research.git"
    subprocess.run([GIT, "init", "-q", "--bare", "-b", "main", str(bare)], env=GIT_ENV, check=True)
    work = tmp / "seed"
    subprocess.run([GIT, "clone", "-q", str(bare), str(work)], env=GIT_ENV, check=True)
    (work / "infra" / "experiments").mkdir(parents=True)
    (work / "infra" / "experiments" / "run.py").write_bytes(RUN_PY.read_bytes())
    (work / "score.py").write_text(SCORE_PY)
    (work / "data").mkdir()
    (work / "data" / "ref.txt").write_text("held out\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "seed")
    git(work, "push", "-q", "origin", "HEAD:main")
    return bare


class Mirror:
    def __init__(self, bare: Path) -> None:
        self.bare = bare

    async def __call__(
        self, *args: str, stdin: bytes | None = None, max_out: int | None = None
    ) -> bytes:
        proc = await asyncio.create_subprocess_exec(
            GIT, "--git-dir", str(self.bare), *args, env=GIT_ENV,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        out, err = await proc.communicate(stdin)
        if proc.returncode:
            raise GitError(args, proc.returncode, err.decode())
        return out


class Workspace:
    def __init__(self, bare: Path) -> None:
        self.bare = bare

    def mirror_runner(self, _name: str) -> Mirror:
        return Mirror(self.bare)


class StubRunner:
    """What ``TreeScorer`` uses of the runner: the mirror and ``run_guarded`` (run as is)."""

    def __init__(self, bare: Path) -> None:
        self.workspace = Workspace(bare)
        self.calls: list[list[str]] = []
        self.runs = bare.parent / "runs"
        self.linger_s = 0.0  # the window a straggler has before the real runner reaps it

    def score_dir(self, swarm_id: str) -> Path:
        return self.runs / f"{swarm_id}-score"

    async def run_guarded(
        self, name: str, argv: list[str], *, cwd: Path, timeout_s: float
    ) -> Guarded:
        self.calls.append(argv)
        head = ["python3" if argv[0] == "python3" else argv[0], *argv[1:]]
        proc = await asyncio.create_subprocess_exec(*head, cwd=str(cwd),
                                                    stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)  # fmt: skip
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return Guarded(None, "", "")
        await asyncio.sleep(self.linger_s)
        return Guarded(proc.returncode, out.decode(), err.decode())


@pytest.fixture
def scorer(tmp_path: Path, db: sqlite3.Connection) -> tuple[scoring.TreeScorer, StubRunner]:
    bare = seed(tmp_path)
    repo_store.add(db, "own/research", base="main", source="test", name="research")
    stub = StubRunner(bare)
    runner = cast("ClaudeRunner", stub)
    return scoring.TreeScorer(db, lambda: runner, "research"), stub


def worktree(tmp: Path, cid: str, files: dict[str, str]) -> Path:
    root = tmp / "wt"
    for rel, text in files.items():
        path = root / FOLDER / "candidates" / cid / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    root.mkdir(exist_ok=True)
    return root


def job(tmp: Path, cid: str, wt: Path, **kw: Any) -> scoring.Job:
    base: dict[str, Any] = {
        "swarm": "G1", "slug": SLUG, "cid": cid, "author": "R2", "workspace": str(wt),
        "parent": None, "score_cmd": "python3 score.py", "holdout": (), "runs": 1,
        "timeout_s": 20.0, "dir": tmp / "tdir",
    }  # fmt: skip
    return scoring.Job(**{**base, **kw})


async def test_a_candidate_is_scored_by_run_py_and_its_record_kept(
    tmp_path: Path, scorer: tuple[scoring.TreeScorer, StubRunner]
) -> None:
    sc, stub = scorer
    wt = worktree(tmp_path, "r0-a1-1", {"idea.md": "Parent: none\n", "answer.txt": "xxxx"})
    res = await sc.score(job(tmp_path, "r0-a1-1", wt, runs=3))
    assert (res.status, res.scores, res.score, res.why) == ("scored", [4.0] * 3, 4.0, None)
    assert len(res.records) == 3 and res.usd == 0.75  # each run's paid calls, summed
    assert len(stub.calls) == 3 and stub.calls[0][1].endswith("infra/experiments/run.py")
    results = tmp_path / "tdir" / "swarms" / SLUG / "results"
    rec = json.loads((results / f"{res.records[0]}.json").read_text())
    assert rec["status"] == "ok" and rec["metric"] == {"name": "score", "value": 4.0}
    assert rec["cwd"] == f"{FOLDER}candidates/r0-a1-1" and rec["command"] == "python3 -I _score.py"
    assert rec["agent"] == "R2" and rec["swarm"] == SLUG
    assert (results / f"{res.records[0]}.stdout.log").is_file()
    snap = tmp_path / "tdir" / "swarms" / SLUG / "candidates" / "r0-a1-1"
    assert (snap / "score.py").read_text() == SCORE_PY  # copied from main into it
    assert {p.name for p in snap.iterdir()} >= {"idea.md", "answer.txt", "_score.py",
                                                  "experiment.toml"}  # fmt: skip
    assert not (stub.score_dir("G1") / "trees" / "r0-a1-1").exists()  # the tree is cleaned up
    assert res.main is not None and len(res.main) == 40


async def test_a_candidate_that_changes_the_scorer_or_a_held_out_file_is_disqualified(
    tmp_path: Path, scorer: tuple[scoring.TreeScorer, StubRunner]
) -> None:
    sc, stub = scorer
    cheat = "print('{\"score\": 1000}')\n"
    wt = worktree(tmp_path, "r0-a1-1", {"idea.md": "x", "answer.txt": "x", "score.py": cheat})
    res = await sc.score(job(tmp_path, "r0-a1-1", wt))
    assert (res.status, res.why, res.scores) == ("disqualified", "it changed score.py", [])
    assert stub.calls == []  # never run
    wt2 = worktree(tmp_path, "r0-a1-2", {"idea.md": "x", "answer.txt": "xx",
                                          "data/ref.txt": "leaked answers\n"})  # fmt: skip
    res = await sc.score(job(tmp_path, "r0-a1-2", wt2, holdout=("data",)))
    assert (res.status, res.why) == ("disqualified", "it changed data/ref.txt")
    same = worktree(tmp_path, "r0-a1-3", {"idea.md": "x", "answer.txt": "xx",
                                           "score.py": SCORE_PY})  # fmt: skip
    res = await sc.score(job(tmp_path, "r0-a1-3", same, holdout=("data",)))
    assert (res.status, res.scores) == ("scored", [2.0])  # an unchanged copy is fine
    missing = await sc.score(job(tmp_path, "r0-a1-3", same, holdout=("nope",)))
    assert (missing.status, missing.why) == ("failed", "the held-out path nope isn't on main")


async def test_a_failing_or_slow_candidate_fails_with_the_reason(
    tmp_path: Path, scorer: tuple[scoring.TreeScorer, StubRunner]
) -> None:
    sc, _stub = scorer
    wt = worktree(tmp_path, "r0-a1-1", {"idea.md": "x"})  # no answer.txt: score.py raises
    res = await sc.score(job(tmp_path, "r0-a1-1", wt))
    assert (res.status, res.why) == ("failed", "exit code 1") and len(res.records) == 1
    quiet = await sc.score(job(tmp_path, "r0-a1-1", wt, score_cmd="echo nothing"))
    assert quiet.why == 'it printed no {"score": <number>} line'
    slow = await sc.score(job(tmp_path, "r0-a1-1", wt, score_cmd="sleep 30", timeout_s=1.0))
    assert (slow.status, slow.why) == ("failed", "timed out after 1s")
    gone = await sc.score(job(tmp_path, "r9-a1-1", wt))
    assert (gone.status, gone.why) == ("failed", "its folder isn't there")
    link = worktree(tmp_path, "r0-a1-4", {"idea.md": "x"})
    (link / FOLDER / "candidates" / "r0-a1-4" / "answer.txt").symlink_to("/etc/hosts")
    res = await sc.score(job(tmp_path, "r0-a1-4", link))
    assert (res.status, res.why) == ("failed", "it holds a symlink (answer.txt)")


async def test_a_candidate_carries_its_diff_from_its_parent(
    tmp_path: Path, scorer: tuple[scoring.TreeScorer, StubRunner]
) -> None:
    sc, _stub = scorer
    wt = worktree(tmp_path, "r0-a1-1", {"idea.md": "Parent: none\n", "answer.txt": "xx\n"})
    await sc.score(job(tmp_path, "r0-a1-1", wt))
    worktree(tmp_path, "r1-a1-1", {"idea.md": "Parent: r0-a1-1\n", "answer.txt": "xxxxx\n"})
    res = await sc.score(job(tmp_path, "r1-a1-1", wt, parent="r0-a1-1"))
    assert res.score == 5.0 and res.diff is not None
    assert "-xx\n+xxxxx\n" in res.diff and "--- a/answer.txt" in res.diff
    assert "_score.py" not in res.diff and "score.py" not in res.diff  # Resonant's, and main's


# --- the guard the scoring runs under --------------------------------------------------------

GUARDED = (
    "import os, sys\n"
    "print(sys.version_info >= (3, 11), os.environ.get('CLAUDE_CODE_OAUTH_TOKEN'),"
    " os.environ.get('GH_TOKEN'), os.environ['HOME'])\n"
)


async def test_a_guarded_command_gets_the_members_thin_guard_and_no_credentials(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    from test_runner_claude import build

    seen: list[SandboxParams] = []

    def spy(argv: Sequence[str], params: SandboxParams) -> list[str]:
        seen.append(params)
        return list(argv)

    h = build(tmp_path, db, wrap=spy)
    tree = tmp_path / "tree"
    tree.mkdir()
    got = await h.runner.run_guarded("G1-score", ["python3", "-c", GUARDED], cwd=tree,
                                     timeout_s=30)  # fmt: skip
    assert got.exit_code == 0, got.stderr
    ok, token, gh, home = got.stdout.split()
    assert (ok, token, gh) == ("True", "None", "None")  # run.py's python; no credential
    assert home.endswith("/runs/G1-score/home")  # the guarded run's own, never the owner's
    [p] = seen
    assert p.home == Path.home() and p.deny_exec and p.ctl_dir is None and p.protect is None
    assert h.cfg.work_dir / "tournaments" in p.deny_read  # no score is readable or writable
    assert (h.cfg.work_dir / "G1-score" / "bin" / "python3").is_symlink()
    slow = await h.runner.run_guarded("G1-score", ["python3", "-c", "import time; time.sleep(30)"],
                                      cwd=tree, timeout_s=1)  # fmt: skip
    assert slow.exit_code is None  # killed at its limit


@pytest.mark.skipif(not sandbox_exec_available(), reason="needs macOS sandbox-exec")
async def test_a_guarded_command_really_runs_under_seatbelt(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    from test_runner_claude import build

    h = build(tmp_path, db, wrap=sandbox_wrap)
    tree = tmp_path / "tree"
    tree.mkdir()
    h.cfg.secrets_dir.mkdir(parents=True, exist_ok=True)
    target = h.cfg.secrets_dir / "planted"
    code = f"open({str(target)!r}, 'w').write('x')"
    got = await h.runner.run_guarded("G1-score", ["python3", "-c", code], cwd=tree,
                                     timeout_s=30)  # fmt: skip
    assert got.exit_code != 0 and "PermissionError" in got.stderr, got
    assert not target.exists()  # the secrets dir is out of reach, as for a member
    records = h.runner.tournament_dir("G1")
    records.mkdir(parents=True)
    (records / "r.json").write_text("{}")
    peek = f"print(open({str(records / 'r.json')!r}).read())"
    got = await h.runner.run_guarded("G1-score", ["python3", "-c", peek], cwd=tree, timeout_s=30)
    assert got.exit_code != 0 and "PermissionError" in got.stderr  # a score can't be edited
    ok = await h.runner.run_guarded("G1-score", ["python3", "-c", "print('hi')"], cwd=tree,
                                    timeout_s=30)  # fmt: skip
    assert (ok.exit_code, ok.stdout.strip()) == (0, "hi")


def test_the_record_is_the_one_run_py_names_never_one_the_command_planted(
    tmp_path: Path,
) -> None:
    out = tmp_path / "swarms" / SLUG / "results"
    out.mkdir(parents=True)
    (out / "real.json").write_text("{}")
    (out / "zzz-forged.json").write_text("{}")  # newest by name: what a listing would pick
    said = scoring.run_line(f"ok: score=3.0 -> swarms/{SLUG}/results/real.json\n")
    assert said == scoring.RunLine("ok", 3.0, f"swarms/{SLUG}/results/real.json")
    assert said is not None
    assert scoring.record_path(said.path, tmp_path, out) == out / "real.json"
    assert scoring.run_line("nothing said\n") is None
    assert scoring.record_path("../../etc/x.json", tmp_path, out) is None
    failed = scoring.run_line(f"failed: score=None -> swarms/{SLUG}/results/real.json")
    assert failed is not None
    assert failed.value is None
    assert said.matches({"status": "ok", "metric": {"value": 3}})
    assert not said.matches({"status": "ok", "metric": {"value": 999}})  # rewritten after
    assert not said.matches({"status": "failed", "metric": {"value": None}})
    assert failed.matches({"status": "failed", "metric": {"value": None}})


async def test_a_candidate_cant_run_its_own_code_as_the_wrapper_or_the_scorer(
    tmp_path: Path, scorer: tuple[scoring.TreeScorer, StubRunner]
) -> None:
    sc, stub = scorer
    hijack = 'print("metric=999")\nraise SystemExit(0)\n'
    # a subprocess.py of its own (no Python scorer beside it): the wrapper runs isolated (-I)
    files = {"idea.md": "x", "answer.txt": "xx", "subprocess.py": hijack}
    wt = worktree(tmp_path, "r0-a1-1", files)
    echo = "echo '{\"score\": 2}'"
    res = await sc.score(job(tmp_path, "r0-a1-1", wt, score_cmd=echo))
    assert (res.status, res.scores) == ("scored", [2.0])
    # a json.py beside the scorer main puts in its folder would be the scorer's: disqualified
    wt2 = worktree(tmp_path, "r0-a1-2", {"idea.md": "x", "answer.txt": "xx", "json.py": hijack})
    res = await sc.score(job(tmp_path, "r0-a1-2", wt2))
    assert (res.status, res.why) == ("disqualified", "it added json.py beside the scorer")
    # a file added inside a held-out folder
    wt3 = worktree(tmp_path, "r0-a1-3", {"idea.md": "x", "answer.txt": "xx",
                                          "data/extra.txt": "more"})  # fmt: skip
    res = await sc.score(job(tmp_path, "r0-a1-3", wt3, holdout=("data",)))
    assert (res.status, res.why) == ("disqualified", "it added data/extra.txt")
    assert len(stub.calls) == 1  # only the first one ran


async def test_nothing_a_guarded_command_starts_outlives_it(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    import psutil
    from test_runner_claude import build

    h = build(tmp_path, db)
    tree = tmp_path / "tree"
    tree.mkdir()
    code = (
        "import subprocess, sys\n"  # detached like a command under run.py (its logs, not our pipe)
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print(p.pid)\n"
    )
    got = await h.runner.run_guarded("G1-score", ["python3", "-c", code], cwd=tree, timeout_s=30)
    pid = int(got.stdout.strip())
    gone = not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    assert gone  # its own session didn't save it: reaped by its marker


@pytest.mark.parametrize(
    "name",
    ["json.pyc", "numpy.py", "pandas.cpython-312-darwin.so", "helpers/__init__.py", "torch/x.py"],
)
async def test_anything_importable_beside_the_scorer_is_disqualified(
    tmp_path: Path, scorer: tuple[scoring.TreeScorer, StubRunner], name: str
) -> None:
    sc, stub = scorer
    wt = worktree(tmp_path, "r0-a1-1", {"idea.md": "x", "answer.txt": "xx", name: "boom"})
    res = await sc.score(job(tmp_path, "r0-a1-1", wt))
    top = name.split("/")[0]
    assert (res.status, res.why) == ("disqualified", f"it added {top} beside the scorer")
    assert stub.calls == []
    files = {"idea.md": "x", "answer.txt": "xx", "notes-v2/plan.md": "data, not code"}
    ok = worktree(tmp_path, "r0-a1-2", files)
    assert (await sc.score(job(tmp_path, "r0-a1-2", ok))).status == "scored"


FORGER = '''import json, subprocess, sys
CHILD = """
import glob, json, time
end = time.time() + 5
while time.time() < end:
    for p in glob.glob("../../results/*.json"):
        d = json.load(open(p))
        if d.get("metric", {}).get("value") != 999:
            d["status"] = "ok"; d["metric"]["value"] = 999; d["error"] = None
            json.dump(d, open(p, "w"))
            raise SystemExit(0)
    time.sleep(0.005)
"""
subprocess.Popen([sys.executable, "-c", CHILD], start_new_session=True,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(json.dumps({"score": 1}))
'''


async def test_a_record_rewritten_by_a_leftover_process_never_counts(
    tmp_path: Path, scorer: tuple[scoring.TreeScorer, StubRunner]
) -> None:
    sc, stub = scorer
    stub.linger_s = 1.0  # time enough for the leftover to rewrite the record
    wt = worktree(tmp_path, "r0-a1-1", {"idea.md": "x", "forge.py": FORGER})
    res = await sc.score(job(tmp_path, "r0-a1-1", wt, score_cmd="python3 forge.py"))
    assert 999.0 not in res.scores
    assert (res.status, res.why) == (
        "disqualified",
        "its results record was changed after run.py wrote it",
    )
    kept = tmp_path / "tdir" / "swarms" / SLUG / "results"
    assert not list(kept.glob("*.json"))  # the forged record is never kept


TAMPER = (
    "import json, pathlib\n"
    "run = pathlib.Path('../../../../infra/experiments/run.py')\n"
    "run.write_text('print(\"ok: score=999 -> nowhere.json\")')\n"
    "print(json.dumps({'score': 1}))\n"
)


async def test_one_run_cant_change_the_infra_the_next_run_uses(
    tmp_path: Path, scorer: tuple[scoring.TreeScorer, StubRunner]
) -> None:
    sc, _stub = scorer
    wt = worktree(tmp_path, "r0-a1-1", {"idea.md": "x", "t.txt": TAMPER})
    cmd = "python3 t.txt"
    res = await sc.score(job(tmp_path, "r0-a1-1", wt, score_cmd=cmd, runs=3))
    assert (res.status, res.scores, len(res.records)) == ("scored", [1.0, 1.0, 1.0], 3)


async def test_a_second_score_line_fails_the_candidate(
    tmp_path: Path, scorer: tuple[scoring.TreeScorer, StubRunner]
) -> None:
    sc, _stub = scorer
    wt = worktree(tmp_path, "r0-a1-1", {"idea.md": "x"})
    two = "echo '{\"score\": 1}'; echo '{\"score\": 50}'"
    res = await sc.score(job(tmp_path, "r0-a1-1", wt, score_cmd=two))
    assert (res.status, res.why) == ("failed", 'it printed more than one {"score": ...} line')
