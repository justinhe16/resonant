"""A swarm's headline claims and their verdicts (PER-394). Pure.

Results records are the research repo's (``infra/results/schema.json``, PER-389): ``id``,
``claim``, ``command`` (run from ``cwd``, relative to the repo root), ``metric`` (``name`` and
``value``), ``status`` (``ok`` or ``failed``) and the rest. The schema allows no extra field, so
a record can't carry a "headline" flag: an explorer names its headline records in a file of the
swarm's ``results/`` folder whose name starts ``headline`` and ends ``.txt`` (one record id per
line; ``#`` starts a comment), which the collect step keeps even when several explorers wrote
one (``headline-R12.txt``). A swarm with no such file has every ``ok`` record as headline.

The verifier run reruns each headline record's ``command`` in a fresh worktree and writes what
it observed (``raw``: per id ``observed`` (the last ``metric=<number>`` line), ``exit_code`` and
``not_checkable``, a reason it couldn't rerun it). It is never shown the claimed value. The
verdict is code's, from the rerun alone: ``verified`` when the observed value matches the
claimed one (``math.isclose`` with ``REL_TOL``), ``failed_to_reproduce`` otherwise (with both
values; a rerun that gave no number fails too), ``not_checkable`` when it wasn't rerun.

``takeaways.md`` tags each finding ``[verified]``, ``[failed to reproduce]``, ``[not
checkable]`` or ``[from reading only]``. :func:`fix_tags` makes every tag agree with the
verdicts: a line that names a headline record gets that record's tag, and a line that claims a
rerun tag without naming one is ``[from reading only]``. The headline claims section
(:func:`headline_section`) is code-built from the verdicts.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from resonant.gate.codes import clean_external

Status = Literal["verified", "failed_to_reproduce", "not_checkable"]

REL_TOL = 1e-3  # a rerun within 0.1% of the claim reproduces it
ABS_TOL = 1e-9
HEADLINE_MAX = 30  # headline claims rerun at most
RECORD_MAX = 64 * 1024  # a results record's bytes
CLAIM_MAX = 300
WHY_MAX = 200
HEADLINE_FILE = re.compile(r"headline[\w.-]*\.txt")
TAG_WORDS: dict[str, str] = {
    "verified": "verified",
    "failed_to_reproduce": "failed to reproduce",
    "not_checkable": "not checkable",
}
READING = "from reading only"
HEADLINE_HEADING = "## Headline claims, checked by rerun"
_TAG = re.compile(r"\[(verified|failed to reproduce|not checkable|from reading only)\]", re.I)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}")
_ITEM = re.compile(r"^(\s*(?:[-*+]|\d{1,3}[.)])\s+)(.*)$")


def flat(text: str, limit: int) -> str:
    """One line of at most ``limit`` characters (for the swarm's files: control characters
    and line breaks become spaces; Markdown stays)."""
    line = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def said(text: str, limit: int) -> str:
    """One line of at most ``limit`` characters fit for the owner's thread: cleaned like any
    outside text (``clean_external``: no brackets, nothing that passes for an approval code),
    a leading verification tag kept."""
    m = _TAG.match(text.strip())
    tag, rest = (f"[{m.group(1).lower()}] ", text.strip()[m.end() :]) if m else ("", text)
    line = " ".join(clean_external(rest).split())
    line = tag + line
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class Record:
    id: str
    path: str  # its file, relative to the repo root
    claim: str
    command: str
    cwd: str
    metric: str
    value: float | None
    status: str
    agent: str
    duration_s: float


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def parse_record(text: str, path: str) -> Record | None:
    """A results record, or None when it isn't one (bad JSON, a missing or mistyped field,
    an id that isn't a plain name)."""
    if len(text.encode()) > RECORD_MAX:
        return None
    try:
        raw: Any = json.loads(text)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    d = cast(dict[str, Any], raw)
    rid, claim, command, cwd = d.get("id"), d.get("claim"), d.get("command"), d.get("cwd")
    metric: Any = d.get("metric")
    if not (isinstance(rid, str) and _ID.fullmatch(rid)) or not isinstance(metric, dict):
        return None
    m = cast(dict[str, Any], metric)
    name = m.get("name")
    if not isinstance(claim, str) or not isinstance(name, str):
        return None
    status = d.get("status")
    agent = d.get("agent")
    return Record(
        id=rid,
        path=path,
        claim=flat(claim, CLAIM_MAX),
        command=command if isinstance(command, str) else "",
        cwd=cwd if isinstance(cwd, str) and cwd else ".",
        metric=flat(name, 80),
        value=_num(m.get("value")),
        status=status if isinstance(status, str) else "",
        agent=agent if isinstance(agent, str) else "",
        duration_s=_num(d.get("duration_s")) or 0.0,
    )


def headline_ids(texts: Iterable[str]) -> list[str]:
    """The record ids the headline files name, in order, each once."""
    seen: dict[str, None] = {}
    for text in texts:
        for line in text.splitlines():
            word = line.split("#", 1)[0].strip()
            if word and _ID.fullmatch(word):
                seen.setdefault(word, None)
    return list(seen)


def headline(records: Sequence[Record], named: Sequence[str]) -> list[Record]:
    """The headline records: those named (in that order, ``ok`` ones only), else every
    ``ok`` record; at most ``HEADLINE_MAX``, each id once."""
    by_id: dict[str, Record] = {}
    for r in records:
        by_id.setdefault(r.id, r)
    if named:
        picked = [by_id[i] for i in named if i in by_id and by_id[i].status == "ok"]
    else:
        picked = [r for r in by_id.values() if r.status == "ok"]
    return picked[:HEADLINE_MAX]


@dataclass(frozen=True)
class Verdict:
    id: str
    record: str
    claim: str
    metric: str
    claimed: float | None
    observed: float | None
    status: Status
    why: str | None = None

    @property
    def tag(self) -> str:
        return TAG_WORDS[self.status]

    def json(self) -> dict[str, Any]:
        return {"id": self.id, "record": self.record, "claim": self.claim,
                "metric": self.metric, "claimed": self.claimed, "observed": self.observed,
                "status": self.status, "why": self.why}  # fmt: skip


def precheck(r: Record, seconds_left: float | None) -> str | None:
    """Why a headline record can't be rerun before the verifier is asked, or None."""
    if not r.command.strip():
        return "it has no command"
    if r.value is None:
        return "it records no metric value"
    if seconds_left is not None and r.duration_s * 1.5 > seconds_left:
        return "its run is longer than the verifier's time limit"
    return None


def _entries(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    items = cast(dict[str, Any], raw).get("results")
    out: dict[str, dict[str, Any]] = {}
    for item in cast(list[Any], items) if isinstance(items, list) else []:
        if isinstance(item, dict):
            e = cast(dict[str, Any], item)
            rid = e.get("id")
            if isinstance(rid, str):
                out.setdefault(rid, e)
    return out


def parse_raw(text: str | None) -> dict[str, dict[str, Any]] | None:
    """The verifier's file (``{"results": [{"id", "observed", "exit_code",
    "not_checkable"}]}``) by id, or None when it wrote none that parses."""
    if text is None:
        return None
    try:
        raw: Any = json.loads(text)
    except ValueError:
        return None
    return _entries(raw) if isinstance(raw, dict) else None


def judge(
    records: Sequence[Record],
    raw: Mapping[str, Mapping[str, Any]] | None,
    *,
    skipped: str | None = None,
    prechecked: Mapping[str, str] | None = None,
) -> list[Verdict]:
    """Each headline record's verdict, from the rerun alone (module docstring). ``skipped``:
    verification didn't run (why); ``prechecked``: records not given to the verifier (why)."""
    out: list[Verdict] = []
    for r in records:

        def verdict(status: Status, observed: float | None = None, why: str | None = None,
                    r: Record = r) -> Verdict:  # fmt: skip
            return Verdict(r.id, r.path, r.claim, r.metric, r.value, observed, status,
                           None if why is None else flat(why, WHY_MAX))  # fmt: skip

        pre = (prechecked or {}).get(r.id)
        if skipped is not None:
            out.append(verdict("not_checkable", why=skipped))
        elif pre is not None:
            out.append(verdict("not_checkable", why=pre))
        elif raw is None:
            out.append(verdict("not_checkable", why="the verifier wrote no results"))
        elif (e := raw.get(r.id)) is None:
            out.append(verdict("not_checkable", why="the verifier didn't rerun it"))
        elif isinstance(nc := e.get("not_checkable"), str) and nc.strip():
            out.append(verdict("not_checkable", why=nc))
        elif (seen := _num(e.get("observed"))) is None:
            code = e.get("exit_code")
            how = f" (exit {code})" if isinstance(code, int) and not isinstance(code, bool) else ""
            out.append(verdict("failed_to_reproduce", why=f"the rerun gave no metric{how}"))
        elif r.value is not None and math.isclose(seen, r.value, rel_tol=REL_TOL,
                                                  abs_tol=ABS_TOL):  # fmt: skip
            out.append(verdict("verified", seen))
        else:
            out.append(verdict("failed_to_reproduce", seen))
    return out


def verification_json(
    code: str, folder: str, verdicts: Sequence[Verdict], *, skipped: str | None, at: datetime
) -> str:
    """``verification.json``: the swarm, when, why it was skipped (or null), and each
    headline claim's verdict."""
    doc = {
        "swarm": code,
        "folder": folder,
        "checked_at": at.isoformat(),
        "skipped": skipped,
        "rule": f"rerun of each headline record's command; verified within rel_tol {REL_TOL}",
        "claims": [v.json() for v in verdicts],
    }
    return json.dumps(doc, indent=2) + "\n"


def _value(v: float | None) -> str:
    return "none" if v is None else f"{v:g}"


def claim_line(v: Verdict) -> str:
    """``[failed to reproduce] <claim> (record `id`: val_loss claimed 0.31, rerun 0.45)``"""
    if v.status == "verified":
        detail = f"{v.metric} {_value(v.claimed)}, rerun {_value(v.observed)}"
    elif v.status == "failed_to_reproduce":
        detail = f"{v.metric} claimed {_value(v.claimed)}, rerun {_value(v.observed)}"
        if v.why:
            detail += f"; {v.why}"
    else:
        detail = v.why or "not rerun"
    return f"[{v.tag}] {v.claim} (record `{v.id}`: {detail})"


def headline_section(verdicts: Sequence[Verdict], skipped: str | None = None) -> str:
    """The code-built section of ``takeaways.md``: every headline claim with its verdict."""
    lines = [HEADLINE_HEADING, ""]
    if skipped:
        lines += [f"Verification was skipped: {skipped}.", ""]
    if not verdicts:
        lines.append("No headline results records, so nothing was rerun.")
    lines += [f"- {claim_line(v)}" for v in verdicts]
    return "\n".join(lines) + "\n"


def _mentions(line: str, ids: Sequence[str]) -> list[str]:
    found: list[tuple[int, str]] = []
    for i in ids:
        m = re.search(rf"(?<![\w.-]){re.escape(i)}(?![\w-]|\.\w)", line)
        if m is not None:
            found.append((m.start(), i))
    return [i for _, i in sorted(found)]


def _without_section(md: str, heading: str) -> str:
    """``md`` without the section under ``heading`` (to its next ``## ``)."""
    out: list[str] = []
    skipping = False
    for line in md.splitlines():
        if line.strip().lower() == heading.lower():
            skipping = True
            continue
        if skipping and line.startswith("## "):
            skipping = False
        if not skipping:
            out.append(line)
    return "\n".join(out)


def fix_tags(md: str, verdicts: Sequence[Verdict]) -> str:
    """``takeaways.md`` with every tag agreeing with the verdicts (module docstring), a
    missing tag added to each finding, and the code-built headline section in place of any
    the model wrote (before ``## Findings``, or at the end)."""
    by_id = {v.id: v for v in verdicts}
    ids = sorted(by_id, key=len, reverse=True)  # a longer id first: ``r1-b`` before ``r1``
    text = _without_section(md, HEADLINE_HEADING)
    out: list[str] = []
    section = ""
    for line in text.splitlines():
        if line.startswith("## "):
            section = line[3:].strip().lower()
        named = _mentions(line, ids)
        right = by_id[named[0]].tag if named else READING
        if _TAG.search(line):
            line = _TAG.sub(f"[{right}]", line)
        elif section.startswith("findings") and (m := _ITEM.match(line)):
            line = f"{m.group(1)}[{right}] {m.group(2)}"
        out.append(line)
    body = "\n".join(out).rstrip() + "\n"
    block = headline_section(verdicts)
    lines = body.splitlines()
    for n, line in enumerate(lines):
        if line.strip().lower().startswith("## findings"):
            return "\n".join([*lines[:n], block.rstrip(), "", *lines[n:]]) + "\n"
    return body + "\n" + block


def top_findings(md: str, verdicts: Sequence[Verdict], n: int = 3) -> list[str]:
    """The ``n`` strongest findings with their tags: the first items of ``## Findings``, else
    the headline claims, verified ones first."""
    found: list[str] = []
    section = ""
    for line in md.splitlines():
        if line.startswith("## "):
            section = line[3:].strip().lower()
            continue
        if section.startswith("findings") and (m := _ITEM.match(line)):
            found.append(flat(m.group(2), 220))
            if len(found) == n:
                return found
    if found:
        return found
    order: dict[str, int] = {"verified": 0, "not_checkable": 1, "failed_to_reproduce": 2}
    ranked = sorted(verdicts, key=lambda v: order[v.status])
    return [flat(f"[{v.tag}] {v.claim}", 220) for v in ranked[:n]]
