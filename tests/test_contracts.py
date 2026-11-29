from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from resonant.extensions.checks import approver_errors
from resonant.principals import Principals
from resonant_sdk import Effect, Level, Manifest, ToolSpec
from resonant_sdk.manifest import McpStdioServer, parse_yaml

# --- ToolSpec invariants ---------------------------------------------------------------


def test_default_levels() -> None:
    assert ToolSpec(name="r", effect=Effect.READ).effective_level is Level.L0
    assert ToolSpec(name="w", effect=Effect.WRITE).effective_level is Level.L2  # GT-1
    assert ToolSpec(name="w1", effect=Effect.WRITE, level=Level.L1).effective_level is Level.L1
    assert ToolSpec(name="p", effect=Effect.PAY).effective_level is Level.L1
    assert ToolSpec(name="w3", effect=Effect.WRITE, level=Level.L3).effective_level is Level.L3


@pytest.mark.parametrize("level", [Level.L0, Level.L2, Level.L3])
def test_pay_is_always_l1(level: Level) -> None:
    with pytest.raises(ValidationError, match="always L1"):
        ToolSpec(name="pay", effect=Effect.PAY, level=level)


def test_read_without_secrets_is_l0() -> None:
    with pytest.raises(ValidationError, match="always L0"):
        ToolSpec(name="r", effect=Effect.READ, level=Level.L1)
    # A read that touches secrets may be raised above L0.
    ToolSpec(name="r", effect=Effect.READ, level=Level.L1, secrets=("token",))


def test_commit_requires_side_effect() -> None:
    with pytest.raises(ValidationError, match="side effect"):
        ToolSpec(name="r", effect=Effect.READ, commit=True)


def test_only_builtin_l2_l3_writes_can_be_taint_exempt() -> None:
    """PER-245: the flag that lets a write run in a tainted task is for Resonant's own
    low-risk writes; an extension, a read, an L1 or an unleveled write can't carry it."""
    assert ToolSpec(name="w", effect=Effect.WRITE, level=Level.L3, taint_exempt=True).taint_exempt
    bad_specs: list[dict[str, Any]] = [
        {"effect": Effect.WRITE, "level": Level.L3, "extension": "x", "source": "ext:x"},
        {"effect": Effect.WRITE, "level": Level.L3, "source": "ext:x"},
        {"effect": Effect.WRITE, "level": Level.L1},
        {"effect": Effect.WRITE},
        {"effect": Effect.READ},
        {"effect": Effect.PAY},
    ]
    for bad in bad_specs:
        with pytest.raises(ValidationError, match="taint exempt"):
            ToolSpec(name="w", taint_exempt=True, **bad)


def test_the_taint_exempt_builtins_are_notes_reminders_and_facts() -> None:
    import importlib
    import pkgutil

    import resonant.tools

    exempt: set[str] = set()
    for mod in pkgutil.iter_modules(resonant.tools.__path__):
        module = importlib.import_module(f"resonant.tools.{mod.name}")
        exempt |= {v.name for v in vars(module).values() if isinstance(v, ToolSpec)
                   and v.taint_exempt}  # fmt: skip
    assert exempt == {"add_note", "add_reminder", "remember", "forget"}


@pytest.mark.parametrize("name", ["Bad", "1x", "has-dash", "x" * 65])
def test_tool_name_pattern(name: str) -> None:
    with pytest.raises(ValidationError):
        ToolSpec(name=name, effect=Effect.READ)


# --- Manifest --------------------------------------------------------------------------

TRADING_BOT = """
name: trading-bot
version: 1
approvers: [alice]
jobs:
  - id: daily-session
    schedule: "15 6 * * 1-5"
    tz: America/Los_Angeles
    critical: true
    run: ./run_session.sh
tools:
  get_pnl:
    run: ./cli pnl --date {date} --json
    effect: read
    args: {date: string}
  get_status:
    run: ./cli status --json
    effect: read
  kill_switch:
    run: ./cli kill
    effect: write
    level: L3
notify: {on: [fill, error, daily_summary], channel: imessage}
health: {check: ./health.sh, every: 5m}
secrets: [tradovate_session]
"""

ACME = """
name: acme
version: 1
uses: oncall
approvers: [alice, cofounder]
oncall:
  triggers: {slack_channel: "#acme-alerts"}
  autonomy: {unlock_after: 10m, deny_paths: [payments/, auth/]}
"""


def load(text: str, **patch: Any) -> Manifest:
    data = parse_yaml(text)
    data.update(patch)
    return Manifest.model_validate(data)


def test_example_manifests_parse() -> None:
    tj = load(TRADING_BOT)
    specs = {s.name: s for s in tj.tool_specs()}
    assert specs["get_pnl"].args_schema["properties"] == {"date": {"type": "string"}}
    assert specs["kill_switch"].effective_level is Level.L3
    assert all(s.source == "ext:trading-bot" for s in specs.values())
    acme = load(ACME)
    assert acme.first_party_config == {
        "triggers": {"slack_channel": "#acme-alerts"},
        "autonomy": {"unlock_after": "10m", "deny_paths": ["payments/", "auth/"]},
    }


def test_unknown_keys_rejected() -> None:
    with pytest.raises(ValidationError, match="unknown keys"):
        load(TRADING_BOT, schedule_all="nope")
    with pytest.raises(ValidationError, match="unknown keys"):
        load(ACME, uses="briefing")  # an `oncall:` block without uses: oncall
    with pytest.raises(ValidationError):
        load(TRADING_BOT, tools={"x": {"run": "./x", "effect": "read", "bogus": 1}})


def test_version_required() -> None:
    with pytest.raises(ValidationError):
        load(TRADING_BOT, version=2)


def test_pay_not_l1_rejected() -> None:
    with pytest.raises(ValidationError, match="always L1"):
        load(TRADING_BOT, tools={"buy": {"run": "./buy", "effect": "pay", "level": "L3"}})


def test_undeclared_placeholder_rejected() -> None:
    with pytest.raises(ValidationError, match="undeclared args"):
        load(TRADING_BOT, tools={"x": {"run": "./x {date}", "effect": "read"}})


def test_tool_secret_must_be_declared() -> None:
    tools = {"x": {"run": "./x", "effect": "write", "secrets": ["api_key"]}}
    with pytest.raises(ValidationError, match="not declared"):
        load(TRADING_BOT, tools=tools)


def test_mcp_tools_typed() -> None:
    server = {
        "transport": "stdio",
        "command": "gmail-mcp",
        "args": ["--readonly"],
        "tools": [
            {"name": "search", "effect": "read"},
            {"name": "send", "effect": "write", "commit": True},
        ],
    }
    m = load(TRADING_BOT, mcp={"servers": {"gmail": server}})
    send = next(s for s in m.tool_specs() if s.name == "send")
    assert send.commit and send.effective_level is Level.L2  # write default (GT-1)
    assert m.mcp is not None
    gmail = m.mcp.servers["gmail"]
    assert isinstance(gmail, McpStdioServer) and gmail.command == "gmail-mcp"
    bad = {**server, "tools": [{"name": "send"}]}
    with pytest.raises(ValidationError):
        load(TRADING_BOT, mcp={"servers": {"gmail": bad}})  # effect required


def test_bad_cron_and_duplicate_jobs() -> None:
    with pytest.raises(ValidationError, match="cron"):
        load(TRADING_BOT, jobs=[{"id": "a", "schedule": "every day", "run": "./a"}])
    job = {"id": "a", "schedule": "0 * * * *", "run": "./a"}
    with pytest.raises(ValidationError, match="unique"):
        load(TRADING_BOT, jobs=[job, job])


def test_approvers_must_hold_grant() -> None:
    principals = Principals.model_validate(
        {
            "principals": {
                "alice": {"role": "owner"},
                "cofounder": {"grants": {"acme": ["request", "approve"]}},
            }
        }
    )
    assert approver_errors(load(ACME), principals) == []
    assert approver_errors(load(TRADING_BOT, approvers=["cofounder"]), principals) == [
        "approver 'cofounder' lacks the approve grant for 'trading-bot'"
    ]
    assert approver_errors(load(TRADING_BOT, approvers=["ghost"]), principals) == [
        "approver 'ghost' is not a known principal"
    ]


def test_yaml_on_off_stay_strings() -> None:
    assert parse_yaml("notify: {on: [fill]}\nx: yes\ny: true") == {
        "notify": {"on": ["fill"]},
        "x": "yes",
        "y": True,
    }


def test_shipped_example_extension_is_valid() -> None:
    from pathlib import Path

    from resonant_sdk import load_manifest

    repo = Path(__file__).resolve().parents[1]
    m = load_manifest(repo / "extensions/example/resonant.yaml")
    levels = {s.name: s.effective_level for s in m.tool_specs()}
    assert levels == {"get_time": Level.L0, "write_note": Level.L3, "incident": Level.L3}


@pytest.mark.parametrize("run", ["./x {}", "./x {0}", "./x {date!r}", "./x {date:>10}"])
def test_placeholders_must_be_plain_names(run: str) -> None:
    with pytest.raises(ValidationError, match="plain arg name"):
        load(TRADING_BOT, tools={"x": {"run": run, "effect": "read", "args": {"date": "string"}}})


def test_duplicate_yaml_keys_rejected() -> None:
    import yaml as pyyaml

    with pytest.raises(pyyaml.YAMLError, match="duplicate key"):
        parse_yaml("name: a\nname: b\n")


def test_job_tz_and_notify_events_validated() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        load(TRADING_BOT, jobs=[{"id": "a", "schedule": "0 * * * *", "tz": "Mars/X", "run": "./a"}])
    with pytest.raises(ValidationError):
        load(TRADING_BOT, notify={"on": []})
    with pytest.raises(ValidationError, match="slugs"):
        load(TRADING_BOT, notify={"on": ["Fill Event"]})
