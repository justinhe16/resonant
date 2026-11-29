"""PER-293: a team on the fake Slack channel, end to end.

The real daemon (router, gate, loop, ``ClaudeRunner``, worker CLI) as in
``test_e2e_channels``, over ``e2e.FakeChannel("slack", vouch=True)`` only, with a team:

- alice (owner), bob (approver), carol (member: ``acme`` per-tool grants), and the workspace
  default (any unlisted ``slack:<id>`` the adapter vouches for: ``file_ticket`` only).
- A tiny ``acme`` fixture extension with ``file_ticket`` (L3 write) and ``prod_deploy``
  (L2 write).

Acceptance (the ticket's criteria):
- Bob starts a run, approves a gated builtin, and approves his own request.
- Carol and an unlisted workspace user can call ``file_ticket`` but not ``prod_deploy``;
  ``/run`` and ``/merge`` are refused with who can start work. Claude offers them only
  their tools.
- Bob can't use admin commands.
- Bob's "pause" pauses this instance (``approver:bob``), his "resume" resumes it; he
  can't resume a ``sibling:resonant`` pause; members can do neither.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from test_e2e_runner import (
    REPO,
    FakeChatDB,
    RunModel,
    World,
    attach_claude,
    chat,
    make_world,
    settled,
)
from test_runner_claude import until

from resonant import killswitch
from resonant.config import ChannelsConfig
from resonant.daemon import Daemon
from resonant.e2e import FakeChannel
from resonant.e2e.extensions import install_fixture
from resonant.ops.fakes import FakeOpsRunner
from resonant.principals import load_principals
from resonant.router.fast_path import KILL_REPLY, NOT_ALLOWED, RESUME_REPLY
from resonant.secrets import SecretStore
from resonant.store.db import kv_get, open_db

__all__ = ["chat"]  # the fixture

ALICE, BOB, CAROL, STRANGER = "U1", "U2", "U3", "U9"
TEAM = f"""\
principals:
  alice: {{role: owner, identities: ["slack:{ALICE}"]}}
  bob: {{role: approver, identities: ["slack:{BOB}"]}}
  carol:
    identities: ["slack:{CAROL}"]
    grants: {{acme: {{request: [file_ticket, find_tickets]}}}}
default: {{channel: slack, grants: {{acme: {{request: [file_ticket]}}}}}}
"""
ACME = """\
name: acme
version: 1
description: ACME tickets and deploys (a test fixture).
tools:
  file_ticket:
    description: File an ACME ticket.
    run: ./cli.py file {title}
    effect: write
    level: L3
    args: {title: string}
  prod_deploy:
    description: Deploy ACME to production.
    run: ./cli.py deploy {service}
    effect: write
    level: L2
    args: {service: string}
"""
ACME_CLI = r"""
import json, sys
print(json.dumps({"op": sys.argv[1], "arg": sys.argv[2], "ok": True}))
"""
WORK_LINE = "Only Alice or Bob can start work. I can file a ticket for it instead."


@contextlib.asynccontextmanager
async def team(
    tmp_path: Path,
    home: Path,
    chat: FakeChatDB,
    mp: pytest.MonkeyPatch,
    extra: list[str] | None = None,
) -> AsyncGenerator[tuple[World, Daemon, FakeChannel]]:
    """The daemon over the fake Slack adapter only (iMessage off), with the team and acme.
    ``extra``: the fake worker's options (``--ask``, ``--check``)."""
    w = make_world(tmp_path, home, chat, mp, scenario="happy", runner_opts={"ask_block_s": 0.5},
                   extra=extra or [])  # fmt: skip
    (home / "principals.yaml").write_text(TEAM)
    w.settings = w.settings.model_copy(update={"channels": ChannelsConfig()})
    conn = open_db(w.settings.db_path)
    try:
        install_fixture(w.settings, conn, ACME, {"cli.py": ACME_CLI})
    finally:
        conn.close()
    fake = FakeChannel("slack", load_principals(home / "principals.yaml"), vouch=True)
    daemon = w.daemon = Daemon(
        w.settings,
        model=RunModel(),
        osa_runner=w.osa,
        ops_runner=FakeOpsRunner(),
        secrets=SecretStore(w.keychain),
        channels={"slack": fake},
    )
    attach_claude(w, daemon)
    task = asyncio.create_task(daemon.run())
    assert daemon.stack is not None
    hub = daemon.stack.channel
    await until(lambda: hub.health()["last_read_at"] is not None, 10, "the channels to read")
    try:
        yield w, daemon, fake
    finally:
        if not task.done():
            daemon.stop()
        assert await asyncio.wait_for(task, 20) == 0
        w.daemon = None


class Slack:
    """Talk to the daemon as one Slack user; ``said`` waits for the next text sent to them."""

    def __init__(self, fake: FakeChannel, uid: str, principal: str) -> None:
        self.fake, self.uid, self.principal = fake, uid, principal
        self.seen = 0

    def texts(self) -> list[str]:
        return [m.text for m in self.fake.sent if m.principal == self.principal]

    async def next(self, what: str) -> str:
        n = self.seen + 1
        await until(lambda: len(self.texts()) >= n, 60, what)
        self.seen = n
        return self.texts()[n - 1]

    async def say(self, text: str, *, thread: str | None = None) -> str:
        assert self.fake.inject(self.uid, text, thread=thread), f"{self.uid} wasn't submitted"
        return await self.next(f"the reply to {text!r}")


async def test_members_file_tickets_but_never_deploy_or_start_work(
    tmp_path: Path, resonant_home: Path, chat: FakeChatDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with team(tmp_path, resonant_home, chat, monkeypatch) as (_w, d, fake):
        for uid, name in ((CAROL, "carol"), (STRANGER, f"slack:{STRANGER}")):
            user = Slack(fake, uid, name)
            if uid == STRANGER:
                user.seen = len(user.texts())
            filed = await user.say('/acme file_ticket "login is broken"')
            assert filed != NOT_ALLOWED and "file" in filed.lower(), filed
            assert await user.say("/acme prod_deploy api") == NOT_ALLOWED
            assert await user.say(f"/run {REPO} fix the login bug") == WORK_LINE
            assert await user.say("/merge R1") == WORK_LINE
            assert await user.say("/kill") == NOT_ALLOWED
            assert await user.say("/resume") == NOT_ALLOWED
            # Claude offers them only what they may request (no start_run, no prod_deploy)
            assert d.stack is not None and d.stack.brain is not None
            names = {(s.extension, s.name) for s in d.stack.brain.tools_for(name)}
            assert ("acme", "file_ticket") in names and ("acme", "prod_deploy") not in names
            assert (None, "start_run") not in names and (None, "merge_run") not in names
        assert kv_get(d.conn, "paused") is False
        rows = d.conn.execute(
            "SELECT tool, decision FROM audit_log WHERE action = 'gate.evaluate' "
            "AND extension = 'acme' ORDER BY id"
        ).fetchall()
        assert [(r["tool"], r["decision"]) for r in rows] == [("file_ticket", "Allow")] * 2


async def test_bob_starts_a_run_and_approves_his_own_gated_builtin(
    tmp_path: Path, resonant_home: Path, chat: FakeChatDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with team(tmp_path, resonant_home, chat, monkeypatch) as (_w, d, fake):
        bob = Slack(fake, BOB, "bob")
        started = await bob.say(f"/run {REPO} fix the typo in the README")
        assert started.startswith("On it: R1"), started
        await until(
            lambda: d.conn.execute("SELECT 1 FROM runs WHERE code = 'R1'").fetchone() is not None,
            20,
            "the run row",
        )
        # A gated builtin: clearing notes is L1 and always asks, of alice and bob.
        assert await bob.say("/note buy milk") == 'Saved note 1: "buy milk"'
        prompt = ""
        fake.inject(BOB, "/notes clear")
        while not prompt.startswith("["):
            prompt = await bob.next("bob's approval prompt")
        code = re.match(r"^\[([A-Z0-9]+)\]", prompt)
        assert code is not None
        (row,) = d.conn.execute(
            "SELECT approvers, requested_by FROM approvals WHERE code = ?", (code.group(1),)
        ).fetchall()
        assert '"bob"' in row["approvers"] and '"alice"' in row["approvers"]
        # PER-320: one prompt, in bob's thread (every approver answers it there); no DMs
        prompts = [m for m in fake.sent if m.text.startswith(f"[{code.group(1)}]")]
        assert [(m.principal, m.mention) for m in prompts] == [("bob", ())]
        assert prompts[0].thread is not None
        fake.inject(BOB, f"yes {code.group(1)}")
        await until(
            lambda: (
                d.conn.execute(
                    "SELECT status FROM approvals WHERE code = ? AND status = 'approved'",
                    (code.group(1),),
                ).fetchone()
                is not None
            ),
            20,
            "bob's own approval",
        )
        (decided,) = d.conn.execute(
            "SELECT decided_by FROM approvals WHERE code = ?", (code.group(1),)
        ).fetchall()
        assert decided["decided_by"] == "bob"


async def test_another_approver_answers_the_prompt_in_the_askers_thread(
    tmp_path: Path, resonant_home: Path, chat: FakeChatDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PER-320: bob asks in a thread; the one prompt is there, and alice's typed
    # "yes <code>" in that thread approves it (he got no copy of his own)
    async with team(tmp_path, resonant_home, chat, monkeypatch) as (_w, d, fake):
        bob = Slack(fake, BOB, "bob")
        thread = "C0TEAM:1700000000.000100"
        assert await bob.say("/note buy milk", thread=thread) == 'Saved note 1: "buy milk"'
        fake.inject(BOB, "/notes clear", thread=thread)
        prompt = ""
        while not prompt.startswith("["):
            prompt = await bob.next("the prompt in the thread")
        code = re.match(r"^\[([A-Z0-9]+)\]", prompt)
        assert code is not None
        sent = [m for m in fake.sent if m.text.startswith(f"[{code.group(1)}]")]
        assert [(m.principal, m.thread) for m in sent] == [("bob", thread)]
        assert fake.inject(ALICE, f"yes {code.group(1)}", thread=thread)
        await until(
            lambda: (
                d.conn.execute(
                    "SELECT decided_by FROM approvals WHERE code = ? AND status = 'approved'",
                    (code.group(1),),
                ).fetchone()
                is not None
            ),
            20,
            "alice's approval in bob's thread",
        )
        (decided,) = d.conn.execute(
            "SELECT decided_by FROM approvals WHERE code = ?", (code.group(1),)
        ).fetchall()
        assert decided["decided_by"] == "alice"
        assert not [m for m in fake.sent if m.principal == "alice" and m.thread != thread]


async def test_bob_has_no_admin_and_pauses_this_instance_only(
    tmp_path: Path, resonant_home: Path, chat: FakeChatDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with team(tmp_path, resonant_home, chat, monkeypatch) as (_w, d, fake):
        bob = Slack(fake, BOB, "bob")
        for admin in ("/update", "/ext list", "/ext run acme/x", "/pulse"):
            assert await bob.say(admin) == NOT_ALLOWED, admin

        assert await bob.say("pause") == KILL_REPLY
        assert kv_get(d.conn, "paused") is True and kv_get(d.conn, "autonomy") == "off"
        assert killswitch.paused_by(d.conn) == "approver:bob"
        carol = Slack(fake, CAROL, "carol")
        assert await carol.say("/resume") == NOT_ALLOWED
        assert kv_get(d.conn, "paused") is True
        assert await bob.say("resume") == RESUME_REPLY
        assert kv_get(d.conn, "paused") is False and killswitch.paused_by(d.conn) is None

        killswitch.engage(d.conn, actor=killswitch.SIBLING_SOURCE)  # personal's /kill
        assert await bob.say("resume") == (
            "Alice paused everything from personal Resonant; he resumes it there."
        )
        assert kv_get(d.conn, "paused") is True
        assert killswitch.paused_by(d.conn) == killswitch.SIBLING_SOURCE


# --- PER-294: a run's questions and checks go to its thread ----------------------------------

QUESTION = "Fix both READMEs or just the top one?"
CHECK = "acme-api:deploy:deploy acme-api to prod"


@pytest.mark.parametrize("answerer", [(BOB, "bob"), (ALICE, "alice")])
async def test_a_workers_question_goes_to_its_thread_and_only_staff_answer(
    tmp_path: Path,
    resonant_home: Path,
    chat: FakeChatDB,
    monkeypatch: pytest.MonkeyPatch,
    answerer: tuple[str, str],
) -> None:
    """Bob starts a run in a thread; its question goes to that thread, addressed to him.
    Carol's reply there is refused; the requester's (Bob) or an approver's (Alice) is
    accepted, and the run's outcome lands in the thread too."""
    async with team(tmp_path, resonant_home, chat, monkeypatch, extra=["--ask", QUESTION]) as (
        w,
        _d,
        fake,
    ):
        bob = Slack(fake, BOB, "bob")
        started = await bob.say(f"/run {REPO} fix the typo in the README")
        assert started.startswith("On it: R1"), started
        run_thread = f"slack-in:{fake.injected}"
        assert await bob.next("the question") == f"R1 asks: {QUESTION}"
        asked = next(m for m in fake.sent if m.text == f"R1 asks: {QUESTION}")
        assert asked.principal == "bob" and asked.thread == run_thread
        await until(settled(w, "R1", "waiting"), 20, "the question wait")
        carol = Slack(fake, CAROL, "carol")
        # (free text in the thread is refused the same way: test_relay; no relay model here)
        assert await carol.say("R1 just the top one", thread=run_thread) == (
            "Only Bob or Alice can answer R1."
        )
        (row,) = w.conn.execute("SELECT status FROM run_questions WHERE run_code = 'R1'").fetchall()
        assert row["status"] == "open"
        uid, name = answerer
        who = Slack(fake, uid, name)
        who.seen = len(who.texts())
        assert await who.say("R1 just the top one", thread=run_thread) == "→ R1"
        await until(lambda: any("opened PR #41" in m.text for m in fake.sent), 30, "the end")
        ended = next(m for m in fake.sent if "opened PR #41" in m.text)
        assert ended.principal == "bob" and ended.thread == run_thread


async def test_a_workers_check_asks_the_requester_in_its_thread(
    tmp_path: Path, resonant_home: Path, chat: FakeChatDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bob's run checks a deploy: the prompt goes to Bob in the run's thread (Alice gets
    his own copy); Bob's ``yes`` approves it. Carol can't."""
    async with team(tmp_path, resonant_home, chat, monkeypatch, extra=["--check", CHECK]) as (
        w,
        _d,
        fake,
    ):
        bob = Slack(fake, BOB, "bob")
        assert (await bob.say(f"/run {REPO} fix the typo in the README")).startswith("On it")
        run_thread = f"slack-in:{fake.injected}"
        prompt = await bob.next("the check's prompt")
        code = re.match(r"^\[([A-Z0-9]+)\]", prompt)
        assert code is not None, prompt
        sent = next(m for m in fake.sent if m.text == prompt and m.principal == "bob")
        assert sent.thread == run_thread
        (row,) = w.conn.execute(
            "SELECT approvers FROM approvals WHERE code = ?", (code.group(1),)
        ).fetchall()
        assert row["approvers"] == '["bob", "alice"]'
        await until(settled(w, "R1", "waiting"), 20, "the check wait")
        carol = Slack(fake, CAROL, "carol")
        assert fake.inject(CAROL, f"yes {code.group(1)}", thread=run_thread)
        await carol.next("carol's refusal")
        (status,) = w.conn.execute(
            "SELECT status FROM approvals WHERE code = ?", (code.group(1),)
        ).fetchall()
        assert status["status"] == "pending"
        fake.inject(BOB, f"yes {code.group(1)}", thread=run_thread)
        await until(
            lambda: (
                w.conn.execute(
                    "SELECT 1 FROM approvals WHERE code = ? AND decided_by = 'bob'",
                    (code.group(1),),
                ).fetchone()
                is not None
            ),
            20,
            "bob's yes",
        )
