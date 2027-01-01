"""A worker session's token count, kept while it works (PER-387).

A swarm's token cap has to react within a turn or two, not when a 45-minute session ends, so
the runner counts a run's tokens from the session's stream as they arrive:

- Each ``assistant`` message carries its API response's ``usage``. Claude Code writes one
  message per content block, each repeating the response's usage under the same
  ``message.id``, so usage is kept per id (the last one seen wins) and summed over the ids:
  a response is counted once, however many blocks it has.
- A ``result`` is the authority for its turn. Its ``usage`` is that turn's (real transcripts:
  one ``result`` per turn of a live session, each with only its own turn's tokens, while the
  live messages' ``output_tokens`` are streaming snapshots that undercount and their cache
  counts overcount), so at each ``result`` the live count since the last one is replaced by
  it: the session is the sum of its turns' results plus what was counted live since the last.
  An error result never lowers a turn below its live count (a limit hit may report less than
  the work done), and one with no ``usage`` keeps the live count. ``total_cost_usd`` is the
  process's running total, so the session's cost is the last one reported.
- A run's totals are summed over its sessions: a session starts from what the run row already
  holds (``Meter.for_run``: earlier sessions, a ``--resume`` after a limit, a continue or a
  restart) and only adds to it. A session that dies before its ``result`` leaves what was
  counted so far, a lower bound, which the next session builds on.

The four kinds are those Claude reports, as the task eval sums them (``USAGE_KEYS``): input,
output, cache reads and cache writes (``runs.tokens_in``, ``tokens_out``,
``tokens_cache_read``, ``tokens_cache_write``, migration 043). ``cost_usd`` is what Claude
reports (``total_cost_usd``: the API-priced estimate, even on a subscription).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, cast

from resonant.store.runs import Run

# The usage keys a Claude session reports, in the order of the run columns they go to.
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
              "cache_creation_input_tokens")  # fmt: skip


@dataclass(frozen=True)
class Usage:
    """Tokens of the four kinds, and dollars (Claude's estimate). Also a delta, which can be
    negative when a ``result`` settles a live count that ran ahead of it."""

    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    cache_write: int = 0
    usd: float = 0.0

    @property
    def tokens(self) -> int:
        """All four kinds: what a swarm's ``tokens_used`` counts."""
        return self.tokens_in + self.tokens_out + self.cache_read + self.cache_write

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            self.tokens_in + other.tokens_in,
            self.tokens_out + other.tokens_out,
            self.cache_read + other.cache_read,
            self.cache_write + other.cache_write,
            self.usd + other.usd,
        )

    def __sub__(self, other: Usage) -> Usage:
        return Usage(
            self.tokens_in - other.tokens_in,
            self.tokens_out - other.tokens_out,
            self.cache_read - other.cache_read,
            self.cache_write - other.cache_write,
            self.usd - other.usd,
        )

    @classmethod
    def of(cls, usage: Mapping[str, Any], usd: float = 0.0) -> Usage:
        """From a stream-json ``usage`` object; a missing or odd value counts as 0."""
        n = [_count(usage.get(k)) for k in USAGE_KEYS]
        return cls(n[0], n[1], n[2], n[3], usd)

    @classmethod
    def of_run(cls, run: Run) -> Usage:
        """What the run row holds (NULL: 0)."""
        return cls(
            run.tokens_in or 0,
            run.tokens_out or 0,
            run.tokens_cache_read or 0,
            run.tokens_cache_write or 0,
            run.cost_usd or 0.0,
        )


# PER-387: called with the run and the change to its totals each time they change while a
# session works (and when a ``result`` settles them). The swarm engine reacts to its caps here.
UsageHook = Callable[[Run, Usage], None]

_ZERO = Usage()


class Meter:
    """One session's count, on top of the run's totals before it (``base``)."""

    def __init__(self, base: Usage = _ZERO, *, priced: bool = False) -> None:
        self.base = base
        self.priced = priced  # a cost is known (the run had one, or a result gave one)
        self._settled = _ZERO  # the turns settled by a result (their usage), and the cost
        self._pending: dict[str, Usage] = {}  # assistant responses since then, by message id
        self._unnamed = 0

    @classmethod
    def for_run(cls, run: Run) -> Meter:
        return cls(Usage.of_run(run), priced=run.cost_usd is not None)

    @property
    def session(self) -> Usage:
        """This session's count so far."""
        return self._settled + self._live()

    def _live(self) -> Usage:
        total = _ZERO
        for usage in self._pending.values():
            total += usage
        return total

    @property
    def total(self) -> Usage:
        """The run's totals: earlier sessions plus this one so far."""
        return self.base + self.session

    def feed(self, msg: Mapping[str, Any]) -> Usage | None:
        """Count one stream-json message; the change to the run's totals, or None when it
        changed nothing (not an assistant message or a result, no usage, or a block of a
        response already counted)."""
        before = self.session
        kind = msg.get("type")
        if kind == "assistant":
            message = _mapping(msg.get("message"))
            usage = None if message is None else _mapping(message.get("usage"))
            if message is None or usage is None:
                return None
            key = message.get("id")
            if not isinstance(key, str) or not key:
                self._unnamed += 1
                key = f"#{self._unnamed}"
            self._pending[key] = Usage.of(usage)
        elif kind == "result":
            usage = _mapping(msg.get("usage"))
            cost = _dollars(msg.get("total_cost_usd"))
            live = self._live()
            turn = live if usage is None else Usage.of(usage)
            if usage is not None and msg.get("is_error") is True:
                turn = _at_least(turn, live)
            self._settled += turn  # a turn's own usd is 0: the cost is set below
            self._pending.clear()
            if cost is not None:
                self.priced = True
                self._settled = replace(self._settled, usd=cost)
        else:
            return None
        delta = self.session - before
        return None if delta == _ZERO else delta

    def columns(self) -> dict[str, Any]:
        """The run columns for :attr:`total` (``runs.update``)."""
        t = self.total
        return {
            "tokens_in": t.tokens_in,
            "tokens_out": t.tokens_out,
            "tokens_cache_read": t.cache_read,
            "tokens_cache_write": t.cache_write,
            "cost_usd": t.usd if self.priced else None,
        }


def _at_least(a: Usage, b: Usage) -> Usage:
    """Each kind the larger of the two."""
    return Usage(max(a.tokens_in, b.tokens_in), max(a.tokens_out, b.tokens_out),
                 max(a.cache_read, b.cache_read), max(a.cache_write, b.cache_write))  # fmt: skip


def _mapping(value: object) -> Mapping[str, Any] | None:
    return cast(Mapping[str, Any], value) if isinstance(value, dict) else None


def _dollars(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0
