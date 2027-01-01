"""What a swarm member gets instead of the owner (PER-390). Pure.

A member never reaches the owner. In ``WorkerDesk``, for a run with ``swarm_id``:

- ``resonant ask`` returns at once with :data:`ASK_REPLY` and is never texted.
- ``resonant check`` is answered from a fixed allow-list (:func:`allowed`) at once: web reads,
  local commands inside the run's worktree, pushes to the research repo and calls with the
  swarm key. Anything else (or anything irreversible) is denied at once, never sent for
  approval.
- ``resonant request`` is denied at once: no extension tool is on the allow-list.
- ``resonant restart`` and ``resonant update`` are denied.
"""

from __future__ import annotations

# (system, action) pairs a member's check is allowed, as ``resonant check`` slugs them
ALLOWED: frozenset[tuple[str, str]] = frozenset(
    {
        ("web", "read"),
        ("web", "fetch"),
        ("web", "search"),
        ("local", "run"),
        ("local", "exec"),
        ("research", "push"),
        ("swarm-key", "call"),
    }
)
ALLOWED_TEXT = (
    "web:read, web:fetch, web:search (reading the open web), local:run and local:exec "
    "(commands inside your worktree), research:push (pushing your branch to the research "
    "repo) and swarm-key:call (API calls with $SWARM_API_KEY)"
)
ASK_REPLY = (
    "No one will answer: you are in a research swarm and never ask the owner. Choose the most "
    'reasonable option, record it with `resonant board post --kind assumption "..."` (or in '
    "your notes), and keep going."
)
CHECK_OK = "ok (the swarm's allow-list)"
CHECK_DENIED = (
    "denied: that isn't on the swarm's allow-list, and a swarm member never asks. Allowed: "
    + ALLOWED_TEXT
    + ". Find another way, or record it as a lead for later."
)
REQUEST_DENIED = "denied: a swarm member can't request tools. " + CHECK_DENIED.split(": ", 1)[1]
SELF_OP_DENIED = "denied: a swarm member can't restart or update Resonant."


def allowed(system: str, action: str, *, irreversible: bool = False) -> bool:
    """Whether a member's ``resonant check`` of ``system``/``action`` (slugs) is ok."""
    return not irreversible and (system, action) in ALLOWED
