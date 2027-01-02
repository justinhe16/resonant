"""Files in a swarm member's worktree (PER-392): the round plan the engine reads back, and the
swarm's ``README.md`` the runner writes when it prepares a member.

A member's worktree is its own (it can write anything there), so a read follows no symlink and
never leaves the worktree, and reads at most one byte past the plan's size limit (so the check
can say the file is too big without reading all of it).
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from resonant.store.runs import Run
from resonant.store.swarms import Swarm
from resonant.swarm import archs, prompts
from resonant.swarm.archs.rounds import FILE_MAX

README = "README.md"
ROLE_WORDS = {"lead": "lead", "sublead": "sub-lead", "explorer": "explorer"}


def read_member_file(run: Run, rel: str, limit: int = FILE_MAX) -> str | None:
    """``rel`` under the run's worktree, as text (at most ``limit`` + 1 bytes), or None when
    it isn't a plain file inside the worktree (missing, a symlink, a directory, outside)."""
    if run.workspace is None:
        return None
    try:
        root = Path(run.workspace).resolve(strict=True)
        path = root / rel
        if path.is_symlink() or not path.resolve(strict=True).is_relative_to(root):
            return None
        if not path.is_file():
            return None
        with path.open("rb") as f:
            raw = f.read(limit + 1)
    except (OSError, RuntimeError, ValueError):
        return None
    return raw.decode("utf-8", errors="replace")


def write_member_file(run: Run, rel: str, text: str) -> bool:
    """PER-394: write ``text`` to ``rel`` under the run's worktree, never through a symlink
    (no directory on the way, nor the file itself) and never outside it. False when it can't."""
    if run.workspace is None:
        return False
    try:
        root = Path(run.workspace).resolve(strict=True)
        path = root / rel
        parent = path.parent
        for up in [parent, *parent.parents]:
            if up == root:
                break
            if up.is_symlink():
                return False
        parent.mkdir(parents=True, exist_ok=True)
        if not parent.resolve(strict=True).is_relative_to(root):
            return False
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w") as f:
            f.write(text)
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def readme_text(swarm: Swarm, tz: ZoneInfo, now: datetime) -> str:
    """The swarm's ``README.md``: its goal, architecture, caps and member roles, so a result
    can later be compared by how it was made."""
    caps = prompts.caps_text(swarm.max_seconds, swarm.stop_at, swarm.max_tokens, swarm.max_usd, tz)
    roles: list[str] = []
    for role, n in archs.roster(swarm.arch, swarm.max_agents):
        model = swarm.lead_model if role in ("lead", "sublead") else swarm.explorer_model
        roles.append(f"- {ROLE_WORDS.get(role, role)}: {n} ({model or 'default model'})")
    return (
        f"# Research swarm {swarm.code}\n\n"
        f"Goal: {prompts.clip(swarm.goal, prompts.GOAL_MAX)}\n\n"
        f"- arch: {swarm.arch}\n"
        f"- agents: {swarm.max_agents}\n"
        f"- caps: {caps}\n"
        f"- started: {now.astimezone(tz).strftime('%Y-%m-%d %H:%M %Z')}\n\n"
        "## Roles\n\n" + "\n".join(roles) + "\n"
    )
