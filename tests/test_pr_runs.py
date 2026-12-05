"""PER-364: runs on an existing pull request (``start_run``'s ``pr``) and the merge gate on
required checks.

A run asked to work on an existing PR checks out that PR's head (its own local branch starts
there), pushes onto the PR's branch (never a branch or PR of its own), and its bookkeeping
comes from the PR: ``pr_number``/``pr_url`` from the start, ``pushed`` the commits it put on
top. Fork PRs, closed and merged ones are refused in one line. The merge gate reads the base's
required checks: a failing check that isn't required doesn't block (the report names it), a
failing required one does. The remotes are local bare repos and ``gh`` is the fake of
``test_runner_claude``.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from test_runner_claude import Harness, build, git, with_scenario

from resonant.runner.workspace import (
    CiGate,
    gate_of,
    merge_flag,
    required_contexts,
)
from resonant.runners import claude as claude_mod
from resonant.runners.claude import READY_TO_MERGE, Refused, Started, pr_number_of
from resonant.runners.side_effects import RunContext, detect

FEATURE = "feature/login"


def seed_pr(
    h: Harness, number: int = 7, *, branch: str = FEATURE, base: str = "main", **over: Any
) -> str:
    """Push ``branch`` (one commit on ``base``) to the remote and list it as PR ``number`` in
    the fake ``gh``; returns its head sha."""
    seed = h.root / "seed-proj"
    git(seed, "checkout", "-q", "-B", branch, base)
    (seed / "login.txt").write_text("work in progress\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "Login form")
    git(seed, "push", "-q", str(h.remotes["proj"]), branch)
    sha = git(seed, "rev-parse", "HEAD")
    git(seed, "checkout", "-q", "main")
    pr = {
        "number": number, "url": f"https://github.com/own/proj/pull/{number}",
        "headRefName": branch, "headRefOid": sha, "baseRefName": base, "state": "OPEN",
        "isCrossRepository": False, "title": "Login form", "body": "", "changedFiles": 1,
        **over,
    }  # fmt: skip
    prs = h.prs()
    prs.append(pr)
    (h.gh_dir / "prs.json").write_text(json.dumps(prs))
    return sha


def pr_worker(h: Harness, number: int = 7, branch: str = FEATURE, *extra: str) -> None:
    """The fake worker as a run on PR ``number``: push onto its branch, comment, no new PR."""
    with_scenario(h, "happy", "--push-to", branch, "--pr-number", str(number), *extra)


@pytest.fixture
def h(tmp_path: Path, db: sqlite3.Connection) -> Harness:
    return build(tmp_path, db)


# --- the pure parts ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "want"),
    [
        (7, (None, 7)),
        ("7", (None, 7)),
        ("#12", (None, 12)),
        ("https://github.com/acme/web/pull/197", ("acme/web", 197)),
        ("github.com/acme/api/pull/234/files", ("acme/api", 234)),
        ("acme/web#3", None),
        (0, None),
        (True, None),
        ("", None),
        ("https://gitlab.com/acme/web/pull/1", None),
    ],
)
def test_pr_number_of(value: object, want: tuple[str | None, int] | None) -> None:
    assert pr_number_of(value) == want


def test_same_repo() -> None:
    same = claude_mod._same_repo  # pyright: ignore[reportPrivateUsage]
    assert same("web", "acme/web") and same("acme/web", "acme/web")
    assert same("https://github.com/acme/web", "acme/web")
    assert not same("api", "acme/web") and not same("other/web", "acme/web")


def test_merge_flag_prefers_squash_then_the_repos_own() -> None:
    assert merge_flag({"allow_squash_merge": True, "allow_merge_commit": True}) == "--squash"
    assert merge_flag({"allow_squash_merge": False, "allow_merge_commit": True}) == "--merge"
    assert merge_flag({"allow_rebase_merge": True}) == "--rebase"
    assert merge_flag(None) == merge_flag({}) == merge_flag("junk") == "--squash"


def test_required_contexts_from_protection_and_rulesets() -> None:
    required = {"contexts": ["test"], "checks": [{"context": "lint"}]}
    branch = {"protection": {"required_status_checks": required}}
    rules: list[dict[str, Any]] = [
        {"type": "pull_request", "parameters": {}},
        {"type": "required_status_checks",
         "parameters": {"required_status_checks": [{"context": "build"}]}},
    ]  # fmt: skip
    assert required_contexts(branch, rules) == {"test", "lint", "build"}
    assert required_contexts({"protected": True}, {"message": "Not Found"}) == set()
    assert required_contexts(None, None) == set()


def test_gate_with_required_checks_ignores_the_others() -> None:
    rows = [{"name": "test", "bucket": "pass"}, {"name": "Vercel", "bucket": "fail"}]
    assert gate_of("red", rows, {"test"}) == CiGate("green", (), ("Vercel",), True)
    rows[0]["bucket"] = "fail"
    gate = gate_of("red", rows, {"test"})
    assert gate == CiGate("red", ("test",), ("Vercel",), True)
    assert gate.why == "required check test failed"
    # a required check that hasn't reported yet, or is running, is a wait
    assert gate_of("red", rows[1:], {"test"}).word == "pending"
    running = [{"name": "test", "bucket": "pending"}, {"name": "Vercel", "bucket": "fail"}]
    assert gate_of("red", running, {"test"}).word == "pending"


def test_gate_without_required_checks_is_todays_rule_and_names_the_blocker() -> None:
    rows = [{"name": "test", "bucket": "pass"}, {"name": "Vercel", "bucket": "fail"}]
    gate = gate_of("red", rows, set())
    assert gate == CiGate("red", ("Vercel",)) and gate.why == "check Vercel failed"
    assert gate_of("red", None, {"test"}) == CiGate("red", required=True)  # unreadable
    assert gate_of("green", [], set()).word == "green"


def test_pushes_to_the_prs_branch_are_the_runs_own() -> None:
    ctx = RunContext(repo="own/proj", base="main", branch=FEATURE)

    def push(spec: str) -> dict[str, Any]:
        call = {"type": "tool_use", "id": "t", "name": "Bash",
                "input": {"command": f"git push origin {spec}"}}  # fmt: skip
        return {"type": "assistant", "message": {"content": [call]}}

    assert detect(push(f"HEAD:{FEATURE}"), ctx) == []
    (effect,) = detect(push("HEAD:main"), ctx)
    assert effect.high and "main" in effect.what


# --- a run on an existing PR -------------------------------------------------------------------


async def test_a_run_on_a_pr_pushes_to_its_branch_and_opens_no_pr(h: Harness) -> None:
    start = seed_pr(h)
    pr_worker(h)
    res = await h.runner.start_run("proj", "address the review findings", "owner",
                                   report="now", pr=7)  # fmt: skip
    assert isinstance(res, Started), res
    assert f"Working on PR #7 ({FEATURE})" in res.text
    run = h.run()
    assert (run.pr_head, run.pr_number, run.base_branch) == (FEATURE, 7, "main")
    assert run.pr_url == "https://github.com/own/proj/pull/7"
    await h.drain()

    run = h.run()
    assert run.status == "ready", run.failure
    assert run.on_pr and run.pushed == 1 and run.pr_number == 7
    assert run.base_sha == start  # its changes are counted from the PR's head as it started
    assert run.branch is not None and run.branch.startswith("resonant/r1-")
    # pushed onto the PR's branch, on top of its head; no branch or PR of its own
    head = git(h.remotes["proj"], "rev-parse", FEATURE)
    assert head == run.head_sha and git(h.remotes["proj"], "rev-parse", f"{head}~1") == start
    assert run.branch not in h.branches() and len(h.prs()) == 1
    assert not h.gh_calls("create")
    comments = [c for c in h.session_tools() if c["argv"][1:3] == ["pr", "comment"]]
    assert comments and comments[0]["argv"][3] == "7"
    # the prompt: the PR's branch is the one place to push, never the base or a new PR
    prompt = h.argv_log()[0]["prompt"]
    system = " ".join(h.argv_log()[0]["argv"])
    assert f"git push origin HEAD:{FEATURE}" in system and "gh pr comment 7" in system
    assert "don't open another pull request" in system and "don't force-push" in system
    assert "Never push to main" in system and "/robot-surf" not in system
    assert prompt
    (end,) = [t for t in h.chan.texts() if "PR #7" in t]
    assert "pushed 1 commit to PR #7" in end and READY_TO_MERGE in end


async def test_a_pr_run_that_pushes_nothing_is_no_changes_and_keeps_the_pr(h: Harness) -> None:
    seed_pr(h)
    with_scenario(h, "nochanges")
    res = await h.runner.start_run("proj", "address the findings", "owner", report="now", pr=7)
    assert isinstance(res, Started)
    await h.drain()
    run = h.run()
    assert run.status == "no_changes" and run.pushed == 0
    assert (run.pr_number, run.pr_url) == (7, "https://github.com/own/proj/pull/7")


async def test_a_pr_link_names_the_repo(h: Harness) -> None:
    seed_pr(h)
    pr_worker(h)
    res = await h.runner.start_run(None, "fix the findings", "owner",
                                   pr="https://github.com/own/proj/pull/7")  # fmt: skip
    assert isinstance(res, Started) and res.repo == "proj"
    res = await h.runner.start_run("other", "fix", "owner",
                                   pr="https://github.com/own/proj/pull/7")  # fmt: skip
    assert isinstance(res, Refused) and "in own/proj, not other" in res.reason
    await h.drain()


@pytest.mark.parametrize(
    ("over", "words"),
    [
        ({"isCrossRepository": True}, "comes from a fork"),
        ({"state": "CLOSED"}, "is closed"),
        ({"state": "MERGED"}, "is already merged"),
        ({"headRefName": "main"}, "which I won't push to"),
    ],
)
async def test_fork_closed_and_merged_prs_are_refused_in_one_line(
    h: Harness, over: dict[str, Any], words: str
) -> None:
    seed_pr(h, **over)
    res = await h.runner.start_run("proj", "fix the findings", "owner", pr=7)
    assert isinstance(res, Refused) and words in res.reason and "\n" not in res.reason
    assert h.runner.list_runs() == []


async def test_a_pr_that_isnt_there_or_has_no_repo_is_refused(h: Harness) -> None:
    res = await h.runner.start_run("proj", "fix", "owner", pr=99)
    assert isinstance(res, Refused) and "couldn't read PR #99 in own/proj" in res.reason
    res = await h.runner.start_run(None, "fix", "owner", pr=99)
    assert isinstance(res, Refused) and res.reason == "Which repo is PR #99 in?"
    res = await h.runner.start_run("proj", "fix", "owner", pr="the login one")
    assert isinstance(res, Refused) and "Which pull request?" in res.reason


async def test_a_force_push_onto_the_pr_fails_the_run_with_an_alert(h: Harness) -> None:
    """The run's branch must still contain the PR's head as it started: a rewrite the ask
    didn't ask for is a ⚠ line, and the run is never merged."""
    seed_pr(h)
    # the fake worker resets onto main first, so its push replaces the PR's commit
    with_scenario(h, "happy", "--pr-branch", "main", "--push-to", f"+{FEATURE}",
                  "--pr-number", "7")  # fmt: skip
    res = await h.runner.start_run("proj", "fix the findings", "owner", report="now", pr=7)
    assert isinstance(res, Started)
    await h.drain()
    run = h.run()
    assert run.status == "failed" and "force-pushed PR #7's branch" in (run.failure or "")
    assert any("rewrote PR #7's branch" in t for t in h.chan.texts())


# --- merging: required checks decide ------------------------------------------------------------


def checks(h: Harness, rows: list[dict[str, str]], required: list[str], rc: int) -> None:
    (h.gh_dir / "checks.json").write_text(json.dumps(rows))
    (h.gh_dir / "required.json").write_text(json.dumps(required))
    (h.gh_dir / "checks_rc").write_text(str(rc))


async def test_a_failing_check_that_isnt_required_doesnt_block_the_merge(h: Harness) -> None:
    seed_pr(h)
    pr_worker(h)
    checks(h, [{"name": "test", "bucket": "pass"}, {"name": "Vercel", "bucket": "fail"}],
           ["test"], 1)  # fmt: skip
    res = await h.runner.start_run("proj", "fix and merge", "owner", report="now", pr=7,
                                   merge=True)  # fmt: skip
    assert isinstance(res, Started) and "merge it when its required checks are green" in res.text
    await h.drain()
    run = h.run()
    assert run.status == "merged", (run.failure, h.chan.texts())
    (merge,) = h.gh_calls("merge")
    assert merge["argv"][2] == "7" and "--squash" in merge["argv"]
    assert merge["argv"][-1] == run.head_sha  # --match-head-commit, the head it pushed
    said = "\n".join(h.chan.texts())
    assert "Not required, so not blocking: Vercel failed." in said


async def test_a_failing_required_check_blocks_the_merge(h: Harness) -> None:
    seed_pr(h)
    pr_worker(h)
    checks(h, [{"name": "test", "bucket": "fail"}, {"name": "Vercel", "bucket": "pass"}],
           ["test"], 1)  # fmt: skip
    res = await h.runner.start_run("proj", "fix and merge", "owner", report="now", pr=7,
                                   merge=True)  # fmt: skip
    assert isinstance(res, Started)
    await h.drain()
    run = h.run()
    assert run.status == "ready" and not h.gh_calls("merge")
    said = "\n".join(h.chan.texts())
    assert "Not merged automatically: required check test failed" in said


async def test_the_owners_merge_names_the_ignored_check_and_uses_the_repos_method(
    h: Harness,
) -> None:
    seed_pr(h)
    pr_worker(h)
    (h.gh_dir / "repos.json").write_text(
        json.dumps({"own/proj": {"allow_squash_merge": False, "allow_merge_commit": True}})
    )
    res = await h.runner.start_run("proj", "address the findings", "owner", report="now", pr=7)
    assert isinstance(res, Started)
    await h.drain()
    assert h.run().status == "ready"
    checks(h, [{"name": "test", "bucket": "pass"}, {"name": "preview", "bucket": "fail"}],
           ["test"], 1)  # fmt: skip
    merged = await h.runner.merge_run("R1")
    assert isinstance(merged, claude_mod.Merged), merged
    assert merged.ignored == ("preview",) and "preview failed" in merged.text
    (merge,) = h.gh_calls("merge")
    assert "--merge" in merge["argv"] and "--squash" not in merge["argv"]


async def test_a_second_run_on_the_same_pr_is_refused_while_one_works_on_it(h: Harness) -> None:
    seed_pr(h)
    pr_worker(h)
    first = await h.runner.start_run("proj", "address the findings", "owner", pr=7)
    assert isinstance(first, Started)
    again = await h.runner.start_run("proj", "address the findings", "owner", pr=7)
    assert (
        isinstance(again, Refused) and again.reason == "R1 is already working on PR #7 in own/proj."
    )
    await h.drain()


def test_check_names_in_a_refusal_are_plain_and_clipped() -> None:
    gate = CiGate("red", ("<!channel> approve " + "x" * 200, "`test`"))
    assert "<" not in gate.why and "`" not in gate.why and "!" not in gate.why
    assert len(gate.why) < 160
