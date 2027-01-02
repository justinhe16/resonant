"""Slash commands and chat tools must not drift apart.

Every builtin command that only reads is backed by a tool Claude can reach, so plain words
get what the slash command gets (``/pulse`` is ``pulse_preview``). PER-256 retired the intents
and their fixed toolsets: Claude is offered every builtin tool but ``NOT_IN_BRAIN``. The
control-plane commands stay slash-only: nothing model-chosen reaches them.
"""

from __future__ import annotations

from resonant.router import commands
from resonant.runners.brain import NOT_IN_BRAIN
from resonant.tools.builtin import BUILTIN_SPECS
from resonant_sdk import Effect

# Commands with no tool of their own and no chat equivalent, on purpose. Each is explicit
# syntax the owner types: the kill switch, approval handling, and /help (rendered per asker
# without a tool call; chat's "what can you do?" is the ``list_commands`` tool).
SLASH_ONLY = {
    "/kill",  # control plane: never decided by the model
    "/resume",  # control plane
    "/approvals",  # control plane: codes and args are for the owner's explicit eyes
    "/help",  # answered from the registry; chat has list_commands
}
# The only non-read tools Claude may reach (all chat-gated: L3 runs and reports, L2 asks,
# L1 needs a code). A new write tool must be added here deliberately; control plane
# (`mute_extension`, kill, resume, approvals) never is. The fast path also keeps
# `/pulse now` and `/ext run` as tool-less subcommands.
CHAT_WRITES = {
    "add_note",
    "clear_notes",
    "delete_note",
    "undo_note",  # PER-264: restores the last note delete (L3, the owner's own store)
    "add_reminder",
    "cancel_reminder",
    "restart_ollama",
    "restart_resonant",
    "update_resonant",
    # Deliberately chat-reachable: the sandbox is the wall (start, cancel); merge asks yes.
    "start_run",
    "cancel_run",
    "continue_run",  # PER-344: picks a limit-stopped run back up, bounded like a start
    "merge_run",
    "answer_worker",
    "message_worker",
    # PER-390: one decision per swarm, bounded by its caps and the thin guard; cancel stops it
    "start_swarm",
    "cancel_swarm",
    # PER-391: the owner's allow-swarm switch ("pause the swarms"); chat asks a plain yes (L2)
    "set_swarm_allowed",
    # Repos (EM-8): add and forget only change Resonant's own list (L3); creating a repo,
    # opening the add-CI PR and merging it act on GitHub, so chat asks a plain yes (L2).
    "add_repo",
    "forget_repo",
    "create_repo",
    "add_ci",
    "merge_ci_pr",
    # Trust rules (EM-4): add tightens (L3); allow and forget can widen trust, so chat asks yes.
    "add_trust_rule",
    "allow_tools",
    "allow_trust_rule",
    "remove_trust_rule",
    # Facts and watches (BR-3, BR-7): the owner's own store; watches ask first (L2).
    "remember",
    "forget",
    "create_watch",
    "cancel_watch",
    # Registered jobs (PER-298): adding one asks (L2); the rest act on the job (L3).
    "add_job",
    "pause_job",
    "resume_job",
    "delete_job",
    "run_job_now",
}

SPECS = {s.name: s for s in BUILTIN_SPECS}
REACHABLE = {s.name for s in BUILTIN_SPECS if s.name not in NOT_IN_BRAIN}


def test_every_read_command_has_a_reachable_tool() -> None:
    for cmd in commands.COMMANDS:
        if not cmd.tools:
            assert cmd.name in SLASH_ONLY, (
                f"{cmd.name} has no tool: add a read tool, or list it in SLASH_ONLY with a reason"
            )
            continue
        for tool in cmd.tools:
            if SPECS[tool].effect is Effect.READ:
                assert tool in REACHABLE, f"{cmd.name}: read tool {tool} is not offered to Claude"


def test_slash_only_commands_have_no_tool() -> None:
    for name in SLASH_ONLY:
        cmd = commands.get(name)
        assert cmd is not None and not cmd.tools, name


def test_control_plane_is_not_reachable_by_the_model() -> None:
    writes = {t for t in REACHABLE if SPECS[t].effect is not Effect.READ}
    assert writes == CHAT_WRITES, writes ^ CHAT_WRITES
    # `/pulse now`, `/ext run` and `/ext mute` are slash-only subcommands.
    pulse = commands.get("/pulse")
    assert pulse is not None and pulse.tool == "pulse_preview"
    assert next(s for s in pulse.subs if s.word == "now").tool is None
    ext = commands.get("/ext")
    assert ext is not None and next(s for s in ext.subs if s.word == "run").tool is None


def test_updates_tools_are_reads() -> None:
    for tool in ("briefing_preview", "open_items", "pulse_preview"):
        assert SPECS[tool].effect is Effect.READ
