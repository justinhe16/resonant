"""PER-394's pure and git-level pieces: collecting member branches, composing and checking the
push (folder and one INDEX line only, 5 MB, secrets), a moved main, the board export, the INDEX
line, the HTML page, the verdicts and tags, and the reserve."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from resonant.runner.checks import GitError, GitRunner, OutputTooLarge
from resonant.runner.workspace import slugify
from resonant.store import swarms as swarms_store
from resonant.swarm import caps, export, publish, verify
from resonant.swarm.caps import Spent
from resonant.swarm.publish import Entry
from resonant.swarm.verify import Record, Verdict

GIT = "git"
ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    "HOME": "/var/empty",
}
FOLDER = "swarms/2027-01-01-fast-cache/"
HEADER = (
    "# Swarm index\n\n| date | slug | goal | arch | status | link |\n"
    "|------|------|------|------|--------|------|\n"
)
# the research repo's own row check (infra/results/validate.py)
INDEX_ROW = re.compile(
    r"^\| (?P<date>\d{4}-\d{2}-\d{2}) \| (?P<slug>[a-z0-9][a-z0-9-]*) \| (?P<goal>[^|]+?) \| "
    r"(?P<arch>[^|]+?) \| (?P<status>[a-z]+) \| \[(?P<text>[^\]]+)\]\((?P<href>[^)]+)\) \|$"
)


def sh(cwd: Path, *args: str) -> str:
    done = subprocess.run([GIT, *args], cwd=cwd, env=ENV, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def runner_for(bare: Path) -> GitRunner:
    async def git(*args: str, stdin: bytes | None = None, max_out: int | None = None) -> bytes:
        argv = [GIT, "-C", str(bare), *args]
        done = await asyncio.to_thread(
            subprocess.run, argv, env=ENV, input=stdin, capture_output=True
        )
        if done.returncode != 0:
            raise GitError(args, done.returncode, done.stderr.decode(errors="replace"))
        if max_out is not None and len(done.stdout) > max_out:
            raise OutputTooLarge
        return done.stdout

    return git


class Repo:
    """A bare repo (the mirror) and a work clone to make branches with."""

    def __init__(self, root: Path) -> None:
        self.bare = root / "research.git"
        sh(root, "init", "-q", "--bare", "-b", "main", str(self.bare))
        self.work = root / "work"
        sh(root, "clone", "-q", str(self.bare), str(self.work))
        self.write(
            {
                "README.md": "research\n",
                "swarms/INDEX.md": HEADER,
                "infra/results/schema.json": "{}\n",
            }
        )
        sh(self.work, "push", "-q", "origin", "HEAD:main")
        self.git = runner_for(self.bare)

    def write(self, files: dict[str, str | bytes | None], msg: str = "work") -> str:
        for path, text in files.items():
            p = self.work / path
            if text is None:
                p.unlink()
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(text, bytes):
                p.write_bytes(text)
            else:
                p.write_text(text)
        sh(self.work, "add", "-A")
        sh(self.work, "commit", "-q", "-m", msg)
        return sh(self.work, "rev-parse", "HEAD")

    def branch(self, name: str, files: dict[str, str | bytes | None], base: str = "main") -> str:
        sh(self.work, "checkout", "-q", "-B", name, f"origin/{base}")
        sha = self.write(files)
        sh(self.work, "push", "-q", "-f", "origin", f"HEAD:refs/heads/{name}")
        return sha

    def main(self) -> str:
        return sh(self.bare, "rev-parse", "refs/heads/main")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


# --- collect -----------------------------------------------------------------------------


async def test_collect_takes_the_folder_and_puts_the_rest_on_infra(repo: Repo) -> None:
    a = repo.branch(
        "swarm/G1/R1",
        {
            f"{FOLDER}notes.md": "a's notes\n",
            f"{FOLDER}results/r1.json": "{}\n",
            "infra/tool.py": "print(1)\n",
            "swarms/INDEX.md": HEADER + "| a row a member wrote |\n",
        },
    )
    b = repo.branch(
        "swarm/G1/R2",
        {
            f"{FOLDER}notes.md": "b's notes\n",  # the same path, other content
            f"{FOLDER}b.md": "b\n",
            "README.md": "changed by b\n",
        },
    )
    got = await publish.collect(repo.git, repo.main(), FOLDER, [("R1", a), ("R2", b)])
    assert sorted(got.files) == [
        f"{FOLDER}b.md",
        f"{FOLDER}notes-R2.md",
        f"{FOLDER}notes.md",
        f"{FOLDER}results/r1.json",
    ]
    assert got.conflicts == [f"{FOLDER}notes-R2.md"]
    assert sorted(got.infra) == ["README.md", "infra/tool.py"]
    assert got.dropped == ["swarms/INDEX.md (R1): the index line is Resonant's"]


async def test_a_deletion_never_wins_over_another_members_write(repo: Repo) -> None:
    a = repo.branch("swarm/G1/R1", {f"{FOLDER}keep.md": "a\n"})
    b = repo.branch("swarm/G1/R2", {f"{FOLDER}keep.md": "a\n"})
    sh(repo.work, "checkout", "-q", "swarm/G1/R2")
    b = repo.write({f"{FOLDER}keep.md": None})
    sh(repo.work, "push", "-q", "-f", "origin", "HEAD:refs/heads/swarm/G1/R2")
    got = await publish.collect(repo.git, repo.main(), FOLDER, [("R1", a), ("R2", b)])
    assert list(got.files) == [f"{FOLDER}keep.md"]


async def test_a_members_symlink_is_dropped_not_collected(repo: Repo) -> None:
    sh(repo.work, "checkout", "-q", "-B", "swarm/G1/R1", "origin/main")
    (repo.work / FOLDER).mkdir(parents=True, exist_ok=True)
    (repo.work / FOLDER / "home").symlink_to("/Users")
    a = repo.write({f"{FOLDER}ok.md": "ok\n"})
    sh(repo.work, "push", "-q", "-f", "origin", "HEAD:refs/heads/swarm/G1/R1")
    got = await publish.collect(repo.git, repo.main(), FOLDER, [("R1", a)])
    assert list(got.files) == [f"{FOLDER}ok.md"]
    assert got.dropped == [f"{FOLDER}home (R1): a symlink"]


async def test_a_retried_publish_never_adds_the_row_twice(repo: Repo) -> None:
    files = await files_of(repo, {f"{FOLDER}a.md": b"a"})
    first = await publish.compose(repo.git, repo.main(), FOLDER, files, "G1", row=ROW)
    again = await publish.compose(repo.git, first, FOLDER, files, "G1", row=ROW)
    index = (await repo.git("show", f"{again}:swarms/INDEX.md")).decode()
    assert index.count(ROW) == 1


def test_suffixed_keeps_the_extension() -> None:
    assert publish.suffixed("a/notes.md", "R12") == "a/notes-R12.md"
    assert publish.suffixed("a/Makefile", "R3") == "a/Makefile-R3"
    assert publish.suffixed(".env", "R3") == ".env-R3"


# --- compose and the push checks ---------------------------------------------------------


async def files_of(repo: Repo, data: dict[str, bytes]) -> dict[str, Entry]:
    return {p: Entry("100644", await publish.hash_blob(repo.git, d)) for p, d in data.items()}


ROW = "| 2027-01-01 | fast-cache | find the fastest cache | lead | done | [x](x/) |"


async def test_a_clean_swarm_commit_passes_with_one_index_line(repo: Repo) -> None:
    main = repo.main()
    files = await files_of(repo, {f"{FOLDER}takeaways.md": b"# t\n", f"{FOLDER}README.md": b"r"})
    head = await publish.compose(repo.git, main, FOLDER, files, "G1", row=ROW)
    assert await publish.check_push(repo.git, main, head, FOLDER, ["s3cret-value-1"]) == []
    index = (await repo.git("show", f"{head}:swarms/INDEX.md")).decode()
    assert index == HEADER + ROW + "\n"


async def test_a_write_outside_the_folder_or_a_second_index_line_is_named(repo: Repo) -> None:
    main = repo.main()
    files = await files_of(repo, {f"{FOLDER}a.md": b"a"})
    tree = await publish.tree_of(repo.git, main)
    tree.update(files)
    tree["infra/evil.py"] = (await files_of(repo, {"x": b"evil"}))["x"]
    two = (HEADER + "| a |\n| b |\n").encode()
    tree["swarms/INDEX.md"] = (await files_of(repo, {"x": two}))["x"]
    head = await publish.commit(repo.git, await publish.write_tree(repo.git, tree), main, "x")
    problems = await publish.check_push(repo.git, main, head, FOLDER, [])
    assert sorted(str(p) for p in problems) == [
        "infra/evil.py is outside the swarm's folder",
        "swarms/INDEX.md changes more than the swarm's one line",
    ]


async def test_a_big_file_a_secret_and_a_symlink_block_the_push(repo: Repo) -> None:
    main = repo.main()
    known = "sk-swarm-" + "k3y" * 8
    files = await files_of(
        repo,
        {
            f"{FOLDER}data.bin": b"x" * (publish.MAX_FILE + 1),
            f"{FOLDER}leak.txt": b"token: ghp_" + b"a" * 36,
            f"{FOLDER}known.md": f"the key is {known}".encode(),
            f"{FOLDER}ok.md": b"fine",
        },
    )
    files[f"{FOLDER}link"] = Entry("120000", (await files_of(repo, {"l": b"/etc/passwd"}))["l"].sha)
    head = await publish.compose(repo.git, main, FOLDER, files, "G1", row=ROW)
    problems = {str(p) for p in await publish.check_push(repo.git, main, head, FOLDER, [known])}
    assert problems == {
        f"{FOLDER}data.bin is over 5 MB (5 MB)",
        f"{FOLDER}leak.txt holds a secret",
        f"{FOLDER}known.md holds a secret",
        f"{FOLDER}link is a symlink",
    }


async def test_a_moved_main_is_composed_again_and_both_rows_stay(repo: Repo) -> None:
    old = repo.main()
    files = await files_of(repo, {f"{FOLDER}takeaways.md": b"# t\n"})
    first = await publish.compose(repo.git, old, FOLDER, files, "G1", row=ROW)
    other = "| 2027-01-01 | other | another swarm | board | done | [y](y/) |"
    sh(repo.work, "checkout", "-q", "-B", "main", "origin/main")
    repo.write(
        {
            "swarms/2027-01-01-other/takeaways.md": "o\n",
            "swarms/INDEX.md": HEADER + other + "\n",
        }
    )
    sh(repo.work, "push", "-q", "origin", "HEAD:main")
    new = repo.main()
    assert await publish.check_push(repo.git, new, first, FOLDER, []) != []  # not on main any more
    again = await publish.compose(repo.git, new, FOLDER, files, "G1", row=ROW)
    assert await publish.check_push(repo.git, new, again, FOLDER, []) == []
    index = (await repo.git("show", f"{again}:swarms/INDEX.md")).decode()
    assert index == HEADER + other + "\n" + ROW + "\n"
    listed = (await repo.git("ls-tree", "-r", "--name-only", again)).decode().split()
    assert "swarms/2027-01-01-other/takeaways.md" in listed


def test_one_line_added() -> None:
    assert publish.one_line_added("a\n", "a\nb\n")
    assert publish.one_line_added("a", "a\nb\n")
    assert not publish.one_line_added("a\n", "a\nb\nc\n")
    assert not publish.one_line_added("a\n", "x\nb\n")
    assert not publish.one_line_added("a\n", "a\n\n")


# --- exports -----------------------------------------------------------------------------


def make_swarm(db: sqlite3.Connection, goal: str = "find the fastest cache") -> swarms_store.Swarm:
    return swarms_store.create(
        db,
        principal="owner",
        goal=goal,
        arch="lead",
        max_agents=3,
        slug=f"2027-01-01-{slugify(goal)}",
        max_seconds=3600,
    )


def test_board_md_has_every_post_of_the_swarm_and_none_of_another(db: sqlite3.Connection) -> None:
    g1, g2 = make_swarm(db), make_swarm(db, "something else")
    first = swarms_store.add_post(db, g1.code, "R1", "exploring", "cache eviction\n## not a head")
    swarms_store.add_post(db, g2.code, "R9", "result", "another swarm's post")
    swarms_store.add_post(db, g1.code, "R2", "critique", "too slow", reply_to=first.id)
    posts = swarms_store.posts(db, g1.code, limit=1000)
    md = export.board_md(g1.code, g1.goal, posts, ZoneInfo("UTC"))
    assert "another swarm's post" not in md and "R9" not in md
    assert f"## #{first.id} · " in md and " · R1 · exploring" in md
    assert f" · R2 · critique · reply to #{first.id}" in md
    assert "> cache eviction\n> ## not a head" in md  # a body can't make a heading of its own
    assert "(2 posts)" in md


def test_index_row_matches_the_research_repos_format(db: sqlite3.Connection) -> None:
    s = make_swarm(db, "find the fastest | cache")
    row = export.index_row(s, "done")
    m = INDEX_ROW.match(row)
    assert m is not None, row
    assert (m["date"], m["slug"], m["status"]) == ("2027-01-01", s.slug[11:], "done")
    assert m["href"] == f"{s.slug}/" and "|" not in m["goal"]
    assert export.add_row("a", row) == f"a\n{row}\n"


def test_the_page_is_self_contained_and_escapes_everything() -> None:
    takeaways = (
        "# Takeaways\n\nIt **works**. <script>alert(1)</script>\n\n## Findings\n\n"
        "1. [verified] fast (`r1`)\n2. [x](javascript:alert(1)) and [ok](https://a.example/b)\n\n"
        "| a | b |\n|---|---|\n| 1 | 2 |\n\n```\n<b>code</b>\n```\n"
    )
    page = export.page_html("Research swarm G1", "goal", takeaways, "# Board\n\n> <img src=x>\n")
    assert "<script" not in page.replace("&lt;script", "")
    assert "Content-Security-Policy\" content=\"default-src 'none'" in page
    assert "src=" not in page.replace("img-src", "").replace("&lt;img src=x&gt;", "")
    assert "javascript:" not in page.split("<main>")[1].replace("[x](javascript:alert(1))", "")
    assert '<a href="https://a.example/b" rel="noopener noreferrer">ok</a>' in page
    assert "<ol><li>[verified] fast (<code>r1</code>)</li>" in page
    assert "<table><thead><tr><th>a</th><th>b</th></tr></thead>" in page
    assert "<pre><code>&lt;b&gt;code&lt;/b&gt;</code></pre>" in page
    assert page.count('type="radio"') == 2
    assert "Takeaways</label>" in page and "Board</label>" in page


# --- verdicts and tags -------------------------------------------------------------------


def record(
    rid: str,
    value: float | None,
    *,
    status: str = "ok",
    command: str = "python3 s.py",
    duration: float = 10.0,
) -> str:
    return json.dumps(
        {
            "id": rid,
            "swarm": "x",
            "agent": "R1",
            "claim": f"claim {rid}",
            "command": command,
            "cwd": "swarms/x/experiments/e",
            "inputs": [],
            "metric": {"name": "val_loss", "value": value},
            "seed": 0,
            "started_at": "2027-01-01T00:00:00Z",
            "duration_s": duration,
            "status": status,
            "artifacts": [],
        }
    )


def test_headline_is_the_named_records_else_every_ok_one() -> None:
    recs = [
        verify.parse_record(record(i, v, status=s), f"r/{i}.json")
        for i, v, s in (("a", 1.0, "ok"), ("b", None, "failed"), ("c", 2.0, "ok"))
    ]
    got = [r for r in recs if r is not None]
    assert [r.id for r in verify.headline(got, [])] == ["a", "c"]
    named = verify.headline_ids(["c  # the best\n\nb\n", "a\nc\n"])
    assert named == ["c", "b", "a"]
    assert [r.id for r in verify.headline(got, named)] == ["c", "a"]  # b failed: not headline
    assert verify.parse_record("{not json", "x") is None
    assert verify.parse_record(json.dumps({"id": "../x"}), "x") is None


def test_the_verdict_comes_from_the_rerun_alone() -> None:
    recs = [
        r
        for r in (
            verify.parse_record(record(i, v), f"r/{i}.json")
            for i, v in (
                ("same", 0.5),
                ("off", 0.7),
                ("nc", 1.0),
                ("crash", 1.0),
                ("missing", 1.0),
                ("pre", 1.0),
            )
        )
        if r is not None
    ]
    raw = verify.parse_raw(
        json.dumps(
            {
                "results": [
                    {"id": "same", "observed": 0.50001, "exit_code": 0, "not_checkable": None},
                    {"id": "off", "observed": 0.9, "exit_code": 0, "not_checkable": None},
                    {
                        "id": "nc",
                        "observed": 1.0,
                        "exit_code": None,
                        "not_checkable": "needs a GPU",
                    },
                    {"id": "crash", "observed": None, "exit_code": 2, "not_checkable": None},
                ]
            }
        )
    )
    got = {v.id: v for v in verify.judge(recs, raw, prechecked={"pre": "it has no command"})}
    assert got["same"].status == "verified"
    assert (got["off"].status, got["off"].claimed, got["off"].observed) == (
        "failed_to_reproduce",
        0.7,
        0.9,
    )
    assert (got["nc"].status, got["nc"].why) == ("not_checkable", "needs a GPU")
    assert (got["crash"].status, got["crash"].why) == (
        "failed_to_reproduce",
        "the rerun gave no metric (exit 2)",
    )
    assert got["missing"].status == "not_checkable" and got["pre"].why == "it has no command"
    assert verify.claim_line(got["off"]) == (
        "[failed to reproduce] claim off (record `off`: val_loss claimed 0.7, rerun 0.9)"
    )
    skipped = verify.judge(recs, raw, skipped="the swarm was cancelled")
    assert {v.status for v in skipped} == {"not_checkable"}


def test_precheck_no_command_and_too_long() -> None:
    r = Record("a", "p", "c", "", ".", "m", 1.0, "ok", "R1", 10.0)
    assert verify.precheck(r, 100) == "it has no command"
    long = Record("a", "p", "c", "x", ".", "m", 1.0, "ok", "R1", 1000.0)
    assert verify.precheck(long, 600) == "its run is longer than the verifier's time limit"
    assert verify.precheck(long, None) is None


def test_fix_tags_makes_every_tag_match_the_verdicts() -> None:
    verdicts = [
        Verdict("r1", "p", "cache halves latency", "ms", 5.0, 5.0, "verified"),
        Verdict("r2", "p", "lru beats fifo", "hit", 0.7, 0.4, "failed_to_reproduce"),
        Verdict("r10", "p", "more memory helps", "hit", 0.9, None, "not_checkable", "a GPU"),
    ]
    md = (
        "# Takeaways of G1\n\nIt found things.\n\n## Headline claims, checked by rerun\n\n"
        "- [verified] a spoofed line\n\n## Findings\n\n"
        "1. [verified] LRU beats FIFO (`r2`)\n2. Cache halves latency, record r1\n"
        "3. [verified] a thing read in a paper\n4. [not checkable] memory (`r10`)\n\n"
        "## Dead ends\n\n- [verified] nothing here (r2)\n"
    )
    fixed = verify.fix_tags(md, verdicts)
    assert "a spoofed line" not in fixed
    assert "1. [failed to reproduce] LRU beats FIFO (`r2`)" in fixed
    assert "2. [verified] Cache halves latency, record r1" in fixed
    assert "3. [from reading only] a thing read in a paper" in fixed
    assert "4. [not checkable] memory (`r10`)" in fixed
    assert "- [failed to reproduce] nothing here (r2)" in fixed
    head = fixed.index("## Headline claims")
    assert head < fixed.index("## Findings")
    line = "- [failed to reproduce] lru beats fifo (record `r2`: hit claimed 0.7, rerun 0.4)"
    assert line in fixed
    assert verify.top_findings(fixed, verdicts) == [
        "[failed to reproduce] LRU beats FIFO (`r2`)",
        "[verified] Cache halves latency, record r1",
        "[from reading only] a thing read in a paper",
    ]
    assert verify.top_findings("# no findings\n", verdicts)[0] == "[verified] cache halves latency"


# --- the reserve -------------------------------------------------------------------------


def test_explorers_stop_at_the_reserve(db: sqlite3.Connection) -> None:
    now = datetime(2027, 1, 1, 12, tzinfo=UTC)
    s = swarms_store.create(
        db,
        principal="o",
        goal="g",
        arch="lead",
        max_agents=2,
        slug="s",
        max_seconds=4 * 3600,
        max_tokens=1000,
    )
    assert caps.explore_hit(s, Spent(0, 899, 0), now) is None
    assert caps.explore_hit(s, Spent(0, 900, 0), now) == "tokens"
    assert caps.explore_hit(s, Spent(4 * 3600 - 901, 0, 0), now) is None
    assert caps.explore_hit(s, Spent(4 * 3600 - 900, 0, 0), now) == "time"
    assert caps.reserve_left_s(s, Spent(0, 0, 0), now) == 4 * 3600 - 900
    short = swarms_store.create(
        db, principal="o", goal="g", arch="lead", max_agents=2, slug="t", max_seconds=20 * 60
    )
    assert caps.explore_hit(short, Spent(14 * 60, 0, 0), now) is None  # a quarter: 5 minutes
    assert caps.explore_hit(short, Spent(15 * 60, 0, 0), now) == "time"
    until = swarms_store.create(
        db,
        principal="o",
        goal="g",
        arch="lead",
        max_agents=2,
        slug="u",
        stop_at=datetime.now(UTC) + timedelta(hours=2),
    )
    now = until.created_at
    assert caps.explore_hit(until, Spent(0, 0, 0), now + timedelta(minutes=104)) is None
    assert caps.explore_hit(until, Spent(0, 0, 0), now + timedelta(minutes=105)) == "until"
