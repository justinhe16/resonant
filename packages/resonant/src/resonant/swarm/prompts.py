"""A swarm's prompts and lines (PER-390). Pure, code-built.

- :data:`SWARM_PROMPT` replaces the ask guidance of ``WORKER_PROMPT`` in a member's system
  prompt: never ask the owner, assume and go on, follow leads, run small experiments, stop
  only when told.
- :data:`MEMBER_PROMPT` is a member's place: the research repo's worktree, its own branch and
  the swarm's folder, pushed often, never a PR.
- :func:`member_ask` and :func:`continue_ask` are a member's first prompt (its angle) and a
  restarted member's ("continue: dig deeper or take an adjacent idea you noted").
- :func:`start_line` and :func:`end_line` are the swarm's only texts until synthesis lands.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from resonant.gate.codes import clean_external
from resonant.swarm.args import fmt_minutes, fmt_tokens
from resonant.swarm.autonomy import ALLOWED_TEXT

GOAL_MAX = 1500  # the goal in a member's prompt
ANGLE_MAX = 600
NOTE_MAX = 100  # a member's last note in the end line
END_MEMBERS = 6  # members named in the end line

SWARM_PROMPT = (
    "\n\nYou are one member of a research swarm working without the owner. Never ask the owner "
    "anything: `resonant ask` only tells you to decide. When something is unclear, choose the "
    "most reasonable option, record it as an assumption (`resonant board post --kind assumption "
    '"<what you assumed and why>"`) and keep going. Follow interesting leads and adjacent '
    "ideas, run small experiments to test what you think, and write down what you find as you "
    'go. `resonant note "<progress>"` records where you are (it is never texted). `resonant '
    'check --system <s> --action <kind> "<what>"` is answered at once from a fixed allow-list: '
    + ALLOWED_TEXT
    + "; anything else is denied, so don't try it another way. `resonant board post|read` is "
    "the swarm's shared board: read it before you start and now and then, post what you are "
    "exploring and what you found. Keep working until Resonant stops you (the swarm's time, "
    "token or dollar cap): there is always a deeper question or an adjacent idea to test."
)
MEMBER_PROMPT = (
    "You are working in a git worktree of {repo} (your current directory), on branch {branch}, "
    "which is already checked out. Keep everything you write under {folder} (it exists): notes, "
    "experiments, data and results, in plain files. Commit often with clear messages and push "
    "with `git push -u origin {branch}` after each commit, so your work survives a stop. git "
    "is set up with credentials for this repo only. Never push to {base} or to any branch but "
    "{branch}, never open a pull request, never force-push, and don't change remotes, git "
    "config or the credential files. If git fails with an authentication error, run it again."
)
PLANNER_PROMPT = (
    "You split a research goal into distinct angles for independent explorers. Reply with "
    "exactly {n} lines, one angle per line, numbered `1.` to `{n}.`, each one sentence that "
    "names a different approach, hypothesis or sub-question, so no two explorers do the same "
    "work. No other text."
)


def clip(text: str, limit: int) -> str:
    flat = " ".join(clean_external(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def folder(slug: str) -> str:
    """The swarm's folder in the research repo (``swarms/<date>-<slug>/``)."""
    return f"swarms/{slug}/"


def member_ask(code: str, goal: str, angle: str, n: int, of: int) -> str:
    """A member's first prompt: the goal, its angle, and that the others take the rest."""
    return (
        f"Research swarm {code}, explorer {n} of {of}.\n\nGoal: {clip(goal, GOAL_MAX)}\n\n"
        f"Your angle: {clip(angle, ANGLE_MAX)}\n\nThe other explorers take other angles: stay "
        "on yours, and post to the board when you find something they should know."
    )


def continue_ask(
    code: str, goal: str, angle: str, last: str | None, *, replaced: bool = False
) -> str:
    """A restarted member's prompt: the same angle, deeper or adjacent."""
    head = (
        "The explorer before you on this angle stopped early (it failed); pick up from what it "
        "pushed and the board."
        if replaced
        else "continue: dig deeper or take an adjacent idea you noted."
    )
    said = f"\n\nWhere the last explorer got to: {clip(last, ANGLE_MAX)}" if last else ""
    return (
        f"Research swarm {code}.\n\nGoal: {clip(goal, GOAL_MAX)}\n\nYour angle: "
        f"{clip(angle, ANGLE_MAX)}\n\n{head} Read the board and the swarm's folder first.{said}"
    )


def caps_text(
    max_seconds: int | None,
    stop_at: datetime | None,
    max_tokens: int | None,
    max_usd: float | None,
    tz: ZoneInfo,
) -> str:
    """``4h, 08:00, 400M tokens or $10``: the caps, in the order they are checked."""
    parts: list[str] = []
    if max_seconds is not None:
        parts.append(fmt_minutes(max_seconds / 60))
    if stop_at is not None:
        parts.append(stop_at.astimezone(tz).strftime("%H:%M"))
    if max_tokens is not None:
        parts.append(f"{fmt_tokens(max_tokens)} tokens")
    if max_usd is not None:
        parts.append(f"${max_usd:g}")
    if not parts:
        return "stopped"
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " or " + parts[-1]


def start_line(code: str, agents: int, arch: str, caps: str, note: str | None = None) -> str:
    """``On it: G3 · 4 agents · independent · until 4h or 400M tokens.``"""
    line = f"On it: {code} · {agents} agent{'' if agents == 1 else 's'} · {arch} · until {caps}."
    if note:
        line += f" {note}"
    return f"{line} /runs {code} to check, /cancel {code} to stop."


def queued_line(code: str, agents: int, arch: str, caps: str) -> str:
    """PER-391: a swarm asked for while the switch is off: ``G4 is queued; swarm research is
    off. …``"""
    what = f"{agents} agent{'' if agents == 1 else 's'} · {arch} · until {caps}"
    return (f"{code} is queued; swarm research is off ({what}). /swarm on starts it, "
            f"/cancel {code} drops it.")  # fmt: skip


STOP_WORDS = {
    "time": "its time ran out",
    "until": "it reached its end time",
    "tokens": "it reached its token cap",
    "usd": "it reached its dollar cap",
    "finished": "its explorers finished",
}


def end_line(
    code: str,
    why: str | None,
    members: int,
    tokens: int,
    usd: float,
    seconds: float,
    notes: Sequence[tuple[str, str | None]],
) -> str:
    """``G1 done (its time ran out): 3 agents, 12M tokens, $1.20, 30m. R2: …; R3: …``"""
    reason = STOP_WORDS.get(why or "", why or "done")
    head = (
        f"{code} done ({reason}): {members} member{'' if members == 1 else 's'}, "
        f"{fmt_tokens(tokens)} tokens, ${usd:.2f}, {fmt_minutes(seconds / 60)}."
    )
    said = [f"{c}: {clip(n, NOTE_MAX)}" for c, n in notes if n][-END_MEMBERS:]
    return head if not said else head + " " + "; ".join(said)
