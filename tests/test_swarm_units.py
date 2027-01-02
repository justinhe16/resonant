"""PER-390, the pure parts of research swarms: ``/swarm``'s arguments, the caps as typed, the
config's defaults and ceilings, each cap, member slot accounting, the members' autonomy
rules, the independent architecture and the planner's answer."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from resonant.config import SwarmConfig
from resonant.router.commands import (
    BY_NAME,
    UsageError,
    cancel_args,
    runs_args,
    swarm_args_of,
)
from resonant.store import runs as runs_store
from resonant.store import swarms as swarms_store
from resonant.swarm import archs, args, autonomy, caps, prompts
from resonant.swarm.archs import SwarmView
from resonant.swarm.archs.independent import ARCH as INDEPENDENT
from resonant.swarm.planner import fallback_angles, parse_angles
from resonant.tools.swarms import START_SWARM

NOW = datetime(2027, 1, 1, 22, 30, tzinfo=UTC)
LA = ZoneInfo("America/Los_Angeles")


# --- /swarm ---------------------------------------------------------------------------------


def test_swarm_command_takes_options_anywhere_and_the_rest_is_the_goal() -> None:
    assert swarm_args_of("compare three approaches to X agents=3 for=30m") == {
        "goal": "compare three approaches to X",
        "agents": 3,
        "for_minutes": 30,
    }
    assert swarm_args_of("arch=independent explore Y until=08:00 tokens=400M usd=$12.5") == {
        "goal": "explore Y",
        "arch": "independent",
        "until": "08:00",
        "tokens": 400_000_000,
        "usd": 12.5,
    }
    # a ceiling is the tool's to say, in words: the parser takes any count
    assert swarm_args_of("explore Y agents=25")["agents"] == 25
    assert BY_NAME["/swarm"].tool == "start_swarm"


@pytest.mark.parametrize(
    "text",
    ["", "agents=3", "goal agents=zero", "goal for=soon", "goal tokens=lots", "goal usd=-1",
     "goal arch=hive", "goal for=1h for=2h", "goal agents=0"],
)  # fmt: skip
def test_swarm_command_refuses_bad_options(text: str) -> None:
    with pytest.raises(UsageError):
        swarm_args_of(text)


def test_runs_and_cancel_take_a_swarm_code() -> None:
    assert runs_args("g3") == {"code": "G3"}
    assert cancel_args(" G12 ") == {"code": "G12"}
    assert cancel_args("R4") == {"code": "R4"}
    with pytest.raises(UsageError):
        cancel_args("X3")


# --- the caps as typed ----------------------------------------------------------------------


def test_durations_tokens_and_dollars() -> None:
    assert [args.minutes(t) for t in ("30m", "4h", "1h30m", "2d", "45", "90min")] == [
        30, 240, 90, 2880, 45, 90,
    ]  # fmt: skip
    assert [args.tokens(t) for t in ("400M", "2.5B", "800k", "1_000", "12")] == [
        400_000_000, 2_500_000_000, 800_000, 1000, 12,
    ]  # fmt: skip
    assert args.usd("$10") == 10.0
    for bad in ("0m", "8d", "soon"):
        with pytest.raises(ValueError):
            args.minutes(bad)
    with pytest.raises(ValueError):
        args.usd("0")
    assert args.fmt_tokens(400_000_000) == "400M" and args.fmt_tokens(1_500_000) == "1.5M"
    assert args.fmt_minutes(90) == "1h30m" and args.fmt_minutes(240) == "4h"


def test_until_earlier_than_now_means_tomorrow() -> None:
    # 22:30 UTC is 14:30 in Los Angeles: 08:00 there is tomorrow morning, 16:00 is today
    assert args.until("08:00", NOW, LA) == datetime(2027, 1, 2, 16, 0, tzinfo=UTC)
    assert args.until("4pm", NOW, LA) == datetime(2027, 1, 2, 0, 0, tzinfo=UTC)
    assert args.until("8am", NOW, LA) == datetime(2027, 1, 2, 16, 0, tzinfo=UTC)
    assert args.until("2027-01-03T09:00", NOW, LA) == datetime(2027, 1, 3, 17, 0, tzinfo=UTC)
    for bad in ("25:00", "2026-01-01T00:00", "tea time"):
        with pytest.raises(ValueError):
            args.until(bad, NOW, LA)


# --- defaults and ceilings ------------------------------------------------------------------


def test_config_defaults_and_the_hard_ceiling() -> None:
    cfg = SwarmConfig()
    assert (cfg.enabled, cfg.default_arch, cfg.default_agents, cfg.default_minutes) == (
        False, "lead", 4, 240,
    )  # fmt: skip
    assert (cfg.default_tokens, cfg.default_usd, cfg.max_agents, cfg.max_slots) == (
        400_000_000, 10.0, 20, 20,
    )  # fmt: skip
    assert cfg.guard == "thin" and cfg.repo == "research"
    with pytest.raises(ValidationError):
        SwarmConfig(max_agents=21)
    with pytest.raises(ValidationError):
        SwarmConfig(max_agents=3, default_agents=4)
    with pytest.raises(ValidationError):
        SwarmConfig.model_validate({"guard": "off"})
    with pytest.raises(ValidationError):
        SwarmConfig(api_key_secret="bad name; rm -rf")


def test_the_tool_schema_leaves_the_agent_ceiling_to_the_words() -> None:
    props = START_SWARM.args_schema["properties"]
    assert props["agents"]["maximum"] > 20  # agents=25 reaches the engine, which says why
    assert set(props) == {"goal", "arch", "agents", "for_minutes", "until", "tokens", "usd",
                          "score_cmd", "direction", "holdout", "score_runs",
                          "report"}  # fmt: skip


def test_every_architecture_is_available() -> None:
    assert archs.get("independent") is INDEPENDENT
    assert archs.get("lead") is not None and archs.get("board") is not None  # PER-392
    assert archs.get("tournament") is not None  # PER-395
    assert archs.get("debate") is None
    assert archs.resolve("lead", asked=False) == ("lead", None)
    assert archs.resolve("tournament", asked=False) == ("tournament", None)
    assert archs.resolve("debate", asked=False) == (
        "independent", "debate isn't available yet, so independent",
    )  # fmt: skip


# --- each cap ------------------------------------------------------------------------------


def _swarm(db: sqlite3.Connection, **kw: object) -> swarms_store.Swarm:
    return swarms_store.create(db, principal="owner", goal="g", arch="independent",
                               max_agents=3, slug="s", **kw)  # type: ignore[arg-type]  # fmt: skip


def test_each_cap_and_the_first_one_names_the_stop(db: sqlite3.Connection) -> None:
    s = _swarm(db, max_seconds=600, stop_at=NOW + timedelta(hours=1), max_tokens=1000,
               max_usd=2.0)  # fmt: skip
    assert caps.hit(s, caps.Spent(10, 10, 0.1), NOW) is None
    assert caps.hit(s, caps.Spent(600, 10, 0.1), NOW) == "time"
    assert caps.hit(s, caps.Spent(10, 10, 0.1), NOW + timedelta(hours=1)) == "until"
    assert caps.hit(s, caps.Spent(10, 1000, 0.1), NOW) == "tokens"
    assert caps.hit(s, caps.Spent(10, 10, 2.0), NOW) == "usd"
    assert caps.hit(s, caps.Spent(600, 1000, 2.0), NOW) == "time"  # the first, in order
    assert caps.remaining_s(s, caps.Spent(100, 0, 0), NOW) == 500
    assert caps.remaining_s(s, caps.Spent(0, 0, 0), NOW + timedelta(minutes=55)) == 300
    assert caps.remaining_s(_swarm(db), caps.Spent(0, 0, 0), NOW) is None


def test_spent_is_the_larger_of_the_swarm_and_its_members(db: sqlite3.Connection) -> None:
    s = _swarm(db, max_tokens=10_000)
    run = runs_store.create(db, repo="research", ask="a", principal="owner", session_id="x",
                            max_seconds=60, swarm_id=s.code, role="explorer")  # fmt: skip
    runs_store.update(db, run.code, tokens_in=100, tokens_out=50, tokens_cache_read=1000,
                      tokens_cache_write=10, cost_usd=0.5)  # fmt: skip
    swarms_store.add_usage(db, s.code, 700, 0.1)  # a metering write was lost on the way
    s = swarms_store.get(db, s.code)
    assert s is not None
    used = caps.spent(s, swarms_store.members(db, s.code), extra_seconds=5)
    assert (used.tokens, used.usd, used.seconds) == (1160, 0.5, 5)


# --- slots ---------------------------------------------------------------------------------


def test_member_slots_always_leave_two_for_runs() -> None:
    assert caps.member_slots(20, 4) == 2  # 5 Claude slots, 1 on-call: 4 runs, 2 for members
    assert caps.member_slots(3, 20) == 3
    assert caps.member_slots(20, 2) == 0


def test_admission_counts_members_and_shares_fairly() -> None:
    assert caps.admit("G1", {}, set(), 2)
    assert not caps.admit("G1", {"G1": 2}, set(), 2)
    # alone, a swarm may take every member slot
    assert caps.admit("G1", {"G1": 3}, {"G1"}, 4)
    # a second swarm waits: the first is held to its share, the second gets in
    assert not caps.admit("G1", {"G1": 2}, {"G1", "G2"}, 4)
    assert caps.admit("G2", {"G1": 2}, {"G1", "G2"}, 4)
    assert not caps.admit("G2", {"G1": 2, "G2": 2}, {"G1", "G2"}, 4)


# --- autonomy ------------------------------------------------------------------------------


def test_the_allow_list() -> None:
    assert autonomy.allowed("web", "read")
    assert autonomy.allowed("research", "push")
    assert autonomy.allowed("swarm-key", "call")
    assert not autonomy.allowed("web", "read", irreversible=True)
    assert not autonomy.allowed("prod", "deploy")
    assert not autonomy.allowed("email", "send")
    assert "Never ask the owner anything" in prompts.SWARM_PROMPT
    assert "never ask the owner" in autonomy.ASK_REPLY


# --- the independent architecture ----------------------------------------------------------


def _member(db: sqlite3.Connection, s: swarms_store.Swarm, status: str, failure: str | None = None):
    run = runs_store.create(db, repo="research", ask="a", principal="owner", session_id="x",
                            max_seconds=60, swarm_id=s.code, role="explorer")  # fmt: skip
    if status != "queued":
        runs_store.finish(db, run.code, status, failure=failure)  # type: ignore[arg-type]
    got = runs_store.get(db, run.code)
    assert got is not None
    return got


def test_independent_plans_one_explorer_per_angle(db: sqlite3.Connection) -> None:
    s = _swarm(db)
    view = SwarmView(s, ("a", "b", "c"))
    specs = INDEPENDENT.plan_initial(view)
    assert [x.angle for x in specs] == [0, 1, 2] and {x.role for x in specs} == {"explorer"}
    assert "Your angle: b" in specs[1].ask and "explorer 2 of 3" in specs[1].ask


def test_independent_continues_replaces_once_then_drops(db: sqlite3.Connection) -> None:
    s = _swarm(db)
    done = _member(db, s, "done")
    view = SwarmView(s, ("a",), (done,), {done.code: 0})
    [nxt] = INDEPENDENT.on_member_end(view, done)
    assert "continue: dig deeper or take an adjacent idea you noted" in nxt.ask
    assert nxt.replaces is None
    # caps gone: nothing more
    assert INDEPENDENT.on_member_end(SwarmView(s, ("a",), (done,), {done.code: 0},
                                               can_continue=False), done) == []  # fmt: skip
    crash = _member(db, s, "failed", "the daemon crashed 2 times")
    view = SwarmView(s, ("a",), (crash,), {crash.code: 0}, {0: 1})
    [again] = INDEPENDENT.on_member_end(view, crash)
    assert again.replaces == crash.code and "failed" in again.ask
    view = SwarmView(s, ("a",), (crash,), {crash.code: 0}, {0: 2})
    assert INDEPENDENT.on_member_end(view, crash) == []
    assert INDEPENDENT.is_finished(view)
    # its own time running out is the swarm's time, not a failure
    timed = _member(db, s, "failed", "timed out at 30m (work kept: /runs R9)")
    assert INDEPENDENT.on_member_end(SwarmView(s, ("a",), (timed,), {timed.code: 0}), timed)
    cancelled = _member(db, s, "cancelled")
    assert INDEPENDENT.on_member_end(SwarmView(s, ("a",), (cancelled,), {cancelled.code: 0}),
                                     cancelled) == []  # fmt: skip


# --- the planner's answer and the lines ----------------------------------------------------


def test_parse_angles_and_the_fallback() -> None:
    text = "1. Try A\n2) Try B\nsome chatter\n3. Try a\n3. Try C\n4. Try D"
    assert parse_angles(text, 3) == ["Try A", "Try B", "Try C"]
    assert parse_angles("1. only one", 3) is None
    fb = fallback_angles(10)
    assert len(fb) == len(set(fb)) == 10


def test_start_and_end_lines() -> None:
    caps_text = prompts.caps_text(240 * 60, None, 400_000_000, None, LA)
    assert prompts.start_line("G3", 4, "independent", caps_text) == (
        "On it: G3 · 4 agents · independent · until 4h or 400M tokens. "
        "/runs G3 to check, /cancel G3 to stop."
    )
    until = prompts.caps_text(None, datetime(2027, 1, 2, 16, 0, tzinfo=UTC), 400_000_000,
                              10.0, LA)  # fmt: skip
    assert until == "08:00, 400M tokens or $10"
    line = prompts.end_line("G1", "tokens", 3, 1_200_000, 1.5, 1800, [("R2", "found X"),
                                                                     ("R3", None)])  # fmt: skip
    assert (
        line
        == "G1 done (it reached its token cap): 3 members, 1.2M tokens, $1.50, 30m. R2: found X"
    )
