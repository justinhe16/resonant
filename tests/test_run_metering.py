"""PER-387: a worker run's model (``start_run(model=…)``, ``--model``, ``claude.worker_models``)
and its live token count (runners/metering.py): counted per assistant response while the
session works, settled to each ``result``, summed over sessions, and added to its swarm."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_runner_claude import Harness, build

from resonant.config import WORKER_MODELS, ClaudeConfig
from resonant.runners.claude import Continued, Refused, Started
from resonant.runners.metering import USAGE_KEYS, Meter, Usage
from resonant.store import runs as runs_store
from resonant.store import swarms as swarms_store
from resonant.store.runs import Run
from resonant.tools.runs import START_RUN

FAKE_ASK = Path(__file__).parent.parent / "packages/resonant/src/resonant/e2e/fake_claude.py"

# tests/fakes/claude --usage-turns 3: responses of (100i, 10i, 1000i, 50i) for i = 1..3, and
# a result of their sum plus 5 input tokens the stream never showed
TURNS = [Usage(100 * i, 10 * i, 1000 * i, 50 * i) for i in (1, 2, 3)]
RESULT = Usage(605, 60, 6000, 300, 0.0123)  # the fake's result: usage and total_cost_usd


def totals(run: Run) -> tuple[int | None, ...]:
    return (run.tokens_in, run.tokens_out, run.tokens_cache_read, run.tokens_cache_write)


def seen(h: Harness) -> list[tuple[str, Usage, tuple[int | None, ...]]]:
    """Record each on_usage call: the run, the change, and the row as it stood then."""
    calls: list[tuple[str, Usage, tuple[int | None, ...]]] = []

    def hook(run: Run, delta: Usage) -> None:
        calls.append((run.code, delta, totals(h.run(run.code))))

    h.runner.on_usage = hook
    return calls


# --- the model ---------------------------------------------------------------------------


async def test_a_run_given_a_model_passes_it_and_one_without_passes_none(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h = build(tmp_path, db)
    res = await h.runner.start_run("proj", "fix the flaky test", "owner", model="sonnet")
    assert isinstance(res, Started)
    assert h.run(res.code).model == "sonnet"
    plain = await h.runner.start_run("proj", "fix the other test", "owner")
    assert isinstance(plain, Started)
    await h.drain()
    [call] = h.argv_log(res.code)
    argv = call["argv"]
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert argv.index("--model") > argv.index("--max-turns")
    [other] = h.argv_log(plain.code)
    assert "--model" not in other["argv"] and h.run(plain.code).model is None


async def test_an_unknown_model_is_refused_before_anything_is_made(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h = build(tmp_path, db)
    res = await h.runner.start_run("proj", "fix the flaky test", "owner", model="sonet")
    assert res == Refused("'sonet' isn't a model runs can use here. Pick one of: sonnet, opus.")
    assert runs_store.recent(db) == []


async def test_the_allow_list_is_the_runners(tmp_path: Path, db: sqlite3.Connection) -> None:
    h = build(tmp_path, db, worker_models=["haiku"])
    assert isinstance(await h.runner.start_run("proj", "x", "owner", model="opus"), Refused)
    res = await h.runner.start_run("proj", "x", "owner", model="haiku")
    assert isinstance(res, Started)
    await h.drain()
    argv = h.argv_log(res.code)[0]["argv"]
    assert argv[argv.index("--model") + 1] == "haiku"


def test_worker_models_config() -> None:
    assert ClaudeConfig().worker_models == list(WORKER_MODELS) == ["sonnet", "opus"]
    assert ClaudeConfig(worker_models=["claude-sonnet-4-5", "sonnet[1m]"]).worker_models
    for bad in ([], ["--dangerous"], ["two words"], [""]):
        with pytest.raises(ValidationError):
            ClaudeConfig(worker_models=bad)


def test_model_is_not_on_the_start_run_tool() -> None:
    assert "model" not in START_RUN.args_schema["properties"]


# --- live metering -------------------------------------------------------------------------


async def test_a_session_counts_as_it_works_and_ends_on_the_results_totals(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h = build(tmp_path, db, extra=["--usage-turns", "3"])
    calls = seen(h)
    code = await h.start()
    await h.drain()
    # one write per response (the repeated block of the first counts once), then the result
    assert [c[0] for c in calls] == [code] * 4
    assert [c[1] for c in calls] == [*TURNS, Usage(5, 0, 0, 0, 0.0123)]
    rising = [c[2] for c in calls]
    assert rising == [(100, 10, 1000, 50), (300, 30, 3000, 150), (600, 60, 6000, 300),
                      (605, 60, 6000, 300)]  # fmt: skip
    run = h.run(code)
    assert run.status == "ready"
    assert totals(run) == (605, 60, 6000, 300) and run.cost_usd == 0.0123  # the result's, exactly


async def test_a_resumed_session_adds_to_the_totals(tmp_path: Path, db: sqlite3.Connection) -> None:
    h = build(tmp_path, db, scenario="hang_then_ok", max_session_s=1, extra=["--usage-turns", "3"])
    code = await h.start()
    await h.drain()
    before = h.run(code)
    assert before.status == "failed" and before.failure is not None
    # it died before its result: what was counted stays, a lower bound
    assert totals(before) == (600, 60, 6000, 300) and before.cost_usd is None
    h.runner.max_session_s = 60
    assert isinstance(await h.runner.continue_run(code), Continued)
    await h.drain()
    after = h.run(code)
    assert after.status == "ready" and after.sessions == before.sessions + 1
    assert "--resume" in h.argv_log(code)[-1]["argv"]
    assert totals(after) == (1205, 120, 12000, 600)  # the first's count plus the second's result
    assert after.cost_usd == 0.0123


async def test_a_swarm_members_usage_reaches_the_swarm(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h = build(tmp_path, db, extra=["--usage-turns", "3"])
    swarm = swarms_store.create(db, principal="owner", goal="find the fastest parser",
                                arch="board", max_agents=4, slug="fastest-parser")  # fmt: skip
    other = swarms_store.create(db, principal="owner", goal="another", arch="board",
                                max_agents=2, slug="another")  # fmt: skip
    calls = seen(h)
    member = await h.start(ask="explore parsers")
    runs_store.update(db, member, swarm_id=swarm.code, role="explorer")
    loner = await h.start(ask="fix the flaky test")
    await h.drain()
    now = swarms_store.get(db, swarm.code)
    assert now is not None
    assert now.tokens_used == RESULT.tokens == 6965 and now.usd_used == pytest.approx(0.0123)
    # a run outside a swarm counts for itself only
    untouched = swarms_store.get(db, other.code)
    assert untouched is not None and (untouched.tokens_used, untouched.usd_used) == (0, 0)
    assert totals(h.run(loner)) == totals(h.run(member)) == (605, 60, 6000, 300)
    assert {c[0] for c in calls} == {member, loner}


async def test_a_run_outside_a_swarm_is_as_before(tmp_path: Path, db: sqlite3.Connection) -> None:
    # the fixed usage of the fake's result and no usage in the stream: the old totals
    h = build(tmp_path, db)
    code = await h.start()
    await h.drain()
    run = h.run(code)
    assert (run.tokens_in, run.tokens_out, run.cost_usd) == (11, 7, 0.0123)
    assert (run.tokens_cache_read, run.tokens_cache_write) == (0, 0)
    assert "--model" not in h.argv_log(code)[0]["argv"] and run.swarm_id is None


async def test_a_failing_hook_does_not_stop_the_run(tmp_path: Path, db: sqlite3.Connection) -> None:
    h = build(tmp_path, db, extra=["--usage-turns", "2"])

    def hook(_run: Run, _delta: Usage) -> None:
        raise RuntimeError("boom")

    h.runner.on_usage = hook
    code = await h.start()
    await h.drain()
    assert h.run(code).status == "ready" and h.run(code).tokens_in == 305


# --- the meter -----------------------------------------------------------------------------


def _assistant(mid: str | None, **usage: int) -> dict[str, Any]:
    message: dict[str, Any] = {"content": [], "usage": usage}
    if mid is not None:
        message["id"] = mid
    return {"type": "assistant", "message": message}


def test_meter_counts_each_response_once_and_settles_to_results() -> None:
    m = Meter(Usage(1, 1, 1, 1, 0.5), priced=True)
    assert m.feed(_assistant("a", input_tokens=10, output_tokens=2)) == Usage(10, 2)
    assert m.feed(_assistant("a", input_tokens=10, output_tokens=2)) is None  # a second block
    assert m.feed(_assistant("a", input_tokens=10, output_tokens=3)) == Usage(0, 1)  # updated
    assert m.feed(_assistant(None, cache_read_input_tokens=7)) == Usage(0, 0, 7)
    assert m.feed(_assistant(None, cache_read_input_tokens=7)) == Usage(0, 0, 7)  # no id: each
    assert m.total == Usage(11, 4, 15, 1, 0.5)
    # a result is the authority for its turn: it replaces the turn's live count
    result = {
        "type": "result",
        "total_cost_usd": 0.25,
        "usage": {"input_tokens": 9, "output_tokens": 30, "cache_read_input_tokens": 14},
    }
    assert m.feed(result) == Usage(-1, 27, 0, 0, 0.25)
    assert m.total == Usage(10, 31, 15, 1, 0.75)
    # the next turn's result adds its own turn (a result's usage is its turn's, not a total)
    assert m.feed(_assistant("b", output_tokens=5)) == Usage(0, 5)
    zeroed = {"type": "result", "is_error": True, "subtype": "error_during_execution",
              "usage": {"input_tokens": 0, "output_tokens": 0}}  # fmt: skip
    assert m.feed(zeroed) is None  # an error result never lowers the turn's live count
    assert m.feed(_assistant("c", input_tokens=3)) == Usage(3)
    assert m.feed({"type": "result", "subtype": "error_during_execution"}) is None  # kept
    assert m.feed({"type": "result", "usage": {"input_tokens": 4}}) == Usage(4)  # adds, no loss
    assert m.session == Usage(16, 35, 14, 0, 0.25)
    assert m.columns() == {"tokens_in": 17, "tokens_out": 36, "tokens_cache_read": 15,
                           "tokens_cache_write": 1, "cost_usd": 0.75}  # fmt: skip
    # the cost is the process's running total: the last one reported
    assert m.feed({"type": "result", "total_cost_usd": 0.4}) == Usage(usd=0.4 - 0.25)


def test_meter_ignores_what_carries_no_usage() -> None:
    m = Meter()
    msgs: list[dict[str, Any]] = [
        {"type": "system", "subtype": "init"},
        {"type": "user", "message": {"usage": {"input_tokens": 3}}},
        {"type": "assistant", "message": "odd"},
        {"type": "assistant", "message": {"content": []}},
        _assistant("x", input_tokens=-4, output_tokens=True),  # nonsense counts as 0
    ]
    for msg in msgs:
        assert m.feed(msg) is None
    assert m.columns()["cost_usd"] is None  # no cost known: none written


def test_usage_of_a_run_and_its_token_sum(db: sqlite3.Connection) -> None:
    run = runs_store.create(db, repo="", ask="x", principal="owner", session_id="s",
                            max_seconds=60)  # fmt: skip
    assert Usage.of_run(run) == Usage() and Meter.for_run(run).columns()["cost_usd"] is None
    runs_store.update(db, run.code, tokens_out=4, tokens_cache_read=5, cost_usd=0.5)
    again = runs_store.get(db, run.code)
    assert again is not None and Usage.of_run(again) == Usage(0, 4, 5, 0, 0.5)
    assert Meter.for_run(again).columns() == {"tokens_in": 0, "tokens_out": 4,
                                              "tokens_cache_read": 5, "tokens_cache_write": 0,
                                              "cost_usd": 0.5}  # fmt: skip
    assert Usage(1, 2, 3, 4).tokens == 10
    assert USAGE_KEYS[2:] == ("cache_read_input_tokens", "cache_creation_input_tokens")


# --- the e2e fake's per-turn usage ----------------------------------------------------------


def test_the_e2e_fake_reports_each_turns_usage_and_running_totals(tmp_path: Path) -> None:
    script = tmp_path / "plan.json"
    script.write_text(json.dumps({"answer": "ok", "turn_usage": [
        {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 100},
        {"input_tokens": 20, "output_tokens": 2, "cache_creation_input_tokens": 7},
    ]}))  # fmt: skip
    turn = json.dumps({"type": "user", "message": {"role": "user", "content": "go"}})
    done = subprocess.run(
        [sys.executable, "-I", str(FAKE_ASK), "--script", str(script), "--input-format",
         "stream-json", "--session-id", "s1"],
        input=f"{turn}\n{turn}\n", capture_output=True, text=True, timeout=30, check=True,
    )  # fmt: skip
    msgs = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    meter, rising = Meter(), list[int]()
    for msg in msgs:
        if meter.feed(msg) is not None:
            rising.append(meter.total.tokens)
    results = [m for m in msgs if m["type"] == "result"]
    assert [r["usage"]["input_tokens"] for r in results] == [30, 30]  # each its own turn's
    assert rising == [111, 140, 251, 280]  # each response counted as it came; results agree
    summed = [sum(r["usage"].get(k, 0) for r in results) for k in USAGE_KEYS]
    assert meter.total == Usage(*summed)  # the session: the sum of its turns' results
