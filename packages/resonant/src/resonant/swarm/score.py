"""A tournament's scoring (PER-395): done by the engine, never by an agent.

For one candidate (``Job``), :class:`TreeScorer`:

1. builds a scoring tree in the swarm's scoring run dir (``ClaudeRunner.score_dir``):
   the research repo's ``infra/experiments/run.py`` and ``infra/results/`` from ``main`` (the
   commit the swarm's first scoring saw, so every candidate is scored alike), and a copy of
   the candidate's folder from its author's worktree at ``swarms/<slug>/candidates/<id>/``
   (no symlinks, at most ``FILES_MAX`` files and ``BYTES_MAX`` bytes);
2. anti-gaming: the files the scoring command names (words of it that are paths on ``main``)
   and the owner's held-out paths (``holdout=``) are copied from ``main`` into the candidate's
   folder, over anything there. A candidate whose folder already held one of them with other
   content changed it: it is disqualified, with the path as the reason. ``experiment.toml``
   and ``_score.py`` (the wrapper that turns the command's ``{"score": n}`` line into
   ``metric=n``) are Resonant's and are always written over;
3. snapshots the folder as it will be scored (the swarm publishes the snapshots and the
   verifier reruns the winner from one), with its diff from its first parent's snapshot;
4. runs ``run.py`` on it ``runs`` times (``score_runs=``), each under the thin guard
   (``ClaudeRunner.run_guarded``) with the time limit the engine gives, and keeps every
   results record ``run.py`` wrote (``results/<id>.json``); the score is the mean. A run that
   failed, timed out or printed no score fails the candidate. ``usd`` the command's JSON line
   carries (summed over the runs) is what its paid calls cost: the engine adds it to the swarm
   as a ``spend`` record.

What is kept (records, logs, snapshots) goes to the swarm's tournament folder
(``ClaudeRunner.tournament_dir``), which the thin guard denies every session, members and
scoring commands alike; a record is read from the path ``run.py`` itself prints, never found by
listing a folder the command could write to.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import importlib.machinery
import json
import logging
import math
import os
import re
import shlex
import shutil
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from resonant.runner.checks import GitError
from resonant.runner.workspace import RunnerError
from resonant.sandbox import SandboxError
from resonant.store import repos as repo_store
from resonant.swarm import publish
from resonant.swarm.archs.tournament import clean_path

if TYPE_CHECKING:
    from resonant.runners.claude import ClaudeRunner

log = logging.getLogger(__name__)

RUN_PY = "infra/experiments/run.py"
RESULTS_DIR = "infra/results/"
WRAPPER = "_score.py"
EXPERIMENT = "experiment.toml"
OWNED = (WRAPPER, EXPERIMENT)  # Resonant's files in every scored folder
FILES_MAX = 500  # files in a candidate's folder
BYTES_MAX = 20 * 1024 * 1024  # ... and bytes in all
FILE_MAX = 5 * 1024 * 1024  # one file (the publish limit)
PROTECTED_MAX = 200  # files the protected paths hold on main
INFRA_MAX = 1024 * 1024
LOG_MAX = 1024 * 1024  # a run's log copied with its record
DIFF_MAX = 4000
DIFF_FILE_MAX = 200 * 1024  # a text file compared for the diff
GRACE_S = 30.0  # run.py's own overhead on top of the command's time limit

Outcome = Literal["scored", "failed", "disqualified"]

WRAPPER_TEXT = '''"""Resonant's scoring wrapper (PER-395): runs the swarm's scoring command here and
prints the score as `metric=<number>` for infra/experiments/run.py. Written by Resonant; a
candidate's own copy is replaced."""
import json
import subprocess
import sys

CMD = {cmd}
proc = subprocess.run(CMD, shell=True, stdout=subprocess.PIPE)
out = proc.stdout.decode(errors="replace")
sys.stdout.write(out)
score = None
count = 0
for line in out.splitlines():
    line = line.strip()
    if not line.startswith("{{"):
        continue
    try:
        got = json.loads(line)
    except ValueError:
        continue
    value = got.get("score") if isinstance(got, dict) else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        score = float(value)
        count += 1
if proc.returncode != 0:
    sys.exit(proc.returncode)
if score is None or count > 1:
    print('not exactly one {{"score": <number>}} line', file=sys.stderr)
    sys.exit(0)  # no metric line: run.py records the run as failed
print("metric=%r" % score)
'''


@dataclass(frozen=True)
class Job:
    """One candidate to score. ``timeout_s`` is each run's limit (the engine's: at most
    ``score_timeout_s`` and the swarm's time left); ``main`` the commit to score against (None:
    the research repo's ``main`` now)."""

    swarm: str
    slug: str
    cid: str
    author: str
    workspace: str | None
    parent: str | None
    score_cmd: str
    holdout: tuple[str, ...]
    runs: int
    timeout_s: float
    dir: Path
    direction: str = "max"
    main: str | None = None


@dataclass
class Result:
    status: Outcome
    scores: list[float] = field(default_factory=list[float])
    why: str | None = None
    records: list[str] = field(default_factory=list[str])
    diff: str | None = None
    usd: float = 0.0
    main: str | None = None
    seconds: float = 0.0

    @property
    def score(self) -> float | None:
        return None if not self.scores else math.fsum(self.scores) / len(self.scores)

    def json(self) -> dict[str, Any]:
        return {"status": self.status, "scores": self.scores, "score": self.score,
                "why": self.why, "records": self.records, "diff": self.diff, "usd": self.usd,
                "main": self.main, "seconds": round(self.seconds, 3)}  # fmt: skip


class Scorer(Protocol):
    async def score(self, job: Job) -> Result: ...


class _Refused(Exception):
    """The candidate can't be scored (why), or is disqualified (``dq``)."""

    def __init__(self, why: str, *, dq: bool = False) -> None:
        super().__init__(why)
        self.why = why
        self.dq = dq


# --- pure helpers ----------------------------------------------------------------------------


def command_paths(cmd: str, files: Sequence[str]) -> list[str]:
    """The words of ``cmd`` that are files (or folders) on ``main`` (``files``: its paths):
    they are part of the scoring command, so they are copied from ``main`` like held-out
    paths."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        words = cmd.split()
    have = set(files)
    dirs = {p.rsplit("/", i)[0] for p in files for i in range(1, p.count("/") + 1)}
    out: list[str] = []
    for word in words:
        for part in word.split("=")[-1:]:
            p = clean_path(part)
            if p is not None and (p in have or p in dirs) and p not in out:
                out.append(p)
    return out


def under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def experiment_toml(cid: str, swarm: str, direction: str, timeout_s: float) -> str:
    claim = f"candidate {cid} of swarm {swarm} scores this ({direction} is better)"
    # -I: the wrapper never imports from the candidate's folder (a json.py of its own)
    return (f"command = {json.dumps('python3 -I ' + WRAPPER)}\nclaim = {json.dumps(claim)}\n"
            f'metric = "score"\ntimeout_s = {max(1.0, timeout_s):.1f}\n')  # fmt: skip


def wrapper_text(cmd: str) -> str:
    return WRAPPER_TEXT.format(cmd=json.dumps(cmd))


def score_line(stdout: str) -> dict[str, Any] | None:
    """The last ``{"score": <number>, ...}`` line a run printed."""
    found: dict[str, Any] | None = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            got: Any = json.loads(line)
        except ValueError:
            continue
        if isinstance(got, dict) and isinstance(cast(dict[str, Any], got).get("score"),
                                                int | float):  # fmt: skip
            found = cast(dict[str, Any], got)
    return found


def usd_of(line: Mapping[str, Any] | None) -> float:
    v = None if line is None else line.get("usd")
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v) or v < 0:
        return 0.0
    return float(v)


def why_failed(rec: Mapping[str, Any]) -> str:
    error = rec.get("error")
    text = error if isinstance(error, str) and error else "its run failed"
    if text.startswith("no `metric"):
        return 'it printed no {"score": <number>} line'
    return text


# --- files -----------------------------------------------------------------------------------


def copy_candidate(src: Path, dst: Path) -> None:
    """The candidate's folder into ``dst`` (made fresh): plain files and folders only."""
    if src.is_symlink() or not src.is_dir():
        raise _Refused("its folder isn't there" if not src.exists() else "its folder isn't one")
    count = size = 0
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    for root, dirs, names in os.walk(src, followlinks=False):
        base = Path(root)
        rel = base.relative_to(src)
        for d in dirs:
            if (base / d).is_symlink():
                raise _Refused(f"it holds a symlink ({(rel / d).as_posix()})")
            (dst / rel / d).mkdir()
        for name in names:
            path = base / name
            if path.is_symlink():
                raise _Refused(f"it holds a symlink ({(rel / name).as_posix()})")
            if not path.is_file():
                raise _Refused(f"it holds something that isn't a file ({(rel / name).as_posix()})")
            n = path.stat().st_size
            count, size = count + 1, size + n
            if n > FILE_MAX or count > FILES_MAX or size > BYTES_MAX:
                raise _Refused(f"its folder is too big (at most {FILES_MAX} files, "
                               f"{BYTES_MAX // (1024 * 1024)} MB, {FILE_MAX // (1024 * 1024)} "
                               "MB a file)")  # fmt: skip
            shutil.copyfile(path, dst / rel / name)


def source_dir(workspace: str | None, rel: str) -> Path:
    """The candidate's folder in its author's worktree, never outside it."""
    if workspace is None:
        raise _Refused("its author's worktree is gone")
    try:
        root = Path(workspace).resolve(strict=True)
    except OSError:
        raise _Refused("its author's worktree is gone") from None
    path = root / rel
    try:
        real = path.resolve(strict=True)
    except OSError:
        raise _Refused("its folder isn't there") from None
    if not real.is_relative_to(root) or real != path.absolute():
        raise _Refused("its folder is a symlink")
    return path


def importable(path: Path) -> bool:
    """A name Python could import from the folder it is in: a module file of any kind it
    loads (``.py``, ``.pyc``, ``.so``, ... every ``importlib.machinery.all_suffixes()``), or a
    folder named like a package (a regular one, or a namespace portion)."""
    if path.is_dir() and not path.is_symlink():
        return path.name.isidentifier()
    return any(path.name.endswith(sfx) for sfx in importlib.machinery.all_suffixes())


def shadowing(folder: Path, protected: Mapping[str, bytes], dirs: Sequence[str]) -> str | None:
    """What the candidate added that would run as part of the scorer, or None: a file inside
    a protected folder that main doesn't have (``dirs``: the protected folders), or, beside a
    protected Python file, anything importable that main doesn't put there (Python puts the
    script's own folder first on ``sys.path``, so a ``json.pyc``, a ``numpy.py`` or a
    ``pandas/`` there would be the scorer's own import, whatever its name)."""
    for d in dirs:
        base = folder / d
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            rel = path.relative_to(folder).as_posix()
            if (path.is_file() or path.is_symlink()) and rel not in protected:
                return f"added {rel}"
    seen: set[Path] = set()
    for rel in protected:
        if not rel.endswith(".py"):
            continue
        base = (folder / rel).parent
        if base in seen or not base.is_dir():
            continue
        seen.add(base)
        for path in sorted(base.iterdir()):
            got = path.relative_to(folder).as_posix()
            if got in protected or any(p.startswith(got + "/") for p in protected):
                continue  # main's own file, or a folder main's files are in
            if path.name in OWNED:
                continue  # Resonant's own, written over
            if importable(path):
                return f"added {got} beside the scorer"
    return None


def overlay(folder: Path, protected: Mapping[str, bytes]) -> str | None:
    """Write each protected file (path under the candidate's folder -> main's bytes) over
    the folder; the first one the folder already held with other content (it was changed:
    disqualified), else None."""
    changed: str | None = None
    for rel, data in protected.items():
        path = folder / rel
        if path.is_symlink() or path.is_dir():
            changed = changed or rel
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        elif path.is_file() and path.read_bytes() != data:
            changed = changed or rel
        for up in [path.parent, *path.parent.parents]:
            if up == folder:
                break
            if up.is_symlink() or (up.exists() and not up.is_dir()):
                changed = changed or rel
                up.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return changed


def _texts(root: Path, skip: Sequence[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if not root.is_dir():
        return out
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink() or not path.is_file() or rel in skip:
            continue
        if path.stat().st_size > DIFF_FILE_MAX:
            out[rel] = [f"<{path.stat().st_size} bytes>\n"]
            continue
        try:
            out[rel] = path.read_text(encoding="utf-8").splitlines(keepends=True)
        except (UnicodeDecodeError, OSError):
            out[rel] = ["<binary>\n"]
    return out


def diff_of(old: Path, new: Path, skip: Sequence[str] = OWNED) -> str:
    """A unified diff from ``old`` to ``new`` (text files; at most ``DIFF_MAX``)."""
    a, b = _texts(old, skip), _texts(new, skip)
    chunks: list[str] = []
    for rel in sorted(set(a) | set(b)):
        if a.get(rel) == b.get(rel):
            continue
        chunks += difflib.unified_diff(a.get(rel, []), b.get(rel, []), f"a/{rel}", f"b/{rel}",
                                       n=2)  # fmt: skip
    text = "".join(c if c.endswith("\n") else c + "\n" for c in chunks)
    return text if len(text) <= DIFF_MAX else text[: DIFF_MAX - 20] + "\n… (diff cut)\n"


def snapshot_dir(tdir: Path, slug: str) -> Path:
    return tdir / "swarms" / slug / "candidates"


def results_dir(tdir: Path, slug: str) -> Path:
    return tdir / "swarms" / slug / "results"


# --- the scorer ------------------------------------------------------------------------------


class TreeScorer:
    """:class:`Scorer` through the Claude runner: the research repo's mirror for ``main``,
    ``run_guarded`` for the runs (module docstring)."""

    def __init__(
        self, conn: sqlite3.Connection, runner: Callable[[], ClaudeRunner | None], repo: str
    ) -> None:
        self.conn = conn
        self._runner = runner
        self.repo = repo

    async def score(self, job: Job) -> Result:
        start = time.monotonic()
        try:
            res = await self._score(job)
        except _Refused as e:
            res = Result("disqualified" if e.dq else "failed", why=e.why)
        except (GitError, RunnerError, SandboxError, OSError, ValueError) as e:
            log.warning("tournament scoring failed", extra={"swarm": job.swarm, "cand": job.cid,
                                                           "error": str(e)[:300]})  # fmt: skip
            res = Result("failed", why=f"Resonant couldn't score it ({str(e)[:160]})")
        finally:
            runner = self._runner()
            if runner is not None:
                tree = runner.score_dir(job.swarm) / "trees" / job.cid
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(shutil.rmtree, tree, True)
        res.seconds = time.monotonic() - start
        return res

    async def _score(self, job: Job) -> Result:
        runner = self._runner()
        repo = repo_store.find(self.conn, self.repo)
        if runner is None or repo is None:
            raise _Refused("the research repo isn't reachable")
        git = runner.workspace.mirror_runner(repo.name)
        main = job.main or await publish.rev(git, f"refs/heads/{repo.base}")
        if main is None:
            raise _Refused(f"{repo.base} isn't a branch of the research repo")
        files = await publish.tree_of(git, main)
        blobs = {p: e for p, e in files.items() if e.mode in ("100644", "100755")}
        if RUN_PY not in blobs:
            raise _Refused(f"the research repo has no {RUN_PY} on {repo.base}")
        protected_paths = [*command_paths(job.score_cmd, list(blobs)), *job.holdout]
        protected: dict[str, bytes] = {}
        protected_dirs: list[str] = []
        for prefix in dict.fromkeys(protected_paths):
            under_it = [p for p in blobs if under(p, prefix)]
            if prefix not in blobs:
                protected_dirs.append(prefix)
            if not under_it:
                raise _Refused(f"the held-out path {prefix} isn't on {repo.base}")
            for p in under_it:
                if len(protected) >= PROTECTED_MAX:
                    raise _Refused(f"the held-out paths hold over {PROTECTED_MAX} files")
                data = await publish.read_blob(git, blobs[p].sha, FILE_MAX)
                if data is None:
                    raise _Refused(f"{p} on {repo.base} is too big to copy")
                protected[p] = data
        infra: dict[str, bytes] = {}
        for p, e in blobs.items():
            if p == RUN_PY or p.startswith(RESULTS_DIR):
                data = await publish.read_blob(git, e.sha, INFRA_MAX)
                if data is not None:
                    infra[p] = data
        tree = runner.score_dir(job.swarm) / "trees" / job.cid
        rel = f"swarms/{job.slug}/candidates/{job.cid}"
        folder = tree / rel
        src = source_dir(job.workspace, rel)
        snap = snapshot_dir(job.dir, job.slug) / job.cid

        def build() -> str | None:
            if tree.exists():
                shutil.rmtree(tree)
            for p, data in infra.items():
                (tree / p).parent.mkdir(parents=True, exist_ok=True)
                (tree / p).write_bytes(data)
            copy_candidate(src, folder)
            added = shadowing(folder, protected, protected_dirs)
            edited = overlay(folder, protected)
            verdict = added or (None if edited is None else f"changed {edited}")
            for name in OWNED:
                path = folder / name
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                elif path.exists() or path.is_symlink():
                    path.unlink()
            (folder / WRAPPER).write_text(wrapper_text(job.score_cmd))
            (folder / EXPERIMENT).write_text(
                experiment_toml(job.cid, job.swarm, job.direction, job.timeout_s)
            )
            if snap.exists():
                shutil.rmtree(snap)
            shutil.copytree(folder, snap)
            return verdict

        changed = await asyncio.to_thread(build)
        diff: str | None = None
        if job.parent is not None:
            parent = snapshot_dir(job.dir, job.slug) / job.parent
            diff = await asyncio.to_thread(diff_of, parent, snap)
        if changed is not None:
            return Result("disqualified", why=f"it {changed}", diff=diff, main=main)
        res = Result("scored", diff=diff, main=main)
        out = tree / "swarms" / job.slug / "results"
        keep = results_dir(job.dir, job.slug)

        def fresh() -> None:
            """Each run in a new tree: main's infra and the snapshot (in the tournament folder,
            which no guarded command can touch), so one run can't change the next one's
            run.py, wrapper or held-out files."""
            if tree.exists():
                shutil.rmtree(tree)
            for p, data in infra.items():
                (tree / p).parent.mkdir(parents=True, exist_ok=True)
                (tree / p).write_bytes(data)
            shutil.copytree(snap, folder)
            out.mkdir(parents=True, exist_ok=True)

        for _ in range(max(1, job.runs)):
            await asyncio.to_thread(fresh)
            argv = ["python3", str(tree / RUN_PY), str(folder), "--timeout",
                    f"{max(1.0, job.timeout_s):.1f}", "--out", str(out), "--swarm", job.slug,
                    "--agent", job.author]  # fmt: skip
            got = await runner.run_guarded(runner.score_dir(job.swarm).name, argv, cwd=tree,
                                           timeout_s=job.timeout_s + GRACE_S)  # fmt: skip
            said = run_line(got.stdout)
            path = None if said is None else record_path(said.path, tree, out)
            if got.exit_code is None and path is None:
                raise _Refused(f"timed out after {job.timeout_s:g}s")
            if path is None:
                tail = " ".join((got.stderr or got.stdout).split())[-160:]
                raise _Refused(f"run.py wrote no record (exit {got.exit_code}: {tail})")
            assert said is not None
            rec = cast(dict[str, Any], json.loads(await asyncio.to_thread(path.read_text)))
            if rec.get("id") != path.name.removesuffix(".json") or not said.matches(rec):
                # run.py's own line is what it recorded; the file was changed after it
                raise _Refused("its results record was changed after run.py wrote it", dq=True)
            await asyncio.to_thread(_keep_record, path, rec, keep)
            rid = rec.get("id")
            if isinstance(rid, str):
                res.records.append(rid)
            stdout = _log_text(tree, rec)
            res.usd += usd_of(score_line(stdout))
            if score_lines(stdout) > 1:
                res.status, res.why = "failed", 'it printed more than one {"score": ...} line'
                return res
            metric = cast(dict[str, Any], rec.get("metric") or {})
            value = metric.get("value")
            if (
                rec.get("status") != "ok"
                or isinstance(value, bool)
                or not isinstance(value, int | float)
            ):
                res.status, res.why = "failed", why_failed(rec)
                return res
            res.scores.append(float(value))
        return res


@dataclass(frozen=True)
class RunLine:
    """``run.py``'s own last line, ``<status>: <metric>=<value> -> <path>``. It is printed on
    run.py's stdout, which the scoring command never has (its output goes to log files), so
    it is what run.py recorded even if the record file was changed afterwards."""

    status: str
    value: float | None
    path: str

    def matches(self, rec: Mapping[str, Any]) -> bool:
        metric = cast(dict[str, Any], rec.get("metric") or {})
        got = metric.get("value")
        if rec.get("status") != self.status:
            return False
        if self.value is None or isinstance(got, bool) or not isinstance(got, int | float):
            return self.value is None and got is None
        return math.isclose(float(got), self.value, rel_tol=1e-9, abs_tol=1e-12)


_RUN_LINE = re.compile(r"^(ok|failed): .*=(\S+) -> (\S+)\s*$")


def run_line(stdout: str) -> RunLine | None:
    """The last ``run.py`` result line on its stdout, or None."""
    found: RunLine | None = None
    for line in stdout.splitlines():
        m = _RUN_LINE.match(line.strip())
        if m is None:
            continue
        try:
            value: float | None = None if m.group(2) == "None" else float(m.group(2))
        except ValueError:
            continue
        found = RunLine(m.group(1), value, m.group(3))
    return found


def score_lines(stdout: str) -> int:
    """How many ``{"score": <number>}`` lines a run printed (exactly one counts)."""
    n = 0
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            got: Any = json.loads(line)
        except ValueError:
            continue
        if isinstance(got, dict) and isinstance(cast(dict[str, Any], got).get("score"),
                                                int | float):  # fmt: skip
            n += 1
    return n


def record_path(rel: str, tree: Path, out: Path) -> Path | None:
    """The record ``run.py`` says it wrote (``rel``, from its own line), when it is a plain
    file in ``out``; None otherwise. Never the newest file in ``out``: the command could put
    one there."""
    path = tree / rel
    if (path.parent != out or not path.name.endswith(".json") or path.is_symlink()
            or not path.is_file()):  # fmt: skip
        return None
    return path


def _log_text(tree: Path, rec: Mapping[str, Any]) -> str:
    for a in cast(list[Any], rec.get("artifacts") or []):
        if isinstance(a, str) and a.endswith(".stdout.log"):
            path = tree / a
            with contextlib.suppress(OSError):
                if path.is_file() and not path.is_symlink():
                    return path.read_bytes()[:LOG_MAX].decode(errors="replace")
    return ""


def _keep_record(path: Path, rec: Mapping[str, Any], keep: Path) -> None:
    """The record and its logs into the swarm's ``results/`` (what the swarm publishes)."""
    keep.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, keep / path.name)
    rid = rec.get("id")
    if not isinstance(rid, str):
        return
    for suffix in (".stdout.log", ".stderr.log"):
        log_path = path.with_name(rid + suffix)
        if log_path.is_file() and not log_path.is_symlink() and log_path.stat().st_size <= LOG_MAX:
            shutil.copyfile(log_path, keep / log_path.name)


def write_rounds(tdir: Path, slug: str, files: Mapping[str, str]) -> None:
    """The round files under the swarm's tournament folder (``rounds/round-<n>.json``)."""
    base = tdir / "swarms" / slug
    for rel, text in files.items():
        path = base / rel
        if path.is_file() and path.read_text() == text:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def published(tdir: Path, slug: str) -> dict[str, bytes]:
    """The tournament's files to publish with the swarm, by repo path: the round files, the
    results records (and logs) and the candidate snapshots."""
    base = tdir / "swarms" / slug
    out: dict[str, bytes] = {}
    if not base.is_dir():
        return out
    for path in sorted(base.rglob("*")):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > FILE_MAX:
            continue
        out[f"swarms/{slug}/{path.relative_to(base).as_posix()}"] = path.read_bytes()
    return out
