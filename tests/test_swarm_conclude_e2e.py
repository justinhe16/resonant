"""PER-394 end to end on the real ``ClaudeRunner``, loop and swarm engine, with the fake
``claude`` CLI (``tests/fakes/claude``, ``--turn-map``) as the lead, the explorer, the
verifier and the synthesis, and a local bare repo standing in for the research repo: a full
conclude to ``main``, an infra change that becomes a PR (the fake ``gh``), a push the checks
block, a cancelled swarm, and a reserve that runs out."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, cast

from test_runner_claude import GIT, GIT_ENV, Harness, build, git, killall
from test_swarm_engine import FakePlanner, attach, ended, looping, members, swarm, wait

from resonant.config import SwarmConfig
from resonant.gateway.channel import Channel
from resonant.loop import SlotPool
from resonant.store import swarms as swarms_store
from resonant.store.db import kv_set
from resonant.swarm import prompts
from resonant.swarm.conclude import Concluder
from resonant.swarm.engine import SwarmEngine, SwarmStarted

HEADER = (
    "# Swarm index\n\nRow format: see AGENTS.md.\n\n| date | slug | goal | arch | status | link |\n"
    "|------|------|------|------|--------|------|\n"
    "| 2026-12-01 | older | an older swarm | board | done "
    "| [2026-12-01-older](2026-12-01-older/) |\n"
)
GOAL = "find the fastest cache"


def seed_research(h: Harness) -> None:
    """The research repo's layout (PER-389) on ``main``: AGENTS.md, swarms/INDEX.md, infra/."""
    work = h.root / "seed-layout"
    subprocess.run(
        [GIT, "clone", "-q", str(h.remotes["research"]), str(work)], env=GIT_ENV, check=True
    )
    (work / "AGENTS.md").write_text("# Rules for swarm agents\n")
    (work / "swarms").mkdir()
    (work / "swarms" / "INDEX.md").write_text(HEADER)
    (work / "infra" / "results").mkdir(parents=True)
    (work / "infra" / "results" / "schema.json").write_text("{}\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "layout")
    git(work, "push", "-q", "origin", "HEAD:main")


def record(rid: str, value: float, claim: str) -> str:
    return json.dumps(
        {
            "id": rid,
            "swarm": "x",
            "agent": "R2",
            "claim": claim,
            "command": f"python3 bench.py --case {rid}",
            "cwd": "swarms/x/experiments/bench",
            "inputs": [],
            "metric": {"name": "p50_ms", "value": value},
            "seed": 0,
            "started_at": "2027-01-01T00:00:00Z",
            "duration_s": 5.0,
            "status": "ok",
            "artifacts": [],
        }
    )


def plan(n: int, *objectives: str) -> str:
    return json.dumps(
        {
            "round": n,
            "assignments": [
                {"objective": o, "boundaries": "only this", "output": "notes", "budget_minutes": 20}
                for o in objectives
            ],
        }
    )


DONE = json.dumps({"round": 2, "done": True, "reason": "settled"})
LEAD = {
    "Before I accept it": {"files": {"{plan}": DONE}, "turn_file": False},
    "you are its lead": {"files": {"{plan}": plan(1, "alpha")}, "turn_file": False},
    "lead, round 2.": {"files": {"{plan}": DONE}, "turn_file": False},
}
EXPLORER_FILES = {
    "{folder}notes.md": "# Notes\n\nLRU wins on reads.\n",
    "{folder}experiments/bench/bench.py": "print('metric=1')\n",
    "{folder}results/lru.json": record("lru", 4.0, "LRU p50 is 4 ms"),
    "{folder}results/fifo.json": record("fifo", 7.0, "FIFO p50 is 7 ms"),
    "{folder}results/arc.json": record("arc", 3.0, "ARC p50 is 3 ms"),
    "{folder}results/headline.txt": "lru\nfifo\narc\n",
}
EXPLORER = {
    "board": [["post", "--kind", "result", "LRU wins on reads"]],
    "files": EXPLORER_FILES,
    "turn_file": False,
    "answer": "LRU is fastest on reads.",
}
VERIFIER = {
    "files": {
        "{folder}verification.json": json.dumps(
            {
                "results": [
                    {"id": "lru", "observed": 4.0, "exit_code": 0, "not_checkable": None},
                    {"id": "fifo", "observed": 9.5, "exit_code": 0, "not_checkable": None},
                    {
                        "id": "arc",
                        "observed": None,
                        "exit_code": None,
                        "not_checkable": "needs a GPU",
                    },
                ]
            }
        )
    },
    "turn_file": False,
    "answer": "Reran 2.",
}
TAKEAWAYS = (
    "# Takeaways of G1\n\nLRU is the fastest cache here; FIFO's number didn't hold up.\n\n"
    "## Goal\n\nFind the fastest cache.\n\n## What was tried\n\n- LRU, FIFO, ARC.\n\n"
    "## Findings\n\n1. [verified] LRU p50 is 4 ms (`lru`)\n"
    "2. [verified] FIFO p50 is 7 ms (`fifo`)\n3. ARC may be faster (`arc`)\n"
    "4. [verified] Caches help, from a paper\n\n## Dead ends\n\n- None.\n"
)
SYNTHESIS = {
    "files": {"{folder}takeaways.md": TAKEAWAYS},
    "turn_file": False,
    "answer": "LRU is fastest.",
}
ARTIFACTS = {
    "files": {
        "{folder}artifacts.json": json.dumps(
            {
                "takeaways": "https://claude.ai/artifact/take1",
                "board": "https://claude.ai/artifact/brd2",
                "skipped": None,
            }
        )
    },
    "turn_file": False,
    "answer": "Made both.",
}


def turns(explorer: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    # the most specific keys first: the first one found in the turn's message wins
    return {
        "two artifacts": ARTIFACTS,
        "Rerun each of these results records": VERIFIER,
        "write its takeaways": SYNTHESIS,
        **extra,
        **LEAD,
        "Objective:": explorer or EXPLORER,
    }


def world(
    tmp_path: Path, db: sqlite3.Connection, turn_map: dict[str, Any], **cfg: Any
) -> tuple[Harness, SwarmEngine]:
    extra = ["--no-pr", "--turn-map", json.dumps(turn_map)]
    h = build(tmp_path, db, repos=("research",), extra=extra, max_runs=5)
    h.loop.slots = SlotPool(7, 1)
    seed_research(h)
    h.api.add_repo("own/research")  # the verifier's and synthesis's read-only tokens
    kv_set(db, "swarm_allowed", True)
    cfg.setdefault("default_arch", "lead")
    config = SwarmConfig(enabled=True, repo="research", tick_s=0.2, **cfg)
    engine = SwarmEngine(
        db,
        cfg=config,
        runner=lambda: h.runner,
        channel=cast(Channel, h.chan),
        planner=FakePlanner(),
        create_task=h.loop.create_task,
        cancel_task=h.loop.cancel,
        wake_task=h.loop.wake,
        concluder=Concluder(db, cfg=config, runner=lambda: h.runner),
    )
    h.runner.artifact_tools = tuple(config.artifact_tools)
    attach(h, engine, h.loop)
    return h, engine


async def start(engine: SwarmEngine, **kw: Any) -> str:
    res = await engine.start(GOAL, "owner", agents=2, arch="lead", **kw)
    assert isinstance(res, SwarmStarted), res
    return res.code


def on_main(h: Harness, path: str) -> str:
    return git(h.remotes["research"], "show", f"main:{path}")


def main_files(h: Harness, folder: str) -> list[str]:
    out = git(h.remotes["research"], "ls-tree", "-r", "--name-only", "main", folder)
    return [p.removeprefix(folder) for p in out.split()]


def role(db: sqlite3.Connection, name: str) -> list[Any]:
    return [m for m in members(db) if m.role == name]


async def test_a_finished_swarm_is_verified_synthesized_published_and_reported(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h, engine = world(
        tmp_path,
        db,
        turns(
            EXPLORER | {"files": {**EXPLORER_FILES, "infra/results/helper.py": "print('shared')\n"}}
        ),
    )
    await start(engine)
    other = swarms_store.create(
        db, principal="owner", goal="other", arch="board", max_agents=1, slug="2027-01-01-other"
    )
    swarms_store.add_post(db, other.code, "R99", "result", "a post of another swarm")
    async with looping(h.loop):
        await wait(ended(db), "the swarm concluded", 120)
    s = swarm(db)
    assert (s.state, s.stop_reason) == ("done", "the lead finished: settled")
    folder = prompts.folder(s.slug)
    [verifier], [synthesis] = role(db, "verifier"), role(db, "synthesis")
    assert verifier.model == synthesis.model == "opus"

    # the swarm's folder on main, with every file; the infra change only on its PR
    got = main_files(h, folder)
    for name in (
        "README.md",
        "takeaways.md",
        "board.md",
        "index.html",
        "verification.json",
        "notes.md",
        "experiments/bench/bench.py",
        "results/lru.json",
    ):
        assert name in got, (name, got)
    assert "infra/results/helper.py" not in git(
        h.remotes["research"], "ls-tree", "-r", "--name-only", "main"
    )
    infra = git(h.remotes["research"], "show", "swarm/G1/infra:infra/results/helper.py")
    assert infra == "print('shared')"
    [pr] = [p for p in h.prs() if p["title"] == "G1: infra changes"]
    assert pr["headRefName"] == "swarm/G1/infra" and pr["baseRefName"] == "main"

    # INDEX.md gained exactly one line, in its documented format
    index = on_main(h, "swarms/INDEX.md")
    assert index.startswith(HEADER.rstrip("\n"))
    [row] = index.removeprefix(HEADER.rstrip("\n")).strip().splitlines()
    link = f"[{s.slug}]({s.slug}/)"
    assert row == f"| {s.slug[:10]} | {s.slug[11:]} | {GOAL} | lead | done | {link} |"

    # verification from the rerun; the tags in takeaways.md agree with it
    ver = json.loads(on_main(h, f"{folder}verification.json"))
    by_id = {c["id"]: c for c in ver["claims"]}
    assert {i: c["status"] for i, c in by_id.items()} == {
        "lru": "verified",
        "fifo": "failed_to_reproduce",
        "arc": "not_checkable",
    }
    assert (by_id["fifo"]["claimed"], by_id["fifo"]["observed"]) == (7.0, 9.5)
    takeaways = on_main(h, f"{folder}takeaways.md")
    assert "1. [verified] LRU p50 is 4 ms (`lru`)" in takeaways
    assert "2. [failed to reproduce] FIFO p50 is 7 ms (`fifo`)" in takeaways
    assert "3. [not checkable] ARC may be faster (`arc`)" in takeaways
    assert "4. [from reading only] Caches help, from a paper" in takeaways
    assert "(record `fifo`: p50_ms claimed 7, rerun 9.5)" in takeaways

    # the verifier never saw a claimed value or the explorer's words
    [vturn] = [c["prompt"] for c in h.argv_log(verifier.code)]
    assert "bench.py --case fifo" in vturn and "7 ms" not in vturn and "LRU wins" not in vturn

    # board.md: every post of G1, none of another swarm's
    board = on_main(h, f"{folder}board.md")
    assert "LRU wins on reads" in board and "another swarm" not in board
    assert board.count("\n## #") == len(swarms_store.posts(db, "G1"))
    page = on_main(h, f"{folder}index.html")
    assert "<script" not in page and "Takeaways</label>" in page and "LRU wins on reads" in page
    readme = on_main(h, f"{folder}README.md")
    assert "## Goal" in readme and "## Members" in readme and "| R2 | explorer | sonnet |" in readme

    # the synthesis had the owner's setup with only its files and the artifact tools
    sargv = h.argv_log(synthesis.code)[0]["argv"]
    assert sargv[sargv.index("--permission-mode") + 1] == "dontAsk"
    assert sargv[sargv.index("--allowedTools") + 1] == "Read(./**),Write(./**),Edit(./**),Artifact"
    assert "Bash" in sargv[sargv.index("--disallowedTools") + 1]
    vargv = h.argv_log(verifier.code)[0]["argv"]
    assert vargv[vargv.index("--permission-mode") + 1] == "bypassPermissions"
    assert "--strict-mcp-config" in vargv  # thin guard

    # one text: the report
    [(who, text)] = h.chan.sent
    assert who == "owner"
    lines = text.split("\n")
    assert lines[0].startswith("G1 done (the lead finished: settled): 2 agents, ")
    assert lines[1:5] == [
        "Takeaways:",
        "1. [verified] LRU p50 is 4 ms (`lru`)",
        "2. [failed to reproduce] FIFO p50 is 7 ms (`fifo`)",
        "3. [not checkable] ARC may be faster (`arc`)",
    ]
    assert f"Repo: https://github.com/own/research/tree/main/{folder}" in lines
    assert f"Page: https://github.com/own/research/blob/main/{folder}index.html" in lines
    assert f"Infra PR: {pr['url']}" in lines
    assert (
        "Artifacts: takeaways https://claude.ai/artifact/take1, board "
        "https://claude.ai/artifact/brd2"
    ) in lines
    await killall(h)


async def test_a_secret_in_the_swarms_files_blocks_the_push_and_is_named(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    leak = EXPLORER | {"files": {**EXPLORER_FILES, "{folder}env.txt": "GH=ghp_" + "a" * 36}}
    h, engine = world(tmp_path, db, turns(leak))
    before = git(h.remotes["research"], "rev-parse", "main")
    await start(engine)
    async with looping(h.loop):
        await wait(ended(db), "the swarm concluded", 120)
    assert git(h.remotes["research"], "rev-parse", "main") == before  # nothing pushed
    [(_who, text)] = h.chan.sent
    folder = prompts.folder(swarm(db).slug)
    assert f"Not published to main: {folder}env.txt holds a secret." in text
    assert "Repo:" not in text and "Artifacts skipped: nothing was published." in text
    await killall(h)


async def test_a_cancelled_swarm_still_publishes_what_exists_and_says_so(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    hang = {
        "files": {"{folder}notes.md": "# Notes\n\nhalf done\n"},
        "turn_file": False,
        "board": [["post", "--kind", "exploring", "alpha"]],
        "then_hang": True,
    }
    h, engine = world(tmp_path, db, turns(hang))
    await start(engine)
    async with looping(h.loop):
        await wait(lambda: any(m.role == "explorer" for m in members(db)), "an explorer")
        [explorer] = role(db, "explorer")
        branch = f"swarm/G1/{explorer.code}"
        await wait(lambda: branch in h.branches("research"), "its push", 60)
        assert (await engine.cancel("G1", by="owner")).startswith("Cancelled G1: stopped ")
        await wait(lambda: len(h.chan.sent) == 1, "the report", 60)
    s = swarm(db)
    assert s.state == "cancelled" and not role(db, "verifier") and not role(db, "synthesis")
    folder = prompts.folder(s.slug)
    assert "notes.md" in main_files(h, folder) and "takeaways.md" in main_files(h, folder)
    ver = json.loads(on_main(h, f"{folder}verification.json"))
    assert ver["skipped"] == "the swarm was cancelled" and ver["claims"] == []
    takeaways = on_main(h, f"{folder}takeaways.md")
    assert "No synthesis was written: the swarm was cancelled" in takeaways
    assert "No results records were written." in takeaways
    assert "alpha" in on_main(h, f"{folder}board.md")
    assert on_main(h, "swarms/INDEX.md").rstrip().endswith(f"| stopped | [{s.slug}]({s.slug}/) |")
    [(_who, text)] = h.chan.sent
    assert text.startswith("G1 stopped (it was cancelled): 2 agents, ")
    assert "Verification was skipped: the swarm was cancelled." in text
    assert "Artifacts skipped: the swarm was cancelled." in text
    assert f"Repo: https://github.com/own/research/tree/main/{folder}" in text
    await killall(h)


async def test_when_the_reserve_runs_out_the_code_steps_still_complete(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    slow = VERIFIER | {"sleep": 30}
    h, engine = world(
        tmp_path, db, turns(**{"Rerun each of these results records": slow}), artifact_tools=[]
    )
    await start(engine, tokens=10_000)
    async with looping(h.loop):
        await wait(
            lambda: any(m.status == "running" for m in role(db, "verifier")),
            "the verifier at work",
            120,
        )
        swarms_store.add_usage(db, "G1", 20_000, 0.0)  # past the token cap mid-verification
        await wait(ended(db), "the swarm concluded", 60)
    s = swarm(db)
    assert s.state == "done" and not role(db, "synthesis")
    [verifier] = role(db, "verifier")
    assert verifier.status == "cancelled"
    folder = prompts.folder(s.slug)
    assert {"takeaways.md", "board.md", "index.html", "verification.json", "README.md"} <= set(
        main_files(h, folder)
    )
    ver = json.loads(on_main(h, f"{folder}verification.json"))
    assert ver["skipped"] == "the reserve ran out before the verifier finished"
    assert {c["status"] for c in ver["claims"]} == {"not_checkable"}
    [(_who, text)] = h.chan.sent
    assert "The reserve ran out, so the rest of the conclude step was code only." in text
    assert "Artifacts skipped: the artifacts connector isn't set up (swarm.artifact_tools)." in text
    assert f"Repo: https://github.com/own/research/tree/main/{folder}" in text
    await killall(h)
