"""The lead model's one-shot (PER-390): split a swarm's goal into N distinct angles.

One ``claude -p`` call with no tools, no MCP server, no settings and no session (the voice's
call, ``runners/voice.py``, with the lead model and the planner's prompt), the goal on stdin.
Its answer is N numbered lines (:func:`parse_angles`). Any trouble (no Claude, a limit, a
timeout, an answer that isn't N lines) gives :func:`fallback_angles`: a swarm never waits on
its planner, and its explorers still take different angles.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Protocol

from resonant.config import VoiceConfig
from resonant.gate.codes import clean_external
from resonant.runner.claude_auth import LoginCheck, auth_source, status_env
from resonant.runners import voice as voice_mod
from resonant.runners.reaper import MARKER_ENV
from resonant.runners.voice import Call, ClaudeVoice
from resonant.secrets import SecretError, SecretStore, load_runner_secrets
from resonant.swarm.prompts import ANGLE_MAX, PLANNER_PROMPT

log = logging.getLogger(__name__)

TIMEOUT_S = 120.0
_NUMBERED = re.compile(r"^\s*(\d{1,2})[.)]\s+(.+?)\s*$")
FALLBACK = (
    "the most direct approach to the goal",
    "the strongest alternative to the obvious approach",
    "what the existing literature, tools and prior work already say",
    "a small, fast experiment that tests the key assumption",
    "the failure modes and what would make the obvious answer wrong",
    "an unconventional or contrarian approach",
    "how to measure success, and a baseline to compare against",
    "the cheapest version that still answers the question",
)


class Planner(Protocol):
    async def angles(self, goal: str, n: int, model: str | None) -> list[str] | None: ...


def parse_angles(text: str, n: int) -> list[str] | None:
    """N distinct angles from a numbered answer (``1. …``), or None when it doesn't have
    them. Extra lines past N are dropped."""
    found: list[str] = []
    for line in text.splitlines():
        m = _NUMBERED.match(line)
        if m is None:
            continue
        angle = " ".join(clean_external(m.group(2)).split())[:ANGLE_MAX]
        if angle and angle.lower() not in {a.lower() for a in found}:
            found.append(angle)
    return found[:n] if len(found) >= n else None


def fallback_angles(n: int) -> list[str]:
    """N different angles built in code (the planner's answer wasn't usable)."""
    out: list[str] = []
    for i in range(n):
        angle, round_ = FALLBACK[i % len(FALLBACK)], i // len(FALLBACK)
        out.append(angle if not round_ else f"{angle} (variant {round_ + 1})")
    return out


class ClaudePlanner:
    """:class:`Planner` over one one-shot ``claude -p`` (module docstring). Auth is the
    voice's: ``runner/claude_token``, else ``runner/anthropic_key``, else the owner's login
    when ``runner.guard`` is off. ``call`` and ``claude_cmd`` are seams for tests."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        secrets: SecretStore,
        cwd: Path,
        guard: str = "off",
        timezone: str = "UTC",
        claude_config_dir: Path | None = None,
        claude_cmd: Sequence[str] | None = None,
        call: Call | None = None,
        home: Path | None = None,
        login_check: Callable[[], Awaitable[bool]] | None = None,
        timeout_s: float = TIMEOUT_S,
    ) -> None:
        self.secrets = secrets
        self.cwd = cwd
        self.guard = guard
        self.claude_config_dir = claude_config_dir
        self.home = home or Path.home()
        self._claude_cmd = None if claude_cmd is None else tuple(claude_cmd)
        self.timeout_s = timeout_s
        voice = ClaudeVoice(conn, cfg=VoiceConfig(), secrets=secrets, cwd=cwd, guard=guard,
                            timezone=timezone, claude_config_dir=claude_config_dir)  # fmt: skip
        self._call: Call = call or voice.spawn
        self._login_check: Callable[[], Awaitable[bool]] = login_check or LoginCheck(
            self._head, self.home
        )

    def _head(self) -> list[str] | None:
        if self._claude_cmd is not None:
            return list(self._claude_cmd)
        # through the module, so the tests' guard (it answers "not installed") covers it
        return voice_mod.default_claude_cmd()

    async def angles(self, goal: str, n: int, model: str | None) -> list[str] | None:
        """N angles, or None (no Claude, a failed call or an unusable answer). Never raises."""
        try:
            return await self._angles(goal, n, model)
        except Exception:
            log.exception("swarm planner failed")
            return None

    async def _angles(self, goal: str, n: int, model: str | None) -> list[str] | None:
        head = self._head()
        if head is None:
            return None
        try:
            secrets = await load_runner_secrets(self.secrets, claude=False)
        except SecretError:
            return None
        login = (
            not (secrets.claude_token or secrets.anthropic_key)
            and self.guard == "off"
            and self.claude_config_dir is None
            and await self._login_check()
        )
        source = auth_source(secrets, login_ok=login)
        if source is None:
            return None
        env = status_env(self.home)
        if self.claude_config_dir is not None:
            env["CLAUDE_CONFIG_DIR"] = str(self.claude_config_dir)
        if source == "token" and secrets.claude_token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = secrets.claude_token
        elif source == "api_key" and secrets.anthropic_key:
            env["ANTHROPIC_API_KEY"] = secrets.anthropic_key
        env[MARKER_ENV] = f"swarm-plan-{uuid.uuid4().hex[:12]}"
        argv = [
            *head, "-p", "--restricted", "--tools", "", "--permission-mode", "dontAsk",
            "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
            "--output-format", "stream-json", "--verbose", "--max-turns", "1",
            "--append-system-prompt", PLANNER_PROMPT.format(n=n),
        ]  # fmt: skip
        if model:
            argv += ["--model", model]
        self.cwd.mkdir(parents=True, exist_ok=True, mode=0o700)
        out = await self._call(argv, env, self.cwd, f"Goal: {goal}\n\nAngles: {n}", self.timeout_s)
        if out.status != "answered":
            log.info("swarm planner: no answer", extra={"status": out.status})
            return None
        return parse_angles(out.text, n)
