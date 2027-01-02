"""A finished swarm's commits and its push checks (PER-394), in the daemon's bare mirror.

Everything here is git plumbing through a ``GitRunner`` bound to the research repo's mirror
(``runner.mirror_dir``): ``ls-tree``, ``diff --raw``, ``cat-file``, ``hash-object``, ``mktree``
and ``commit-tree``. Nothing checks out a tree or runs in a worktree, so nothing a member wrote
(a filter, a hook, an attribute) ever runs as the daemon, and what is checked is what is pushed.

Collect (:func:`collect`): each member's branch (``swarm/<G>/<R>``) against its merge base
with ``main``, in run order. A path under the swarm's folder goes to the swarm's files, any other
to the infra changes (``swarm/<G>/infra``, a PR for the owner), except ``swarms/INDEX.md``
(the swarm's one line is code's), submodules and symlinks, which are dropped. When two members
wrote the same path differently, the first keeps it and the later one's file is kept beside it
with its run code as a suffix (``notes-R12.md``); a deletion never wins over another member's write.

Compose (:func:`compose`): ``main``'s tree without the swarm's folder, plus the swarm's files,
plus (when given) its INDEX line appended to ``main``'s ``swarms/INDEX.md``, as one commit on
``main``. A moved ``main`` is "rebased" by composing again on it: folders never overlap, and the
INDEX line is appended to whatever the index then holds.

Checks (:func:`check_push`), on the composed commit against ``main``: every changed path is in
the swarm's folder or is ``swarms/INDEX.md`` changed by exactly one appended line; no file over
``MAX_FILE`` bytes; no symlink or submodule; and no secret in any new file (a known value, in any
form the redactor knows, or a token-shaped string). Each problem names its file.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from resonant.runner.checks import ZERO_SHA, CheckFailed, GitError, GitRunner, has_secret, parse_raw
from resonant.swarm.export import INDEX_FILE, add_row

MAX_FILE = 5 * 1024 * 1024  # a file the swarm publishes
MAX_TREE_OUT = 64 * 1024 * 1024  # ``ls-tree -r`` of the whole repo
_SHA = re.compile(r"[0-9a-f]{40}")
# fixed-shape credentials (the relay's family, redact.SECRET_SQL_FAMILY, in Python)
_SHAPES = re.compile(
    r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}|xox[abprse]-[A-Za-z0-9-]{10,}|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}|glpat-[A-Za-z0-9_-]{20,}|npm_[A-Za-z0-9]{36}"
    r"|lin_api_[A-Za-z0-9]{20,}|sb_secret_[A-Za-z0-9_-]{10,})"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY"
)

Kind = Literal["blob", "tree", "commit"]


@dataclass(frozen=True)
class Entry:
    mode: str  # 100644, 100755, 120000 (symlink), 160000 (submodule)
    sha: str

    @property
    def kind(self) -> Kind:
        return "commit" if self.mode == "160000" else "blob"


@dataclass
class Collected:
    files: dict[str, Entry] = field(default_factory=dict[str, Entry])  # in the folder
    infra: dict[str, Entry | None] = field(default_factory=dict[str, Entry | None])  # None: gone
    conflicts: list[str] = field(default_factory=list[str])  # the suffixed copies kept
    dropped: list[str] = field(default_factory=list[str])  # "<path> (<run>): <why>"
    skipped: list[str] = field(default_factory=list[str])  # branches that couldn't be read


@dataclass(frozen=True)
class Problem:
    path: str
    why: str

    def __str__(self) -> str:
        return f"{self.path} {self.why}"


async def rev(git: GitRunner, ref: str) -> str | None:
    """The commit ``ref`` names in the mirror, or None."""
    try:
        out = await git("rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
    except GitError:
        return None
    sha = out.decode().strip()
    return sha if _SHA.fullmatch(sha) else None


async def tree_of(git: GitRunner, commit: str) -> dict[str, Entry]:
    """Every file of ``commit``'s tree, by path."""
    out = await git("ls-tree", "-r", "-z", "--full-tree", commit, max_out=MAX_TREE_OUT)
    entries: dict[str, Entry] = {}
    for item in out.split(b"\0"):
        if not item:
            continue
        meta, _, path = item.partition(b"\t")
        parts = meta.decode().split(" ")
        if len(parts) != 3 or not _SHA.fullmatch(parts[2]):
            raise CheckFailed("git's tree listing couldn't be read")
        entries[path.decode(errors="surrogateescape")] = Entry(parts[0], parts[2])
    return entries


async def read_blob(git: GitRunner, sha: str, limit: int) -> bytes | None:
    """A blob's bytes, or None when it is over ``limit`` bytes or isn't a blob."""
    try:
        kind = (await git("cat-file", "-t", sha)).decode().strip()
        if kind != "blob":
            return None
        size = int((await git("cat-file", "-s", sha)).decode().strip())
    except (GitError, ValueError):
        return None
    if size > limit:
        return None
    return await git("cat-file", "blob", sha, max_out=limit + 1)


async def hash_blob(git: GitRunner, data: bytes) -> str:
    """Write ``data`` as a blob into the mirror: its sha."""
    sha = (await git("hash-object", "-w", "--stdin", stdin=data)).decode().strip()
    if not _SHA.fullmatch(sha):
        raise CheckFailed("git couldn't store a file")
    return sha


def suffixed(path: str, code: str) -> str:
    """``a/notes.md`` -> ``a/notes-R12.md`` (``a/Makefile`` -> ``a/Makefile-R12``)."""
    head, _, name = path.rpartition("/")
    stem, dot, ext = name.rpartition(".")
    new = f"{stem}-{code}.{ext}" if dot and stem else f"{name}-{code}"
    return f"{head}/{new}" if head else new


async def collect(
    git: GitRunner, main: str, folder: str, branches: Sequence[tuple[str, str]]
) -> Collected:
    """Each member branch ``(run code, commit)`` onto the swarm's files and the infra
    changes (module docstring). ``folder`` ends with ``/``."""
    got = Collected()
    base = await tree_of(git, main)
    got.files = {p: e for p, e in base.items() if p.startswith(folder)}
    owner: dict[str, str] = {}
    for code, head in branches:
        try:
            span = f"{main}...{head}"
            raw = await git("diff", "--raw", "-z", "--no-renames", "--no-abbrev", span)
            changes = parse_raw(raw)
        except (GitError, CheckFailed):
            got.skipped.append(code)
            continue
        for c in changes:
            path = c.path
            new = None if c.new_sha == ZERO_SHA else Entry(c.new_mode, c.new_sha)
            if c.new_mode == "160000":
                got.dropped.append(f"{path} ({code}): a submodule")
                continue
            if c.new_mode == "120000":  # never in a worktree a later run (the synthesis) reads
                got.dropped.append(f"{path} ({code}): a symlink")
                continue
            if path == INDEX_FILE:
                got.dropped.append(f"{path} ({code}): the index line is Resonant's")
                continue
            inside = path.startswith(folder)
            current = got.files.get(path) if inside else got.infra.get(path, base.get(path))
            if path in owner and owner[path] != code and current != new:
                if new is None:  # another member's write stays
                    continue
                alt = suffixed(path, code)
                if inside:
                    got.files[alt] = new
                else:
                    got.infra[alt] = new
                got.conflicts.append(alt)
                continue
            owner[path] = code
            if inside:
                if new is None:
                    got.files.pop(path, None)
                else:
                    got.files[path] = new
            else:
                got.infra[path] = new
    got.infra = {p: e for p, e in got.infra.items() if e != base.get(p)}
    return got


@dataclass
class _Dir:
    files: dict[str, Entry] = field(default_factory=dict[str, Entry])
    dirs: dict[str, _Dir] = field(default_factory=dict[str, "_Dir"])


async def write_tree(git: GitRunner, entries: Mapping[str, Entry]) -> str:
    """The tree of ``entries`` (path -> file), written into the mirror: its sha. A path that
    is both a file and a directory raises ``CheckFailed``."""
    root = _Dir()
    for path, e in entries.items():
        parts = path.split("/")
        node = root
        for part in parts[:-1]:
            if part in node.files:
                raise CheckFailed(f"{path} is under a file")
            node = node.dirs.setdefault(part, _Dir())
        if parts[-1] in node.dirs:
            raise CheckFailed(f"{path} is a directory and a file")
        node.files[parts[-1]] = e

    async def mk(node: _Dir) -> str:
        lines: dict[str, bytes] = {}
        for name, child in node.files.items():
            lines[name] = f"{child.mode} {child.kind} {child.sha}\t{name}".encode(
                errors="surrogateescape")  # fmt: skip
        for name, sub in node.dirs.items():
            sha = await mk(sub)
            lines[name] = f"040000 tree {sha}\t{name}".encode(errors="surrogateescape")
        data = b"".join(lines[n] + b"\0" for n in sorted(lines))
        sha = (await git("mktree", "-z", stdin=data)).decode().strip()
        if not _SHA.fullmatch(sha):
            raise CheckFailed("git couldn't write a tree")
        return sha

    return await mk(root)


async def commit(git: GitRunner, tree: str, parent: str, message: str) -> str:
    sha = (await git("commit-tree", tree, "-p", parent, "-m", message)).decode().strip()
    if not _SHA.fullmatch(sha):
        raise CheckFailed("git couldn't write a commit")
    return sha


async def index_text(git: GitRunner, main: str) -> str:
    """``main``'s ``swarms/INDEX.md`` ("" when it has none)."""
    e = (await tree_of(git, main)).get(INDEX_FILE)
    if e is None:
        return ""
    data = await read_blob(git, e.sha, MAX_FILE)
    return "" if data is None else data.decode(errors="replace")


async def compose(
    git: GitRunner,
    main: str,
    folder: str,
    files: Mapping[str, Entry],
    message: str,
    *,
    row: str | None = None,
) -> str:
    """One commit on ``main``: its tree without ``folder``, plus ``files`` (full paths under
    ``folder``), plus ``row`` appended to ``swarms/INDEX.md`` when given."""
    tree = await tree_of(git, main)
    entries = {p: e for p, e in tree.items() if not p.startswith(folder)}
    entries.update({p: e for p, e in files.items() if p.startswith(folder)})
    if row is not None and not has_row(old := await index_text(git, main), row):
        text = add_row(old, row)
        entries[INDEX_FILE] = Entry("100644", await hash_blob(git, text.encode()))
    return await commit(git, await write_tree(git, entries), main, message)


async def compose_infra(
    git: GitRunner, main: str, changes: Mapping[str, Entry | None], message: str
) -> str:
    """One commit on ``main`` with the members' changes outside the swarm's folder."""
    entries = dict(await tree_of(git, main))
    for path, e in changes.items():
        if e is None:
            entries.pop(path, None)
        else:
            entries[path] = e
    return await commit(git, await write_tree(git, entries), main, message)


def has_row(index: str, row: str) -> bool:
    """``index`` already has ``row``'s link (a push that landed before a retry)."""
    link = row.rstrip(" |").rsplit("| ", 1)[-1]
    return any(line.rstrip().endswith(f"{link} |") for line in index.splitlines())


def one_line_added(old: str, new: str) -> bool:
    """``new`` is ``old`` (with a final newline added if it had none) plus exactly one
    non-empty line."""
    if old and not old.endswith("\n"):
        old += "\n"
    if not new.startswith(old):
        return False
    rest = new[len(old) :]
    return rest.endswith("\n") and rest.count("\n") == 1 and bool(rest.strip())


def secret_in(values: Iterable[str], text: str) -> bool:
    """A known secret (any form the redactor knows) or a token-shaped string in ``text``."""
    return bool(_SHAPES.search(text)) or has_secret(values, text)


async def check_push(
    git: GitRunner, main: str, head: str, folder: str, secrets: Iterable[str]
) -> list[Problem]:
    """What stops ``head`` going onto ``main`` (module docstring); empty: it may."""
    values = [v for v in secrets if v]
    problems: list[Problem] = []
    parent = await rev(git, f"{head}^")
    if parent != main:
        return [Problem(head[:7], "isn't one commit on main")]
    net = parse_raw(await git("diff", "--raw", "-z", "--no-renames", "--no-abbrev", main, head))
    for e in net:
        if e.path == INDEX_FILE:
            old = b"" if e.old_sha == ZERO_SHA else await read_blob(git, e.old_sha, MAX_FILE)
            new = b"" if e.new_sha == ZERO_SHA else await read_blob(git, e.new_sha, MAX_FILE)
            if (
                old is None
                or new is None
                or not one_line_added(old.decode(errors="replace"), new.decode(errors="replace"))
            ):
                problems.append(Problem(e.path, "changes more than the swarm's one line"))
            continue
        if not e.path.startswith(folder):
            problems.append(Problem(e.path, "is outside the swarm's folder"))
            continue
        if e.new_sha == ZERO_SHA:
            continue
        if "160000" in (e.old_mode, e.new_mode):
            problems.append(Problem(e.path, "is a submodule"))
            continue
        if e.new_mode == "120000":
            problems.append(Problem(e.path, "is a symlink"))
            continue
        try:
            size = int((await git("cat-file", "-s", e.new_sha)).decode().strip())
        except ValueError:
            problems.append(Problem(e.path, "couldn't be read"))
            continue
        if size > MAX_FILE:
            problems.append(Problem(e.path, f"is over 5 MB ({size // (1024 * 1024)} MB)"))
            continue
        data = await read_blob(git, e.new_sha, MAX_FILE)
        if data is None:
            problems.append(Problem(e.path, "couldn't be read"))
        elif secret_in(values, data.decode(errors="replace")):
            problems.append(Problem(e.path, "holds a secret"))
    return problems
