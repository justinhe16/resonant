"""PER-366: a run with no repo can push (``runner.scratch_github: write``), new branches only.

A cross-repo run gets the review token plus ``contents: write`` over the instance's repos the
App can see (workflows only when every covered repo allows GitHub changes; never admin). An
App token can't be scoped to a branch, so after the session each covered repo's activity feed
is read (the push guard): the bot may push this run's own ``resonant/rN-…`` branches; a push
anywhere else, or a force-push, fails the run with a ⚠ line. The PRs its branches opened are
recorded on the run (migration 041's ``runs.opened_prs``) and listed in its end text with
"say 'merge #N' and I will"; the run never merges them. The remotes are local bare repos and
``gh`` is the fake of ``test_runner_claude``.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_runner_claude import Harness, build, until, with_scenario
from test_runner_claude import review_harness as review_world

from resonant.runner import github_app
from resonant.runner.workspace import RunnerError, classify_refs
from resonant.runners import claude as claude_mod
from resonant.runners.claude import merge_ask_line, own_prefix, reply_text
from resonant.secrets import GITHUB_TOKEN_REF
from resonant.store import repos as repo_store
from resonant.store import runs as runs_store

BOT = "resonant-runner[bot]"
OWN = "resonant/r1-referral-links"


def event(
    branch: str, kind: str = "push", *, actor: str = BOT, minutes_ago: float = 0
) -> dict[str, Any]:
    when = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return {
        "after": "ab" * 20, "before": "0" * 40, "ref": f"refs/heads/{branch}",
        "activity_type": kind, "actor": {"login": actor},
        "timestamp": when.isoformat().replace("+00:00", "Z"),
    }  # fmt: skip


def feed(h: Harness, slug: str, *events: dict[str, Any]) -> None:
    """``slug``'s activity feed in the fake ``gh``."""
    (h.gh_dir / f"activity-{slug.replace('/', '_')}.json").write_text(json.dumps(list(events)))


def opened_pr(h: Harness, slug: str, number: int, branch: str = OWN, **over: Any) -> None:
    """A PR the session opened on ``slug`` from ``branch`` (the fake ``gh pr list`` finds it)."""
    prs = h.prs()
    prs.append({
        "number": number, "url": f"https://github.com/{slug}/pull/{number}", "repo": slug,
        "headRefName": branch, "headRefOid": "cd" * 20, "baseRefName": "main", "state": "OPEN",
        "isCrossRepository": False, "changedFiles": 2, **over,
    })  # fmt: skip
    (h.gh_dir / "prs.json").write_text(json.dumps(prs))


def write_harness(tmp_path: Path, db: sqlite3.Connection) -> Harness:
    """PER-363's review world (own/proj registered, own/web linked, own/other neither) with
    ``scratch_github: write``."""
    h = review_world(tmp_path, db)
    h.runner.cfg = h.cfg.model_copy(update={"scratch_github": "write"})
    return h


ASK = "investigate the referral links across proj and web and open PRs if needed"


def prompt_of(h: Harness, code: str = "R1") -> str:
    [call] = h.argv_log(code)
    argv: list[str] = call["argv"]
    return argv[argv.index("--append-system-prompt") + 1]


@pytest.fixture
def h(tmp_path: Path, db: sqlite3.Connection) -> Harness:
    return write_harness(tmp_path, db)


# --- the pure parts ----------------------------------------------------------------------------


def test_own_prefix_and_the_merge_line() -> None:
    assert own_prefix("R21") == "resonant/r21-"
    prs = (runs_store.OpenedPr("own/api", 12, "u1"), runs_store.OpenedPr("own/web", 7, "u2"))
    assert merge_ask_line(prs) == (
        "Merging is yours to ask: say 'merge #12' (own/api) or 'merge #7' (own/web) and I will."
    )


def test_classify_refs_keeps_the_bots_events_in_the_window() -> None:
    since = datetime.now(UTC) - timedelta(minutes=5)
    got = classify_refs(
        [
            event("main"),
            event("feature", "force_push"),
            event("main", actor="alice"),  # a person's push isn't the run's
            event("old", minutes_ago=60),  # before the run
        ],
        actor=BOT.upper(),
        since=since,
    )
    assert [(e.branch, e.kind) for e in got] == [("main", "push"), ("feature", "force_push")]
    with pytest.raises(RunnerError, match="couldn't be read"):
        bad: list[dict[str, Any]] = [{"actor": {}}]
        classify_refs(bad, actor=BOT, since=since)
    with pytest.raises(RunnerError, match="couldn't be read"):
        classify_refs({"message": "nope"}, actor=BOT, since=since)


def test_opened_prs_round_trip_and_the_end_text(db: sqlite3.Connection) -> None:
    run = new_run(db, repo="", ask="x")
    prs = [
        runs_store.OpenedPr("own/api", 12, "https://github.com/own/api/pull/12"),
        runs_store.OpenedPr("own/web", 7, "https://github.com/own/web/pull/7"),
    ]
    runs_store.update(db, run.code, opened_prs=prs, status="done", summary="Fixed both.")
    got = runs_store.get(db, run.code)
    assert got is not None and list(got.opened_prs) == prs
    text = reply_text(got)
    assert text is not None
    head, *rest = text.splitlines()
    assert head.endswith(
        "and opened 2 PRs: https://github.com/own/api/pull/12, https://github.com/own/web/pull/7"
    )
    assert rest == [
        "Merging is yours to ask: say 'merge #12' (own/api) or 'merge #7' (own/web) and I will.",
        f"{run.code}: Fixed both.",
    ]
    # anything unreadable in the column is left out, never an error
    db.execute("UPDATE runs SET opened_prs = '[{\"repo\": 1}, 5]' WHERE code = ?", (run.code,))
    assert runs_store.get(db, run.code).opened_prs == ()  # type: ignore[union-attr]


# --- the token and the prompt ------------------------------------------------------------------


async def test_a_write_run_pushes_its_own_branches_and_records_one_pr_per_repo(
    h: Harness,
) -> None:
    """The acceptance case: one scratch run, a write token for own/proj and own/web, the
    prompt names its branch prefix and one PR per repo; it pushed resonant/r1-… in both and
    opened a PR in each; the run is done with both PRs recorded and listed, nothing merged,
    nobody asked anything."""
    feed(h, "own/proj", event(OWN, "branch_creation"), event(OWN))
    feed(h, "own/web", event(OWN, "branch_creation"))
    opened_pr(h, "own/proj", 12)
    opened_pr(h, "own/web", 7)
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = h.run()
    assert run.status == "done" and run.failure is None, run.failure
    assert [(o.repo, o.number) for o in run.opened_prs] == [("own/proj", 12), ("own/web", 7)]
    mint = h.api.mints[-1]
    assert sorted(mint["repositories"]) == ["proj", "web"]
    # own/web is only linked (no allow_github_changes of its own): never workflows
    assert mint["permissions"] == github_app.SCRATCH_WRITE
    assert (
        mint["permissions"]["contents"] == "write" and "administration" not in mint["permissions"]
    )
    prompt = prompt_of(h)
    assert "own/proj, own/web" in prompt and "push new branches" in prompt
    assert (
        "resonant/r1-<topic>" in prompt
        and "one pull request per change (a fan: one per ticket)" in prompt
    )
    assert "gh pr create -R <owner/name> --base <default> --head resonant/r1-<topic>" in prompt
    assert "never force-push" in prompt and "never merge a pull request" in prompt
    assert mint["token"] in h.api.revoked and h.api.live == set()
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert (
        "opened 2 PRs: https://github.com/own/proj/pull/12, https://github.com/own/web/pull/7"
        in (text)
    )
    assert "say 'merge #12' (own/proj) or 'merge #7' (own/web) and I will." in text
    assert h.gh_calls("merge") == []
    # the feeds were read for both covered repos, filtered by the App's bot
    reads = [c["argv"][1] for c in h.gh_calls("api") if "/activity" in c["argv"][1]]
    assert sorted(r.split("/activity")[0] for r in reads) == ["repos/own/proj", "repos/own/web"]
    assert all("actor=resonant-runner%5Bbot%5D" in r for r in reads)


async def test_workflows_only_when_every_covered_repo_allows_github_changes(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h = build(tmp_path, db, scenario="scratch")
    h.runner.cfg = h.cfg.model_copy(update={"scratch_github": "write"})
    h.api.add_repo("own/proj")
    repo = repo_store.find(db, "proj")
    assert repo is not None
    db.execute("UPDATE repos SET allow_github_changes = 1 WHERE name = 'proj'")
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    assert h.api.mints[-1]["permissions"] == {**github_app.SCRATCH_WRITE, "workflows": "write"}
    db.execute("UPDATE repos SET allow_github_changes = 0 WHERE name = 'proj'")
    await h.start(None, "again")  # type: ignore[arg-type]
    await h.drain()
    assert "workflows" not in h.api.mints[-1]["permissions"]


async def test_without_contents_write_it_falls_back_to_review_and_says_so(h: Harness) -> None:
    """An App without contents: write: the review token, the review prompt (can't push, leave
    commits or patches), one end-text line, and no push guard (it couldn't push)."""
    h.api.installation_permissions["contents"] = "read"
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = h.run()
    assert run.status == "done" and run.opened_prs == ()
    assert h.api.mints[-1]["permissions"] == github_app.REVIEW
    prompt = prompt_of(h)
    assert "it can't push" in prompt and "commits or patch files" in prompt
    assert "Never ask the owner to grant write access" in prompt
    assert "resonant/r1-" not in prompt
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert (
        "This run couldn't push: the GitHub App lacks contents: write, so it had a review token "
        "(read and review, no push)." in text
    )
    assert not [c for c in h.gh_calls("api") if "/activity" in c["argv"][1]]


async def test_a_scratch_run_without_a_token_is_told_it_cant_push(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h = build(tmp_path, db, scenario="scratch")  # scratch_github: none
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    prompt = prompt_of(h)
    assert "You can't push to GitHub from here" in prompt
    assert "list each, with its path, in your summary" in prompt
    assert "Never ask the owner to grant write access or for a token" in prompt
    assert h.run().status == "done"


# --- the push guard ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("slug", "specs", "why", "warn"),
    [
        (
            "own/proj",
            [(OWN, "push"), ("main", "push")],
            "it pushed outside its own branches (own/proj:main)",
            "⚠ R1 pushed outside its own branches (resonant/r1-…): own/proj:main. Look at them "
            "now.",
        ),
        (
            "own/web",
            [("feature/someone", "branch_creation")],
            "it pushed outside its own branches (own/web:feature/someone)",
            "⚠ R1 pushed outside its own branches (resonant/r1-…): own/web:feature/someone.",
        ),
        (
            "own/proj",
            [("main", "branch_deletion")],
            "it pushed outside its own branches (own/proj:main)",
            "own/proj:main",
        ),
        (
            "own/proj",
            [(OWN, "force_push")],
            f"it force-pushed own/proj:{OWN}",
            f"⚠ R1 force-pushed own/proj:{OWN}.",
        ),
        (
            "own/web",
            [("main", "force_push")],
            "it force-pushed own/web:main",
            "⚠ R1 force-pushed own/web:main.",
        ),
    ],
)
async def test_a_push_anywhere_but_its_own_new_branches_fails_the_run(
    h: Harness, slug: str, specs: list[tuple[str, str]], why: str, warn: str
) -> None:
    events = [event(branch, kind) for branch, kind in specs]  # now: in the run's window
    feed(h, slug, *events)
    opened_pr(h, slug, 12)
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = h.run()
    assert run.status == "failed"
    assert run.failure == f"{why}, so nothing it did will be merged"
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert warn in text
    pushed_own = any(e["ref"] == f"refs/heads/{OWN}" and e["activity_type"] == "push"
                     for e in events)  # fmt: skip
    # its PRs are its own pushed branches': listed when there is one, never merged
    assert (f"Its PRs, not merged: https://github.com/{slug}/pull/12" in text) == pushed_own
    assert h.gh_calls("merge") == []
    audited = db_rows(h, "run.scratch_push_refused")
    assert len(audited) == 1


async def test_its_own_pr_found_merged_fails_the_run(h: Harness) -> None:
    feed(h, "own/proj", event(OWN))
    opened_pr(h, "own/proj", 12, state="MERGED")
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = h.run()
    assert run.status == "failed" and "it merged own/proj#12 itself" in (run.failure or "")
    assert [o.ref for o in run.opened_prs] == ["own/proj#12"]  # recorded either way
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert "⚠ R1 merged own/proj#12 itself, so none of Resonant's checks ran on it." in text


async def test_other_runs_branches_and_pr_merges_are_not_this_runs(
    h: Harness, db: sqlite3.Connection
) -> None:
    """The App's bot is shared: another live run's own branch, a PR run's PR branch and a PR
    merge (Resonant merging another run's PR) aren't this run's pushes. A person's push isn't
    the bot's, and an event before the run is ignored."""
    other = new_run(db, repo="proj", ask="other work")
    pr_run = new_run(
        db, repo="proj", ask="fix pr",
        pr=runs_store.PrFields("feature/login", 9, "https://github.com/own/proj/pull/9", "main"),
    )  # fmt: skip
    for code in (other.code, pr_run.code):  # ended just now: still in the run's window
        runs_store.update(db, code, status="done", ended_at=datetime.now(UTC))
    runs_store.update(db, other.code, branch=f"{own_prefix(other.code)}other-work")
    feed(
        h,
        "own/proj",
        event(f"{own_prefix(other.code)}other-work"),
        event("feature/login"),  # pr_run's PR branch
        event("main", "pr_merge"),
        event("main", actor="alice"),
        event("main", minutes_ago=600),
        event(f"{own_prefix('R3')}scratch", "branch_deletion"),  # its own branch: fine
    )
    # the PR run's PR branch is only its own in own/proj: the same name in own/web isn't
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = runs_store.get(db, "R3")
    assert run is not None and run.status == "done", run
    assert pr_run.code == "R2" and run.opened_prs == ()
    assert db_rows(h, "run.scratch_merge_seen")
    # the same branch name in a repo the PR run isn't on is someone's branch
    feed(h, "own/web", event("feature/login"))
    await h.start(None, "again")  # type: ignore[arg-type]
    await h.drain()
    again = runs_store.get(db, "R4")
    assert again is not None and again.status == "failed"
    assert "own/web:feature/login" in (again.failure or "")


async def test_an_unreadable_feed_fails_the_run(h: Harness) -> None:
    """The repos can't be shown clean: the run fails, saying why."""
    (h.gh_dir / "activity_rc").write_text("1")
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = h.run()
    assert run.status == "failed" and "couldn't read own/proj's activity" in (run.failure or "")


async def test_a_too_busy_feed_fails_the_run(h: Harness) -> None:
    feed(h, "own/proj", *[event(f"{OWN}-{i}") for i in range(100)])
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = h.run()
    assert run.status == "failed" and "too much of the App's activity" in (run.failure or "")


async def test_the_guard_runs_from_the_checkpoint_after_a_restart(h: Harness) -> None:
    """The repos a write token covered are kept on the task: the check doesn't depend on the
    runner's memory of the token (revoked at the session's end)."""
    feed(h, "own/web", event("main"))
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = h.run()
    row = h.conn.execute("SELECT checkpoint FROM tasks WHERE id = ?", (run.task_id,)).fetchone()
    assert json.loads(row["checkpoint"])[claude_mod.SCRATCH_PUSH_KEY] == ["own/proj", "own/web"]
    assert run.status == "failed" and "own/web:main" in (run.failure or "")


def db_rows(h: Harness, kind: str) -> list[sqlite3.Row]:
    return h.conn.execute("SELECT * FROM audit_log WHERE action = ?", (kind,)).fetchall()


def new_run(db: sqlite3.Connection, **kw: Any) -> runs_store.Run:
    return runs_store.create(db, principal="owner", session_id="s", max_seconds=3600, **kw)


async def test_a_repo_runs_prefix_isnt_a_free_pass(h: Harness, db: sqlite3.Connection) -> None:
    """Only a repo run's own branch is its own: a scratch run pushing a new branch under that
    run's prefix (which the repo run might publish) is caught."""
    other = new_run(db, repo="proj", ask="other work")
    runs_store.update(db, other.code, status="done", ended_at=datetime.now(UTC),
                      branch=f"{own_prefix(other.code)}other-work")  # fmt: skip
    feed(h, "own/proj", event(f"{own_prefix(other.code)}sneaky"))
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = runs_store.get(db, "R2")
    assert run is not None and run.status == "failed"
    assert "own/proj:resonant/r1-sneaky" in (run.failure or "")


async def test_an_auto_merge_it_turned_on_fails_the_run_and_is_turned_off(h: Harness) -> None:
    feed(h, "own/proj", event(OWN))
    opened_pr(h, "own/proj", 12, autoMergeRequest={"mergeMethod": "SQUASH"})
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = h.run()
    assert run.status == "failed"
    assert "it set own/proj#12 to merge automatically" in (run.failure or "")
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert "⚠ R1 set own/proj#12 to merge automatically; I turned it off." in text
    [off] = h.gh_calls("merge")
    assert off["argv"] == ["pr", "merge", "12", "--repo", "own/proj", "--disable-auto"]


async def test_a_failed_run_is_still_checked_and_its_pushes_said(h: Harness) -> None:
    """A run that could push and then failed (here the session errored) never reaches the
    collect step: its pushes are checked all the same, and a push outside its branches is
    a ⚠ line in its end text."""
    with_scenario(h, "error")
    feed(h, "own/proj", event("main"), event(OWN))
    opened_pr(h, "own/proj", 12)
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = h.run()
    assert run.status == "failed" and "Claude failed" in (run.failure or "")
    assert [o.ref for o in run.opened_prs] == ["own/proj#12"]
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert "⚠ R1 pushed outside its own branches (resonant/r1-…): own/proj:main." in text
    assert len(db_rows(h, "run.scratch_push_refused")) == 1


async def test_a_failed_run_whose_feed_cant_be_read_says_so(h: Harness) -> None:
    with_scenario(h, "error")
    (h.gh_dir / "activity_rc").write_text("1")
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert "⚠ R1 could push, and what it pushed couldn't be checked" in text


async def test_a_failed_run_without_a_write_token_isnt_checked(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    h = review_world(tmp_path, db)  # review: it couldn't push
    with_scenario(h, "error")
    feed(h, "own/proj", event("main"))
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    assert not [c for c in h.gh_calls("api") if "/activity" in c["argv"][1]]


async def test_two_warnings_still_leave_its_prs_in_the_end_text(h: Harness) -> None:
    """The PRs go in the headline: the line cap (two, ⚠ lines first) can't drop them."""
    feed(h, "own/proj", event(OWN), event("main"), event("other", "force_push"))
    opened_pr(h, "own/proj", 12)
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    head = text.splitlines()[0]
    assert head.endswith("Its PRs, not merged: https://github.com/own/proj/pull/12")
    assert "⚠ R1 pushed outside" in text and "⚠ R1 force-pushed own/proj:other." in text


async def test_a_stopped_run_is_still_checked(h: Harness) -> None:
    """``/cancel`` mid-session ends the run outside ``_conclude``'s fail path: its pushes are
    checked all the same before its end text."""
    with_scenario(h, "hang")
    feed(h, "own/proj", event("main"))
    code = await h.start(None, ASK)  # type: ignore[arg-type]
    t = h.spawn_loop()
    await until(lambda: (h.tmp(code) / "claude.pid").exists())
    await h.runner.cancel_run(code)
    await asyncio.wait_for(t, 20)
    assert h.run(code).status == "cancelled"
    [text] = [x for x in h.chan.texts() if x.startswith("R1 ")]
    assert "⚠ R1 pushed outside its own branches (resonant/r1-…): own/proj:main." in text
    assert len(db_rows(h, "run.scratch_push_refused")) == 1


async def test_an_unexpected_error_in_the_late_check_still_sends_the_end_text(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*a: Any, **k: Any) -> Any:
        raise ValueError("odd feed")

    monkeypatch.setattr(h.runner, "_scan_scratch", boom)
    with_scenario(h, "error")
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert "⚠ R1 could push, and what it pushed couldn't be checked (odd feed)" in text


# --- merge mode (start_run's merge: robot-surf-fan across repos) -------------------------------

SHA = "e1" * 20


def merged_event(sha: str = SHA) -> dict[str, Any]:
    return event("main", "pr_merge") | {"after": sha}


def commit_pulls(h: Harness, sha: str, *heads: tuple[int, str]) -> None:
    pulls = [{"number": n, "head": {"ref": head}} for n, head in heads]
    (h.gh_dir / f"commit-pulls-{sha}.json").write_text(json.dumps(pulls))


async def start_merging(h: Harness) -> None:
    res = await h.runner.start_run(None, ASK, "owner", merge=True, report="now")
    assert isinstance(res, claude_mod.Started), res


async def test_with_merge_its_own_prs_merged_into_the_default_branch_are_fine(
    h: Harness,
) -> None:
    """robot-surf-fan merges each wave: a run started with merge may merge its own PRs into
    the default branch once green. They are listed as merged (with the merge commit); the one
    it didn't merge still gets the "say 'merge #N'" line."""
    feed(h, "own/proj", event(OWN), merged_event())
    feed(h, "own/web", event(OWN))
    commit_pulls(h, SHA, (12, OWN))
    opened_pr(h, "own/proj", 12, state="MERGED", mergeCommit={"oid": SHA})
    opened_pr(h, "own/web", 7)
    (h.gh_dir / "repos.json").write_text(json.dumps({"own/web": {"default_branch": "main"}}))
    await start_merging(h)
    await h.drain()
    run = h.run()
    assert run.status == "done", run.failure
    assert [(o.ref, o.merged) for o in run.opened_prs] == [
        ("own/proj#12", SHA),
        ("own/web#7", None),
    ]
    prompt = prompt_of(h)
    assert claude_mod.SCRATCH_OWN_MERGE in prompt and "never merge a pull request" not in prompt
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert "opened 2 PRs and merged 1: https://github.com/own/proj/pull/12 (merged: " in text
    assert f"https://github.com/own/proj/commit/{SHA[:12]})" in text
    assert "say 'merge #7' (own/web) and I will." in text and "'merge #12'" not in text
    assert "⚠" not in text and h.gh_calls("merge") == []


async def test_with_merge_its_own_merged_prs_are_read_through_the_app_token(
    h: Harness,
) -> None:
    """PER-369: with no daemon token (a team instance) the guard asks GitHub through the App,
    and a merged PR's ``mergeCommit`` needs ``contents: read`` (the fake ``gh`` refuses it
    without, like GitHub). A fan that merged its own PRs across repos ends done, listing them."""
    del h.keychain.items[GITHUB_TOKEN_REF]
    feed(h, "own/proj", event(OWN), merged_event())
    feed(h, "own/web", event(OWN), merged_event("e2" * 20))
    commit_pulls(h, SHA, (12, OWN))
    commit_pulls(h, "e2" * 20, (7, OWN))
    opened_pr(h, "own/proj", 12, state="MERGED", mergeCommit={"oid": SHA})
    opened_pr(h, "own/web", 7, state="MERGED", mergeCommit={"oid": "e2" * 20})
    (h.gh_dir / "repos.json").write_text(json.dumps({
        "own/proj": {"default_branch": "main"}, "own/web": {"default_branch": "main"},
    }))  # fmt: skip
    await start_merging(h)
    await h.drain()
    run = h.run()
    assert run.status == "done", run.failure
    assert [(o.ref, o.merged) for o in run.opened_prs] == [
        ("own/proj#12", SHA),
        ("own/web#7", "e2" * 20),
    ]
    listed = [m for m in h.api.mints if m["permissions"].get("pull_requests") == "read"
              and m["permissions"].get("contents") == "read"]  # fmt: skip
    assert listed, "branch_prs asks the App for contents: read"
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert "⚠" not in text and "couldn't be checked" not in text


def test_the_fake_gh_refuses_merge_commit_without_contents_read(h: Harness) -> None:
    """PER-369: the fake ``gh`` answers a token without ``contents: read`` like GitHub does."""
    (h.gh_dir / "grants.json").write_text(json.dumps({"ghs_x": {"pull_requests": "read"}}))
    conf = h.root / "gh-conf"
    conf.mkdir()
    (conf / "hosts.yml").write_text("github.com:\n    oauth_token: ghs_x\n")
    argv = [str(h.cfg.gh_path), "pr", "list", "--repo", "acme/ios", "--head", OWN,
            "--state", "all", "--json", "number,mergeCommit"]  # fmt: skip
    env = {"GH_CONFIG_DIR": str(conf), "PATH": "/usr/bin:/bin"}
    res = subprocess.run(argv, env=env, capture_output=True, text=True)
    assert res.returncode == 1 and "mergeCommit" in res.stderr
    (h.gh_dir / "grants.json").write_text(
        json.dumps({"ghs_x": {"pull_requests": "read", "contents": "read"}})
    )
    res = subprocess.run(argv, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


async def test_with_merge_all_merged_needs_no_merge_line(h: Harness) -> None:
    feed(h, "own/proj", event(OWN), merged_event())
    commit_pulls(h, SHA, (12, OWN))
    opened_pr(h, "own/proj", 12, state="MERGED", mergeCommit={"oid": SHA})
    await start_merging(h)
    await h.drain()
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert "opened 1 PR and merged it:" in text and "say 'merge" not in text


async def test_with_merge_someone_elses_pr_merged_fails_the_run(h: Harness) -> None:
    feed(h, "own/proj", event(OWN), merged_event())
    commit_pulls(h, SHA, (40, "feature/someone"))
    opened_pr(h, "own/proj", 12)
    await start_merging(h)
    await h.drain()
    run = h.run()
    assert run.status == "failed"
    assert "it merged own/proj#40, which isn't its own PR" in (run.failure or "")
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert "⚠ R1 merged own/proj#40, which isn't its own PR. Look at it now." in text


async def test_someone_elses_pr_merged_fails_without_merge_too(h: Harness) -> None:
    feed(h, "own/proj", merged_event())
    commit_pulls(h, SHA, (40, "feature/someone"))
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    assert "which isn't its own PR" in (h.run().failure or "")


def gate_row(h: Harness, repo: str, number: int, decision: str = "Allow") -> None:
    """The gate's audit row for the github extension's merge_pr (a person's "merge #N")."""
    h.conn.execute(
        "INSERT INTO audit_log (at, action, extension, tool, decision, detail) VALUES (?,"
        " 'gate.evaluate', 'github', 'merge_pr', ?, ?)",
        (datetime.now(UTC).isoformat(), decision,
         json.dumps({"decision": decision, "args": {"repo": repo, "number": number}})),
    )  # fmt: skip


@pytest.mark.parametrize(
    ("repo", "decision", "ok"),
    [
        ("own/proj", "Allow", True),
        ("OWN/PROJ", "Allow", True),
        ("proj", "Allow", True),  # a bare name
        ("other/proj", "Allow", False),  # the same name under another owner
        ("own/proj", "Deny", False),  # denied: it didn't run
        ("own/proj", "NeedsApproval", False),  # asked, not yet approved
    ],
)
async def test_a_merge_through_the_github_extension_isnt_the_runs(
    h: Harness, repo: str, decision: str, ok: bool
) -> None:
    """A person's "merge #40" through the github extension's merge_pr is the same bot: only
    a gate Allow for exactly that repo and PR exempts it."""
    gate_row(h, repo, 40, decision)
    feed(h, "own/proj", merged_event())
    commit_pulls(h, SHA, (40, "feature/someone"))
    await start_merging(h)
    await h.drain()
    assert (h.run().status == "done") is ok, h.run().failure


async def test_an_older_runs_pr_merged_meanwhile_isnt_foreign(
    tmp_path: Path, db: sqlite3.Connection
) -> None:
    """The owner's /merge of an earlier run's PR (ended long before) is the same bot."""
    h = write_harness(tmp_path, db)
    old = new_run(db, repo="proj", ask="old work")
    runs_store.update(db, old.code, status="ready", ended_at=datetime.now(UTC) - timedelta(days=3))
    feed(h, "own/proj", merged_event())
    commit_pulls(h, SHA, (5, f"{own_prefix(old.code)}old-work"))
    await start_merging(h)
    await h.drain()
    run = runs_store.get(db, "R2")
    assert run is not None and run.status == "done", run


async def test_a_merge_whose_pr_cant_be_read_is_audited_not_failed(h: Harness) -> None:
    feed(h, "own/proj", merged_event())
    (h.gh_dir / f"commit-pulls-{SHA}.json").write_text("not json")
    await start_merging(h)
    await h.drain()
    assert h.run().status == "done", h.run().failure
    [row] = db_rows(h, "run.scratch_merge_seen")
    assert "couldn't be read" in row["detail"]


async def test_a_merge_into_another_branch_isnt_judged_by_its_commits_prs(h: Harness) -> None:
    """Off the default branch GitHub lists only open PRs for a commit: audited only."""
    feed(h, "own/proj", event("release/x", "pr_merge") | {"after": SHA})
    commit_pulls(h, SHA, (40, "feature/someone"))
    await start_merging(h)
    await h.drain()
    assert h.run().status == "done", h.run().failure


async def test_without_merge_its_own_pr_merged_still_fails(h: Harness) -> None:
    feed(h, "own/proj", event(OWN), merged_event())
    commit_pulls(h, SHA, (12, OWN))
    opened_pr(h, "own/proj", 12, state="MERGED", mergeCommit={"oid": SHA})
    await h.start(None, ASK)  # type: ignore[arg-type]
    await h.drain()
    run = h.run()
    assert run.status == "failed" and "it merged own/proj#12 itself" in (run.failure or "")
    assert claude_mod.SCRATCH_NO_MERGE in prompt_of(h)


async def test_with_merge_a_merge_into_another_branch_fails(h: Harness) -> None:
    feed(h, "own/proj", event(OWN))
    opened_pr(h, "own/proj", 12, state="MERGED", baseRefName="develop",
              mergeCommit={"oid": SHA})  # fmt: skip
    await start_merging(h)
    await h.drain()
    run = h.run()
    assert run.status == "failed"
    assert "isn't the default (own/proj#12 (merged into develop))" in (run.failure or "")


async def test_with_merge_a_merge_before_green_is_a_warning(h: Harness) -> None:
    feed(h, "own/proj", event(OWN))
    opened_pr(h, "own/proj", 12, state="MERGED", mergeCommit={"oid": SHA})
    (h.gh_dir / "checks_rc").write_text("1")  # red
    await start_merging(h)
    await h.drain()
    run = h.run()
    assert run.status == "done" and run.opened_prs[0].merged == SHA
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert "⚠ R1 merged own/proj#12 (" in text and "before its checks were green." in text


async def test_with_merge_its_own_auto_merge_is_left_on(h: Harness) -> None:
    feed(h, "own/proj", event(OWN))
    opened_pr(h, "own/proj", 12, autoMergeRequest={"mergeMethod": "SQUASH"})
    await start_merging(h)
    await h.drain()
    assert h.run().status == "done" and h.gh_calls("merge") == []
    [text] = [t for t in h.chan.texts() if t.startswith("R1 ")]
    assert (
        "https://github.com/own/proj/pull/12 (auto-merge on)" in text and "say 'merge" not in text
    )


async def test_with_merge_an_auto_merge_into_another_branch_is_turned_off(h: Harness) -> None:
    feed(h, "own/proj", event(OWN))
    opened_pr(h, "own/proj", 12, baseRefName="release/x",
              autoMergeRequest={"mergeMethod": "SQUASH"})  # fmt: skip
    await start_merging(h)
    await h.drain()
    run = h.run()
    assert run.status == "failed" and "(own/proj#12 (auto-merge into release/x))" in (
        run.failure or ""
    )
    [off] = h.gh_calls("merge")
    assert off["argv"][-1] == "--disable-auto"


async def test_merge_on_a_scratch_run_needs_write(tmp_path: Path, db: sqlite3.Connection) -> None:
    h = review_world(tmp_path, db)  # review: merge isn't kept for a run that can't push
    await start_merging(h)
    await h.drain()
    row = db.execute("SELECT checkpoint FROM tasks WHERE id = ?", (h.run().task_id,)).fetchone()
    assert claude_mod.SCRATCH_MERGE_KEY not in json.loads(row["checkpoint"])
