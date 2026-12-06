from __future__ import annotations

from datetime import time, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from resonant.config import (
    BriefingConfig,
    ExtensionsConfig,
    PulseConfig,
    SecretsConfig,
    load_settings,
)
from resonant.runner.scope import read_instructions

REPO = Path(__file__).resolve().parents[1]


def test_defaults_are_safe(resonant_home: Path) -> None:
    s = load_settings()
    assert s.home == resonant_home
    assert s.dry_run is True
    assert s.api.host == "127.0.0.1"
    assert s.model.context_tokens == 32768
    assert s.db_path == resonant_home / "resonant.db"


def test_yaml_then_env_precedence(resonant_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (resonant_home / "config.yaml").write_text("dry_run: false\napi:\n  port: 9000\n")
    s = load_settings()
    assert s.dry_run is False
    assert s.api.port == 9000

    monkeypatch.setenv("RESONANT_API__PORT", "9100")
    assert load_settings().api.port == 9100


def test_example_config_is_valid(resonant_home: Path) -> None:
    (resonant_home / "config.yaml").write_text((REPO / "config/resonant.example.yaml").read_text())
    load_settings()


def test_public_bind_rejected(resonant_home: Path) -> None:
    (resonant_home / "config.yaml").write_text("api:\n  host: 0.0.0.0\n")
    with pytest.raises(ValidationError, match="loopback"):
        load_settings()


def test_unknown_keys_rejected(resonant_home: Path) -> None:
    (resonant_home / "config.yaml").write_text("model:\n  nmae: typo\n")
    with pytest.raises(ValidationError):
        load_settings()


def test_explicit_home_reads_its_config(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "config.yaml").write_text("dry_run: false\n")
    s = load_settings(home=other)
    assert s.home == other
    assert s.dry_run is False


@pytest.mark.parametrize(
    "yaml_text",
    [
        "timezone: Mars/Olympus\n",
        "claude:\n  max_concurrent: 2\n  reserved_oncall_slots: 2\n",
        "loop:\n  tick_s: 0\n",
    ],
)
def test_invalid_values_rejected(resonant_home: Path, yaml_text: str) -> None:
    (resonant_home / "config.yaml").write_text(yaml_text)
    with pytest.raises(ValidationError):
        load_settings()


def test_imessage_self_handle(resonant_home: Path) -> None:
    (resonant_home / "config.yaml").write_text(
        "channels:\n  imessage:\n    self_handle: resonant.agent@icloud.com\n"
    )
    assert load_settings().channels.imessage.self_handle == "resonant.agent@icloud.com"
    (resonant_home / "config.yaml").write_text(
        "channels:\n  imessage:\n    self_handle: '+15551234567'\n"
    )
    with pytest.raises(ValidationError, match="email handle"):
        load_settings()


def test_gate_and_ops_defaults(resonant_home: Path) -> None:
    s = load_settings()
    assert s.gate.approval_ttl_s == 1800
    # Running from this checkout, so the default repo is this checkout.
    assert s.ops.repo_path == REPO
    assert s.ops.uv_path is None


def test_gate_and_ops_from_yaml(resonant_home: Path) -> None:
    (resonant_home / "config.yaml").write_text(
        "gate:\n  approval_ttl_s: 600\nops:\n  repo_path: ~/src/resonant\n  uv_path: /usr/bin/uv\n"
    )
    s = load_settings()
    assert s.gate.approval_ttl_s == 600
    assert s.ops.repo_path == Path("~/src/resonant").expanduser()
    assert s.ops.uv_path == Path("/usr/bin/uv")


@pytest.mark.parametrize("ttl", [0, 59, 86401])
def test_approval_ttl_bounds(resonant_home: Path, ttl: int) -> None:
    (resonant_home / "config.yaml").write_text(f"gate:\n  approval_ttl_s: {ttl}\n")
    with pytest.raises(ValidationError):
        load_settings()


def test_trust_cost_threshold(resonant_home: Path) -> None:
    assert load_settings().trust.cost_ask_over_usd == 20.0
    (resonant_home / "config.yaml").write_text("trust:\n  cost_ask_over_usd: 5\n")
    assert load_settings().trust.cost_ask_over_usd == 5.0
    for bad in ("-1", ".inf", ".nan"):
        (resonant_home / "config.yaml").write_text(f"trust:\n  cost_ask_over_usd: {bad}\n")
        with pytest.raises(ValidationError):
            load_settings()


# --- Phase 3 sections -----------------------------------------------------------------


def test_phase3_defaults(resonant_home: Path) -> None:
    s = load_settings()
    assert s.extensions.max_concurrent_jobs == 4
    assert (s.extensions.result_max_bytes, s.extensions.model_result_max_chars) == (32768, 4096)
    p = s.extensions.process
    assert p.path_env == "/usr/bin:/bin"
    assert (p.stdout_max_bytes, p.stderr_max_bytes) == (256 * 1024, 8 * 1024)
    assert (p.kill_grace_s, p.tree_sample_s, p.health_timeout_s) == (2.0, 2.0, 20.0)
    assert (s.extensions.notify.max_per_hour, s.extensions.notify.max_chars) == (20, 300)
    assert s.secrets.security_path == Path("/usr/bin/security")
    assert s.secrets.timeout_s == 5.0
    assert s.briefing.enabled is True
    assert s.briefing.local_time == time(8, 0)
    assert s.extensions_dir == resonant_home / "extensions"
    assert s.ext_data_dir == resonant_home / "ext-data"


def test_pre_phase3_config_loads_unchanged(resonant_home: Path) -> None:
    # A Phase 2 config.yaml (no Phase 3 keys) loads with every new default.
    example = (REPO / "config/resonant.example.yaml").read_text()
    (resonant_home / "config.yaml").write_text(example.split("\n# Phase 3.")[0])
    s = load_settings()
    assert s.extensions == ExtensionsConfig()
    assert s.secrets == SecretsConfig() and s.briefing == BriefingConfig()
    assert s.pulse == PulseConfig()


def test_old_runner_config_still_loads(resonant_home: Path) -> None:
    # runner.max_bundle_mb is deprecated and ignored (no bundle handback since EM-2), but a
    # config file that still sets it must load.
    (resonant_home / "config.yaml").write_text("runner:\n  max_bundle_mb: 80\n")
    assert load_settings().runner.max_bundle_mb == 80


def test_scratch_github_defaults_to_none_and_takes_review(resonant_home: Path) -> None:
    """PER-363: personal Resonant gives a scratch run no GitHub token unless configured.
    PER-366: ``write`` too; anything else is refused."""
    assert load_settings().runner.scratch_github == "none"
    for text, want in (("review", "review"), ("write", "write"), ("none", "none"),
                       ("~", "none")):  # fmt: skip
        (resonant_home / "config.yaml").write_text(f"runner:\n  scratch_github: {text}\n")
        assert load_settings().runner.scratch_github == want
    (resonant_home / "config.yaml").write_text("runner:\n  scratch_github: admin\n")
    with pytest.raises(ValidationError):
        load_settings()


def test_old_brain_config_still_loads_with_a_warning(
    resonant_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """PER-256: ``brain.mode`` (the intents path is gone), ``brain.route: local`` and
    ``brain.triage.bias`` load, are ignored (``local`` reads as ``triage``), and say so."""
    (resonant_home / "config.yaml").write_text(
        "brain:\n  mode: intents\n  route: local\n  triage:\n    bias: claude\n"
    )
    with caplog.at_level("WARNING", logger="resonant.config"):
        s = load_settings()
    assert s.brain.route == "triage"
    warned = " ".join(r.getMessage() for r in caplog.records)
    assert "brain.mode is deprecated" in warned and "route: local is deprecated" in warned
    assert "triage.bias is deprecated" in warned
    # a clean config says nothing, and route claude is kept
    caplog.clear()
    (resonant_home / "config.yaml").write_text("brain:\n  route: claude\n")
    with caplog.at_level("WARNING", logger="resonant.config"):
        assert load_settings().brain.route == "claude"
    assert not [r for r in caplog.records if r.name == "resonant.config"]


def test_phase3_from_yaml_and_env(resonant_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (resonant_home / "config.yaml").write_text(
        "briefing:\n  enabled: false\n  at: '07:45'\n"
        "extensions:\n  max_concurrent_jobs: 2\n  process:\n    path: [/usr/bin]\n"
    )
    s = load_settings()
    assert s.briefing.enabled is False and s.briefing.local_time == time(7, 45)
    assert s.extensions.max_concurrent_jobs == 2
    assert s.extensions.process.path_env == "/usr/bin"
    monkeypatch.setenv("RESONANT_BRIEFING__AT", "21:05")
    assert load_settings().briefing.local_time == time(21, 5)


@pytest.mark.parametrize(
    "yaml_text",
    [
        "briefing:\n  at: '8:00'\n",
        "briefing:\n  at: '24:00'\n",
        "briefing:\n  at: '08:60'\n",
        "briefing:\n  at: 08:00am\n",
        "briefing:\n  cron: daily\n",
        "extensions:\n  max_concurrent_jobs: 0\n",
        "extensions:\n  max_concurrent_jobs: 17\n",
        "extensions:\n  result_max_bytes: 999999999\n",
        "extensions:\n  result_max_bytes: 2048\n  model_result_max_chars: 4096\n",
        "extensions:\n  process:\n    path: []\n",
        "extensions:\n  process:\n    path: [bin]\n",
        "extensions:\n  process:\n    stdout_max_bytes: 0\n",
        "extensions:\n  process:\n    stdout_max_bytes: 104857600\n",
        "extensions:\n  process:\n    kill_grace_s: 0\n",
        "extensions:\n  notify:\n    max_per_hour: 0\n",
        "extensions:\n  notify:\n    max_chars: 5000\n",
        "secrets:\n  security_path: security\n",
        "secrets:\n  timeout_s: 0\n",
        "secrets:\n  value: hunter2\n",
    ],
)
def test_phase3_invalid_values_rejected(resonant_home: Path, yaml_text: str) -> None:
    (resonant_home / "config.yaml").write_text(yaml_text)
    with pytest.raises(ValidationError):
        load_settings()


def test_pulse_defaults_and_helpers(resonant_home: Path) -> None:
    p = load_settings().pulse
    assert p.enabled is True and p.quiet_hours == "00:00-06:00"
    assert (p.quiet_start, p.quiet_end) == (time(0, 0), time(6, 0))
    assert p.remention == timedelta(minutes=10)


def test_pulse_from_yaml_and_env(resonant_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (resonant_home / "config.yaml").write_text(
        "pulse:\n  enabled: false\n  quiet_hours: '22:30-07:00'\n  remention_after: 90m\n"
    )
    p = load_settings().pulse
    assert p.enabled is False and p.remention == timedelta(minutes=90)
    assert (p.quiet_start, p.quiet_end) == (time(22, 30), time(7, 0))
    monkeypatch.setenv("RESONANT_PULSE__REMENTION_AFTER", "2h")
    assert load_settings().pulse.remention == timedelta(hours=2)


def test_in_quiet_plain_window() -> None:
    p = PulseConfig(quiet_hours="00:00-06:00")
    assert p.in_quiet(time(0, 0)) and p.in_quiet(time(3, 30)) and p.in_quiet(time(5, 59, 59))
    assert not p.in_quiet(time(6, 0)) and not p.in_quiet(time(12, 0))
    assert not p.in_quiet(time(23, 59))


def test_in_quiet_window_wrapping_midnight() -> None:
    p = PulseConfig(quiet_hours="22:00-06:00")
    assert p.in_quiet(time(22, 0)) and p.in_quiet(time(23, 59)) and p.in_quiet(time(0, 0))
    assert p.in_quiet(time(5, 59))
    assert not p.in_quiet(time(6, 0)) and not p.in_quiet(time(21, 59))
    assert not p.in_quiet(time(12, 0))


@pytest.mark.parametrize(
    "yaml_text",
    [
        "pulse:\n  quiet_hours: '0:00-6:00'\n",
        "pulse:\n  quiet_hours: '00:00-06:00\\n'\n",
        "pulse:\n  remention_after: '4h\\n'\n",
        "briefing:\n  at: '08:00\\n'\n",
        "pulse:\n  quiet_hours: '00:00-24:00'\n",
        "pulse:\n  quiet_hours: '00:00'\n",
        "pulse:\n  quiet_hours: '06:00-06:00'\n",
        "pulse:\n  remention_after: 4\n",
        "pulse:\n  remention_after: 1m\n",
        "pulse:\n  remention_after: 25h\n",
        "pulse:\n  remention_after: soon\n",
        "pulse:\n  cap: 3\n",
    ],
)
def test_pulse_invalid_values_rejected(resonant_home: Path, yaml_text: str) -> None:
    (resonant_home / "config.yaml").write_text(yaml_text)
    with pytest.raises(ValidationError):
        load_settings()


def test_brain_voice_defaults_and_bounds(resonant_home: Path) -> None:
    """PER-273: Claude writes Resonant's own texts by default; the call is bounded."""
    v = load_settings().brain.voice
    assert v.enabled is True and v.kinds == ["outcome", "pulse", "briefing"]
    assert (v.timeout_s, v.daily_cap, v.max_chars) == (25.0, 40, 600)
    assert v.model is None and v.max_budget_usd == 0.10
    for key, bad in (
        ("timeout_s", 0),
        ("timeout_s", 31),
        ("daily_cap", -1),
        ("daily_cap", 501),
        ("max_chars", 199),
        ("max_chars", 901),
        ("max_budget_usd", 0),
        ("max_budget_usd", 2.5),
        ("kinds", ["weather"]),
        ("whatever", 1),
    ):
        with pytest.raises(ValidationError):
            load_settings(brain={"voice": {key: bad}})
    ok = load_settings(brain={"voice": {"enabled": False, "kinds": ["pulse"], "daily_cap": 0}})
    assert ok.brain.voice.enabled is False and ok.brain.voice.kinds == ["pulse"]
    assert ok.brain.voice.daily_cap == 0  # no cap


def test_no_instance_block_keeps_every_name(resonant_home: Path) -> None:
    """PER-297: without an ``instance:`` block the instance is ``resonant`` and every derived
    name is the pre-instance one (tests/test_instance.py pins the rest)."""
    s = load_settings()
    assert (s.instance.name, s.instance.display_name) == ("resonant", "Resonant")
    assert s.daemon_label == "com.resonant.daemon"
    assert s.keychain_service == "resonant"
    assert s.api.port == 7777


def test_team_example_config_is_valid(resonant_home: Path) -> None:
    (resonant_home / "config.yaml").write_text((REPO / "config/team.example.yaml").read_text())
    s = load_settings()
    assert (s.instance.name, s.api.port, s.keychain_service) == ("team", 7778, "resonant-team")
    assert s.channels.imessage.enabled is False and s.channels.slack.enabled is True
    assert s.channels.slack.rooms.keys() == {"pulse", "digest"}
    assert s.pulse.heartbeat.room == "pulse" and s.briefing.room == "digest"
    assert s.gate.tainted_writes == "allow" and s.runner.update_voice == "brain"
    assert s.runner.scratch_github == "write"  # PER-363, PER-366
    assert s.ops.self_update is False and s.runner.self_repo is False
    assert s.notify_owner is not None and s.notify_owner.url == "http://127.0.0.1:7777"


def test_instance_name_must_be_a_slug(resonant_home: Path) -> None:
    (resonant_home / "config.yaml").write_text("instance:\n  name: Team.Bot\n")
    with pytest.raises(ValidationError, match="slug"):
        load_settings()


# --- PER-291: a team instance's scope keys ----------------------------------------------------


def test_team_example_sets_its_scope(resonant_home: Path) -> None:
    (resonant_home / "config.yaml").write_text((REPO / "config/team.example.yaml").read_text())
    s = load_settings()
    home = Path.home()
    assert s.runner.instructions_file == home / "team/rules/worker-rules.md"
    assert s.brain.instructions_file == home / "team/rules/brain-rules.md"
    assert s.brain.reply_guard == "lenient"  # PER-340
    assert s.runner.claude_config_dir == home / "team/claude"
    assert s.runner.session_env["FLY_API_TOKEN"] == "acme/fly_staging_token"
    assert len(s.runner.session_env) == 7
    assert s.brain.read_roots == [home / "team/code", home / ".resonant-team/logs"]
    assert "~/code" in s.brain.read_deny and "~/.resonant" in s.brain.read_deny
    # the example wording files ship in the repo, each read whole, well under the 8 KB cap
    for name in ("worker-rules.example.md", "brain-rules.example.md"):
        rules = read_instructions(REPO / "config/team" / name)
        assert rules.problem is None and rules.text is not None
        assert 0 < len(rules.text.encode()) < 8 * 1024


def test_personal_defaults_have_no_scope(resonant_home: Path) -> None:
    s = load_settings()
    assert s.runner.instructions_file is None and s.brain.instructions_file is None
    assert s.runner.session_env == {} and s.runner.claude_config_dir is None


@pytest.mark.parametrize(
    ("env", "match"),
    [
        ({"fly_token": "acme/fly"}, "env var name"),
        ({"PATH": "acme/path"}, "set by Resonant"),
        ({"CLAUDE_CONFIG_DIR": "acme/x"}, "set by Resonant"),
        ({"GIT_ASKPASS": "acme/x"}, "set by Resonant"),
        ({"RESONANT_HOME": "acme/x"}, "set by Resonant"),
        ({"FLY_API_TOKEN": "not a ref"}, "bad secret ref"),
        ({"FLY_API_TOKEN": "runner/claude_token"}, "Resonant's own"),
    ],
)
def test_session_env_validation(env: dict[str, str], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        load_settings(runner={"session_env": env})


def test_scope_paths_must_be_absolute() -> None:
    with pytest.raises(ValidationError):
        load_settings(runner={"instructions_file": "rules.md"})
    with pytest.raises(ValidationError):
        load_settings(brain={"instructions_file": "rules.md"})


@pytest.mark.parametrize(
    "root",
    ["~/.resonant/logs", "~/code/web", "~", "~/resonant-runs", "~/.resonant-other/logs"],
)
def test_a_non_default_instances_read_roots_stay_out_of_other_instances(
    resonant_home: Path, root: str
) -> None:
    (resonant_home / "config.yaml").write_text(
        f"instance:\n  name: team\nbrain:\n  read_roots: [{root}]\n"
    )
    with pytest.raises(ValidationError, match="read_roots"):
        load_settings()


def test_personal_read_roots_are_not_restricted(resonant_home: Path) -> None:
    s = load_settings(brain={"read_roots": ["~/code", "~/.resonant-team/logs"]})
    assert s.brain.read_roots == [Path.home() / "code", Path.home() / ".resonant-team/logs"]
