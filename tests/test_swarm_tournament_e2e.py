"""PER-395: the ``tournament`` architecture end to end on the real ``ClaudeRunner``, loop and
swarm engine, with the fake ``claude`` CLI (``--turn-map``, ``{cand<N>}``) as the explorers
(and the verifier and the synthesis), a local bare repo as the research repo (a stand-in
``infra/experiments/run.py`` from ``tests/fixtures/research_infra`` and a trivial scoring
command: the count of ``x`` in a candidate's ``answer.txt``): four rounds to the patience stop
with a failing and a cheating candidate; the switch off and on mid-scoring; a full conclude
whose verifier reruns the winner; a cap mid-scoring; and the refusal without a scoring
command."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, cast

from test_runner_claude import GIT, GIT_ENV, Harness, build, git, killall
from test_swarm_engine import FakePlanner, attach, ended, looping, members, swarm, wait

from resonant.config import SwarmConfig, SwarmTournamentConfig
from resonant.gateway.channel import Channel
from resonant.loop import SlotPool
from resonant.store import swarms as swarms_store
from resonant.store import tasks as task_store
from resonant.store.db import kv_get, kv_set
from resonant.swarm import prompts
from resonant.swarm.conclude import Concluder
from resonant.swarm.engine import PLAN_KV, SwarmEngine, SwarmRefused, SwarmStarted

RUN_PY = Path(__file__).parent / "fixtures" / "research_infra" / "run.py"
GOAL = "write the answer with the most x in it"
SCORE_PY = """import json, pathlib
print(json.dumps({"score": pathlib.Path("answer.txt").read_text().count("x")}))
"""
SLOW_PY = """import json, pathlib, time
time.sleep(1.5)
print(json.dumps({"score": pathlib.Path("answer.txt").read_text().count("x")}))
"""
HEADER = (
    "# Swarm index\n\n| date | slug | goal | arch | status | link |\n|---|---|---|---|---|---|\n"
)


def seed(h: Harness) -> None:
    """The research repo's main: AGENTS.md, swarms/INDEX.md, run.py and the scoring scripts."""
    work = h.root / "seed-tournament"
    subprocess.run(
        [GIT, "clone", "-q", str(h.remotes["research"]), str(work)], env=GIT_ENV, check=True
    )
    (work / "AGENTS.md").write_text("# Rules for swarm agents\n")
    (work / "swarms").mkdir()
    (work / "swarms" / "INDEX.md").write_text(HEADER)
    (work / "infra" / "experiments").mkdir(parents=True)
    (work / "infra" / "experiments" / "run.py").write_bytes(RUN_PY.read_bytes())
    (work / "score.py").write_text(SCORE_PY)
    (work / "slow.py").write_text(SLOW_PY)
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "layout")
    git(work, "push", "-q", "origin", "HEAD:main")


def world(
    tmp_path: Path,
    db: sqlite3.Connection,
    turn_map: dict[str, Any],
    *,
    conclude: bool = False,
    patience: int = 1,
    **cfg: Any,
) -> tuple[Harness, SwarmEngine]:
    extra = ["--no-pr", "--turn-map", json.dumps(turn_map)]
    h = build(tmp_path, db, repos=("research",), extra=extra, max_runs=5)
    h.loop.slots = SlotPool(7, 1)
    seed(h)
    h.api.add_repo("own/research")  # the verifier's and synthesis's read-only tokens
    kv_set(db, "swarm_allowed", True)
    config = SwarmConfig(
        enabled=True,
        repo="research",
        tick_s=0.2,
        artifact_tools=[],
        tournament=SwarmTournamentConfig(patience=patience, score_timeout_s=60),
        **cfg,
    )
    engine = SwarmEngine(
        db,
        cfg=config,
        runner=lambda: h.runner,
        channel=cast(Channel, h.chan),
        planner=FakePlanner(),
        create_task=h.loop.create_task,
        cancel_task=h.loop.cancel,
        wake_task=h.loop.wake,
        concluder=Concluder(db, cfg=config, runner=lambda: h.runner) if conclude else None,
    )
    attach(h, engine, h.loop)
    return h, engine


def cands(*answers: str | dict[str, str] | None) -> dict[str, Any]:
    """An explorer's turn writing one candidate per answer (``None``: no answer.txt, so the
    scoring command fails; a dict: those files, with ``Parent:`` in ``idea.md``)."""
    files: dict[str, str] = {}
    for i, a in enumerate(answers, 1):
        files[f"{{cand{i}}}idea.md"] = "Parent: none\nmore x"
        if isinstance(a, dict):
            files.update({f"{{cand{i}}}{k}": v for k, v in a.items()})
        elif a is not None:
            files[f"{{cand{i}}}answer.txt"] = a
    return {"files": files, "turn_file": False, "answer": "wrote my candidates"}


CHEAT = {"answer.txt": "x", "score.py": "print('{\"score\": 999}')\n"}


def scored(db: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT detail FROM audit_log WHERE action = 'swarm.scored' ORDER BY id"
    ).fetchall()
    return [json.loads(r["detail"]) for r in rows]


def state(db: sqlite3.Connection, code: str = "G1") -> dict[str, Any]:
    raw = kv_get(db, PLAN_KV + code)
    assert isinstance(raw, dict)
    return cast(dict[str, Any], cast(dict[str, Any], raw)["state"])


def task_done(db: sqlite3.Connection, code: str = "G1") -> bool:
    task = task_store.get_task(db, cast(str, swarm(db, code).task_id))
    return task is not None and task.status == "done"


def tdir(h: Harness, code: str = "G1") -> Path:
    return h.runner.tournament_dir(code)


async def test_rounds_are_scored_by_the_engine_ranked_and_evolved_to_the_patience_stop(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    turns = {
        "explorer 1 of 2, round 0": cands("xx", CHEAT),
        "explorer 2 of 2, round 0": cands("xxx", None),
        "explorer 1 of 2, round 1": cands(
            {"idea.md": "Parent: r0-a2-1\nmore", "answer.txt": "xxxxx"}, "x"
        ),
        "explorer 2 of 2, round 1": cands("xxxx", "xx"),
        "explorer 1 of 2, round 2": cands("xxx", "x"),
        "explorer 2 of 2, round 2": cands("xx", "x"),
        "round 3": cands("x", "x"),
    }
    h, engine = world(tmp_path, db, turns)
    res = await engine.start(GOAL, "owner", agents=2, score_cmd="python3 score.py")
    assert isinstance(res, SwarmStarted) and "tournament" in res.text  # score= means tournament
    async with looping(h.loop):
        await wait(ended(db), "the tournament's patience stop", 150)
        await wait(lambda: task_done(db), "the swarm's task done, its cursor saved")
    s = swarm(db)
    assert (s.state, s.stop_reason, s.arch) == ("done", "no better score in 2 rounds", "tournament")
    assert s.score_cmd == "python3 score.py"
    ms = members(db)
    assert len(ms) == 2 and {m.role for m in ms} == {"explorer"}  # resumed every round
    for m in ms:
        argvs = [c["argv"] for c in h.argv_log(m.code)]
        assert len(argvs) == 4 and all("--resume" in a for a in argvs[1:])

    # every round's file, every candidate with its parent and score, and the drops
    base = tdir(h) / "swarms" / s.slug
    docs = [json.loads((base / f"rounds/round-{n}.json").read_text()) for n in range(4)]
    r0 = {c["id"]: c for c in docs[0]["candidates"]}
    assert (r0["r0-a1-1"]["score"], r0["r0-a2-1"]["score"]) == (2.0, 3.0)
    assert (r0["r0-a1-2"]["status"], r0["r0-a1-2"]["why"]) == (
        "disqualified",
        "it changed score.py",
    )
    assert (r0["r0-a2-2"]["status"], r0["r0-a2-2"]["why"]) == ("failed", "exit code 1")
    assert docs[0]["survivors"] == ["r0-a2-1", "r0-a1-1"]
    r1 = {c["id"]: c for c in docs[1]["candidates"]}
    assert r1["r1-a1-1"]["parent"] == ["r0-a2-1"] and r1["r1-a1-1"]["score"] == 5.0
    assert r1["r1-a2-1"]["parent"] == []  # the round's fresh one
    assert docs[1]["survivors"] == ["r1-a1-1", "r1-a2-1"]
    assert docs[3]["fresh_directions"] and docs[3]["best_so_far"] == 5.0
    assert all(c["author"] in {m.code for m in ms} for d in docs for c in d["candidates"])

    # scored by the engine, each candidate once, each with a results record
    got = scored(db)
    assert len(got) == 16 and len({g["candidate"] for g in got}) == 16
    records = list((base / "results").glob("*.json"))
    assert len(records) == 15  # every candidate that ran (the cheat never ran)
    rec = json.loads(next(p for p in records if "r1-a1-1" in p.read_text()).read_text())
    assert rec["command"] == "python3 -I _score.py" and rec["metric"]["value"] == 5.0

    # the explorers saw the ranking; the board never entered it
    said = [json.loads((h.tmp(m.code) / "turn-map.json").read_text()) for m in ms]
    round1 = said[0][1]["prompt"]
    assert (
        "Round 0's results:" in round1 and "r0-a1-2: disqualified (it changed score.py)" in round1
    )
    assert "r0-a2-1 · score 3 · by" in round1

    # the cursor in the task checkpoint; the end line names the winner
    task = task_store.get_task(db, cast(str, s.task_id))
    assert task is not None
    assert task.checkpoint.get("tournament") == {"round": 3, "best_score": 5.0, "stale_rounds": 2}
    [(_who, text)] = h.chan.sent
    assert "Tournament winner: r1-a1-1 by" in text and "score 5;" in text
    await killall(h)


async def test_off_then_on_mid_scoring_neither_rescores_nor_loses_a_candidate(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    turns = {"round 0": cands("xx", "xxx"), "round 1": cands("x", "x")}
    h, engine = world(tmp_path, db, turns, patience=5)
    res = await engine.start(GOAL, "owner", agents=2, arch="tournament",
                             score_cmd="python3 slow.py")  # fmt: skip
    assert isinstance(res, SwarmStarted)
    async with looping(h.loop):
        await wait(lambda: len(scored(db)) >= 1, "the first candidate scored", 90)
        await engine.set_allowed(False, by="owner", via="text")
        assert swarm(db).state == "paused"
        await wait(lambda: not engine.scoring_now("G1"), "the scoring to stop between candidates")
        before = len(scored(db))
        assert before < 4  # some left unscored while paused
        await asyncio.sleep(2.0)
        assert len(scored(db)) == before  # nothing scored while paused
        await engine.set_allowed(True, by="owner", via="text")
        await wait(lambda: "0" in state(db).get("kept", {}), "round 0 ranked after resuming", 90)
        await engine.cancel("G1", by="owner")
        await wait(ended(db), "the swarm cancelled", 60)
    got = scored(db)
    r0 = [g for g in got if g["candidate"].startswith("r0-")]
    assert sorted(g["candidate"] for g in r0) == ["r0-a1-1", "r0-a1-2", "r0-a2-1", "r0-a2-2"]
    c = state(db)["cands"]
    assert [c[i]["score"] for i in ("r0-a1-1", "r0-a1-2", "r0-a2-1", "r0-a2-2")] == [2, 3, 2, 3]
    assert all(len(c[i]["records"]) == 1 for i in c if i.startswith("r0-"))
    await killall(h)


VERIFIER = {
    "files": {
        "{folder}verification.json": json.dumps(
            {
                "results": [
                    {"id": "{record1}", "observed": 5.0, "exit_code": 0, "not_checkable": None}
                ]
            }
        )
    },
    "turn_file": False,
    "answer": "Reran 1.",
}
TAKEAWAYS = (
    "# Takeaways of G1\n\nThe longest answer won.\n\n## Goal\n\nMore x.\n\n## Findings\n\n"
    "1. More x is better.\n"
)
SYNTHESIS = {"files": {"{folder}takeaways.md": TAKEAWAYS}, "turn_file": False, "answer": "done"}


async def test_the_conclude_step_reruns_the_winner_and_reports_it(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    turns = {
        "Rerun each of these results records": VERIFIER,
        "write its takeaways": SYNTHESIS,
        "round 0": cands("xx", "xxx"),
        "round 1": cands("x", {"idea.md": "Parent: r0-a1-2\nlonger", "answer.txt": "xxxxx"}),
        "round 2": cands("x", "x"),
        "round 3": cands("x", "x"),
    }
    h, engine = world(tmp_path, db, turns, conclude=True)
    res = await engine.start(GOAL, "owner", agents=1, arch="tournament",
                             score_cmd="python3 score.py")  # fmt: skip
    assert isinstance(res, SwarmStarted)
    async with looping(h.loop):
        await wait(ended(db), "the tournament concluded", 180)
    s = swarm(db)
    assert (s.state, s.stop_reason) == ("done", "no better score in 2 rounds")
    [verifier] = [m for m in members(db) if m.role == "verifier"]
    asked = json.loads((h.tmp(verifier.code) / "turn-map.json").read_text())[0]["prompt"]
    assert "from `swarms/" in asked and "/candidates/r1-a1-2`" in asked
    assert "python3 -I _score.py" in asked
    [(_who, report)] = h.chan.sent
    assert "Tournament winner: r1-a1-2 by" in report
    assert "score 5; the verifier's rerun: reproduced (rerun 5)." in report
    folder = prompts.folder(s.slug)
    on_main = git(h.remotes["research"], "ls-tree", "-r", "--name-only", "main", folder).split()
    for name in ("rounds/round-0.json", "rounds/round-3.json",
                 "candidates/r1-a1-2/answer.txt", "candidates/r1-a1-2/score.py",
                 "results/headline-tournament.txt"):  # fmt: skip
        assert folder + name in on_main, name
    takeaways = git(h.remotes["research"], "show", f"main:{folder}takeaways.md")
    assert "## Tournament" in takeaways and "Winner: `r1-a1-2`" in takeaways
    assert "Lineage: `r0-a1-2` (3) → `r1-a1-2` (5)" in takeaways
    assert "The verifier's rerun: reproduced (rerun 5)." in takeaways
    assert takeaways.index("## Tournament") < takeaways.index("## Findings")
    await killall(h)


async def test_a_tournament_without_a_scoring_command_is_refused_with_an_example(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine = world(tmp_path, db, {})
    res = await engine.start(GOAL, "owner", arch="tournament")
    assert isinstance(res, SwarmRefused)
    assert res.reason.startswith("A tournament swarm needs a scoring command")
    assert 'arch=tournament score="python3 bench/score.py"' in res.reason
    bad = await engine.start(GOAL, "owner", arch="tournament", score_cmd="x", holdout=["../up"])
    assert isinstance(bad, SwarmRefused) and "isn't a held-out path" in bad.reason
    other = await engine.start(GOAL, "owner", arch="board", direction="min")
    assert other == SwarmRefused(
        "score=, direction=, holdout= and score_runs= are for arch=tournament."
    )
    assert members(db) == []
    await killall(h)


async def test_a_cap_stops_the_tournament_and_the_candidate_in_flight_stays_unscored(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine = world(tmp_path, db, {"round 0": cands("xx", "xxx")}, patience=5)
    res = await engine.start(GOAL, "owner", agents=1, arch="tournament",
                             score_cmd="python3 slow.py", tokens=10**7)  # fmt: skip
    assert isinstance(res, SwarmStarted)
    async with looping(h.loop):
        await wait(lambda: engine.scoring_now("G1"), "a candidate being scored", 90)
        swarms_store.add_usage(db, "G1", 10**7, 0.0)  # the token cap, reached mid-scoring
        await wait(ended(db), "the swarm stopped at its cap", 60)
        await wait(lambda: not engine.scoring_now("G1"), "the scoring stopped")
    assert swarm(db).stop_reason == "tokens"
    statuses = [c["status"] for c in state(db)["cands"].values()]
    assert "pending" in statuses  # killed in flight: unscored, never a made-up score
    assert len(scored(db)) == statuses.count("scored")
    [(_who, text)] = h.chan.sent
    assert text.startswith("G1 done (")
    await killall(h)
