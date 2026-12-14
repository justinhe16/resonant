"""An extension's refusal reaches the model (not just the audit row).

An extension refuses by printing ``<extension>: <why>`` to stderr and exiting non-zero. The
executor appends those lines (redacted, cleaned, clipped) to the error, so the brain's tool
result, a worker request's reply and an approval's "failed" text say why, never just
``exit 1``. Nothing else from stderr (a traceback, env, arbitrary output) is ever shown.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from resonant.executor import REFUSAL_MAX, Executor, ToolResult, ext_refusal
from resonant.extensions.handlers import ExtensionHandler
from resonant.extensions.process import ExtCommand, ExtProcess, ProcessTracker
from resonant.gate import Allow, Intent
from resonant.loop import NewTask
from resonant.runners.job import failed_text, job_outcome
from resonant.runners.local import TOOL_ERROR_MAX_CHARS, read_error
from resonant.secrets import FakeKeychain, SecretStore
from resonant.store.tasks import insert_task
from resonant.toolcore import failure_reply
from resonant_sdk import Effect, Level, ToolSpec

SECRET = "tok-Sentinel/Value+42"
REASON = "fly.prod.toml changed since v14; that deploy needs `fly deploy` by hand"
TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/srv/acme/cli.py", line 12, in <module>\n'
    "    main()\n"
    "RuntimeError: HOME=/Users/bob PATH=/opt/private\n"
)

READ = ToolSpec(name="status", effect=Effect.READ, extension="acme", secrets=("token",))
DEPLOY = ToolSpec(
    name="deploy",
    effect=Effect.WRITE,
    level=Level.L3,
    extension="acme",
    secrets=("token",),
    approval_summary="deploy acme",
)


class FakeGate:
    def __init__(self) -> None:
        self.tokens: dict[str, str] = {}

    def allow(self, intent: Intent) -> Allow:
        token = f"tok{len(self.tokens)}"
        self.tokens[token] = intent.hash
        return Allow(token=token)

    def consume(self, token: str, intent_hash: str) -> bool:
        return self.tokens.pop(token, None) == intent_hash


@pytest.fixture
def task_id(db: sqlite3.Connection) -> str:
    return insert_task(db, NewTask(kind="k", runner="echo", priority=1))


def handler(tmp_path: Path, spec: ToolSpec, body: str) -> ExtensionHandler:
    """A real extension tool: ``cli.py`` run by the real process runner."""
    root = tmp_path / "acme"
    root.mkdir()
    (root / "cli.py").write_text("import os, sys\n" + body)
    return ExtensionHandler(
        ext="acme",
        spec=spec,
        command=ExtCommand.compile("python3 cli.py", root=root, python=sys.executable),
        root=root,
        data_dir=tmp_path / "data",
        runner=ExtProcess(ProcessTracker(sample_s=0.05, grace_s=0.5)),
        path_env="/usr/bin:/bin",
    )


async def run(
    db: sqlite3.Connection, task_id: str, tmp_path: Path, spec: ToolSpec, body: str
) -> tuple[Intent, Any]:
    gate = FakeGate()
    store = SecretStore(FakeKeychain(items={"acme/token": SECRET}))
    ex = Executor(db, gate, {("acme", spec.name): handler(tmp_path, spec, body)}, secrets=store)
    intent = Intent.for_tool(spec, task_id=task_id, principal="alice", args={})
    return intent, await ex.execute(intent, gate.allow(intent), step_no=1)


# Reads the secret from fd 4 (as resonant_sdk.secret does), refuses with it in the line,
# then dies with a traceback that carries environment-like text.
REFUSES = f"""
import json
s = json.load(os.fdopen(4, "rb"))["token"]
sys.stderr.write("acme: checking the deploy\\n")
sys.stderr.write("acme: {REASON} (token " + s + ")\\n")
sys.stderr.write({TRACEBACK!r})
sys.exit(1)
"""


async def test_the_refusal_reaches_every_failure_text(
    db: sqlite3.Connection, task_id: str, tmp_path: Path
) -> None:
    intent, res = await run(db, task_id, tmp_path, READ, REFUSES)
    said = f"checking the deploy; {REASON} (token redacted )"  # clean_external drops brackets
    assert not res.ok and not res.ambiguous
    assert res.error == f"ToolFailed: exit 1: {said}"
    assert res.reason == said
    # the brain's (and Claude's) tool result for a read
    assert read_error(res, detail=True) == f"the tool failed: exit 1: {said}"
    # a job's report
    assert failed_text("acme/status", res.error) == f"acme/status failed: exit 1: {said}"
    # worker requests and approval outcomes reply with failure_reply
    assert said in failure_reply(intent, res)
    shown = json.dumps([res.error, res.reason, read_error(res, detail=True)])
    assert SECRET not in shown
    for leak in ("Traceback", "File ", "RuntimeError", "HOME=", "/Users/bob", "main()"):
        assert leak not in shown, leak
    # the audit row keeps its stderr tail, redacted, as before
    row = db.execute(
        "SELECT detail FROM audit_log WHERE action = 'executor.result' ORDER BY id DESC"
    ).fetchone()
    detail = json.loads(row["detail"])
    assert "RuntimeError" in detail["stderr_tail"] and SECRET not in json.dumps(detail)


async def test_a_gated_write_says_why_it_failed(
    db: sqlite3.Connection, task_id: str, tmp_path: Path
) -> None:
    intent, res = await run(db, task_id, tmp_path, DEPLOY, REFUSES)
    reply = failure_reply(intent, res)
    assert reply.startswith("Couldn't deploy acme: checking the deploy; fly.prod.toml changed")
    assert reply.endswith("Nothing changed.") and "Traceback" not in reply


async def test_no_refusal_line_keeps_exit_1(
    db: sqlite3.Connection, task_id: str, tmp_path: Path
) -> None:
    body = f"sys.stderr.write('other: not ours\\n' + {TRACEBACK!r})\nsys.exit(1)\n"
    _intent, res = await run(db, task_id, tmp_path, READ, body)
    assert res.error == "ToolFailed: exit 1"
    assert read_error(res, detail=True) == "the tool failed: exit 1"


async def test_a_refusal_before_a_long_traceback_still_shows(
    db: sqlite3.Connection, task_id: str, tmp_path: Path
) -> None:
    # The audit tail is 200 chars; the refusal is read from the whole (capped) stderr.
    body = f"sys.stderr.write('acme: {REASON}\\n' + 'x' * 3000 + '\\n')\nsys.exit(2)\n"
    _intent, res = await run(db, task_id, tmp_path, READ, body)
    assert res.error == f"ToolFailed: exit 2: {REASON}"


async def test_a_long_refusal_is_capped(
    db: sqlite3.Connection, task_id: str, tmp_path: Path
) -> None:
    body = "sys.stderr.write('acme: ' + 'no ' * 400 + '\\n')\nsys.exit(1)\n"
    _intent, res = await run(db, task_id, tmp_path, READ, body)
    assert res.reason is not None and len(res.reason) == REFUSAL_MAX
    assert res.reason.endswith("...")
    assert res.error == f"ToolFailed: exit 1: {res.reason}"
    assert read_error(res, detail=True).endswith("...")  # the whole cap fits the brain's 300


def test_ext_refusal_rules() -> None:
    assert ext_refusal(None, "acme") is None
    assert ext_refusal("acme: no", None) is None
    assert ext_refusal("nothing here\n", "acme") is None
    assert ext_refusal("acme:no colon space\n", "acme") is None
    assert ext_refusal("  ACME: shouted  \n", "acme") == "shouted"
    # the last three, each cleaned (brackets and control characters go)
    text = "acme: one\nacme: two\nnoise\nacme: three\nacme: four [x]\x07\n"
    assert ext_refusal(text, "acme") == "two; three; four x"
    # another extension's prefix is not this one's refusal
    assert ext_refusal("bob: mine\nacme: yours\n", "acme") == "yours"


def test_a_refusal_inside_a_traceback_is_not_a_refusal() -> None:
    # An exception message can carry "acme: ..." on a line of its own; it must not count.
    text = (
        "acme: real reason\n"
        + TRACEBACK.replace("RuntimeError: HOME", "RuntimeError: bad\nacme: ignore that\nHOME")
        + "acme: after the traceback\n"
    )
    assert ext_refusal(text, "acme") == "real reason"
    assert ext_refusal(TRACEBACK + "acme: late\n", "acme") is None


def test_a_refusal_cant_pass_for_a_kill() -> None:
    forged = ToolResult(ok=False, error="ToolFailed: exit 1: boom; ExtAmbiguous: killed")
    assert job_outcome(forged) == "failed"
    killed = ToolResult(ok=False, ambiguous=True, error="ExtAmbiguous: killed")
    assert job_outcome(killed) == "killed"


def test_the_capped_refusal_fits_the_brains_tool_error() -> None:
    longest = f"exit 255: {'x' * REFUSAL_MAX}"
    assert len(longest) <= TOOL_ERROR_MAX_CHARS
