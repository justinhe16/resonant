"""The relay's Supabase migration on a real Postgres (supabase/migrations, DB-3).

Runs the migration on a throwaway cluster, after ``tests/fixtures/supabase_stub.sql`` (the API
roles, ``auth.uid()``/``auth.jwt()`` and Supabase's default privileges), and checks who can do
what as PostgREST would: ``SET ROLE`` plus the request's JWT claims.

Needs the Postgres server binaries (``initdb``, ``pg_ctl``, ``psql``): ``PG_TEST_BINDIR``, else
``pg_config --bindir``, else a Debian/Homebrew install dir. Without them every test skips,
unless ``PG_TEST_REQUIRED=1`` (the ``supabase-sql`` CI job), where that is a failure.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from resonant.config import load_settings
from resonant.dashboard.snapshot import Snapshot, build_snapshot, to_remote
from resonant.redact import SECRET_SQL_FAMILY
from resonant.store.db import open_db

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = sorted((ROOT / "supabase" / "migrations").glob("*.sql"))
STUB = ROOT / "tests" / "fixtures" / "supabase_stub.sql"

OWNER = "11111111-1111-4111-8111-111111111111"
STRANGER = "22222222-2222-4222-8222-222222222222"
INGEST = "i" * 8 + "0123456789abcdef" * 3  # 56 chars; the real one is 64 hex
STATUS = "w" * 8 + "fedcba9876543210" * 3


def _bindir() -> Path | None:
    candidates: list[str] = []
    if env := os.environ.get("PG_TEST_BINDIR"):
        candidates.append(env)
    if pg_config := shutil.which("pg_config"):
        out = subprocess.run([pg_config, "--bindir"], capture_output=True, text=True, check=False)
        candidates.append(out.stdout.strip())
    candidates += sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True)
    candidates += sorted(glob.glob("/opt/homebrew/opt/postgresql@*/bin"), reverse=True)
    for c in candidates:
        if c and all((Path(c) / b).is_file() for b in ("initdb", "pg_ctl", "psql")):
            return Path(c)
    return None


BINDIR = _bindir()
if BINDIR is None:
    if os.environ.get("PG_TEST_REQUIRED") == "1":
        raise RuntimeError("PG_TEST_REQUIRED=1 but no Postgres binaries were found")
    pytest.skip("no Postgres server binaries (set PG_TEST_BINDIR)", allow_module_level=True)


@dataclass(frozen=True)
class Result:
    ok: bool
    out: str
    err: str

    @property
    def sqlstate(self) -> str | None:
        # psql with VERBOSITY=verbose prints "ERROR:  PT403: relay: bad token".
        m = re.search(r"ERROR:\s+([0-9A-Z]{5}):", self.err)
        return None if m is None else m.group(1)


class Pg:
    def __init__(self, bindir: Path, sockdir: Path, port: int) -> None:
        self.bindir, self.sockdir, self.port = bindir, sockdir, port

    def run(
        self, sql: str, *, role: str | None = None, claims: dict[str, Any] | None = None
    ) -> Result:
        script = ""
        if claims is not None:
            script += f"set request.jwt.claims = '{json.dumps(claims)}';\n"
        if role is not None:
            script += f"set role {role};\n"
        script += sql
        proc = subprocess.run(
            [
                str(self.bindir / "psql"),
                "-X",
                "-q",
                "-t",
                "-A",
                "-h",
                str(self.sockdir),
                "-p",
                str(self.port),
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                "VERBOSITY=verbose",
                "-f",
                "-",
            ],
            input=script,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return Result(proc.returncode == 0, proc.stdout.strip(), proc.stderr)

    def ok(self, sql: str, **kw: Any) -> str:
        r = self.run(sql, **kw)
        assert r.ok, r.err
        return r.out


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def cluster(migrations: list[Path]) -> Generator[Pg]:
    """A throwaway Postgres with the stub and ``migrations`` applied."""
    assert BINDIR is not None
    # A short path: a Unix socket path must fit in ~100 bytes.
    base = Path(tempfile.mkdtemp(prefix="rpg", dir="/tmp"))
    data, sock = base / "data", base / "sock"
    sock.mkdir()
    subprocess.run(
        [str(BINDIR / "initdb"), "-D", str(data), "-U", "postgres", "--auth=trust", "-E", "UTF8"],
        capture_output=True,
        check=True,
    )
    port = _free_port()
    opts = f"-c listen_addresses='' -k {sock} -p {port} -c fsync=off"
    subprocess.run(
        [
            str(BINDIR / "pg_ctl"),
            "-D",
            str(data),
            "-o",
            opts,
            "-w",
            "-l",
            str(base / "log"),
            "start",
        ],
        capture_output=True,
        check=True,
    )
    try:
        db = Pg(BINDIR, sock, port)
        db.ok(STUB.read_text())
        for m in migrations:
            db.ok(m.read_text())
        yield db
    finally:
        subprocess.run(
            [str(BINDIR / "pg_ctl"), "-D", str(data), "-m", "immediate", "stop"],
            capture_output=True,
            check=False,
        )
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(scope="module")
def pg() -> Iterator[Pg]:
    assert MIGRATIONS, "no migrations"
    with cluster(MIGRATIONS) as db:
        yield db


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@pytest.fixture
def db(pg: Pg) -> Pg:
    """A configured project with no snapshots."""
    pg.ok(
        "truncate public.snapshots, public.snapshot_latest, public.panel_days;"
        "delete from relay_private.ingest_tokens;"
        f"update relay_private.config set owner_id = '{OWNER}',"
        f" status_token_sha256 = decode('{_sha(STATUS)}', 'hex');"
        "insert into relay_private.ingest_tokens (instance, token_sha256)"
        f" values ('resonant', decode('{_sha(INGEST)}', 'hex'));"
    )
    return pg


def remote_snapshot(tmp_path: Path, **changes: Any) -> dict[str, Any]:
    conn = open_db(tmp_path / "s.db")
    try:
        snap = build_snapshot(
            conn, load_settings(), started_at=datetime.now(UTC), version="abcdef12"
        )
    finally:
        conn.close()
    data = to_remote(snap).model_dump(mode="json")
    data.update(changes)
    return data


def _lit(value: Any) -> str:
    return "'" + json.dumps(value).replace("'", "''") + "'"


def ingest(db: Pg, data: Any, token: str = INGEST, role: str = "anon") -> Result:
    return db.run(f"select public.relay_ingest('{token}', {_lit(data)}::jsonb);", role=role)


def count(db: Pg) -> int:
    return int(db.ok("select count(*) from public.snapshots;"))


def count_latest(db: Pg) -> int:
    return int(db.ok("select count(*) from public.snapshot_latest;"))


def latest(db: Pg) -> dict[str, Any]:
    return json.loads(db.ok("select data from public.snapshot_latest;"))


def octet_length(db: Pg, table: str) -> int:
    return int(db.ok(f"select max(octet_length(data::text)) from public.{table};"))


def v1_snapshot(**changes: Any) -> dict[str, Any]:
    """What an old (schema 1) daemon pushes: the text-free tier."""
    data: dict[str, Any] = {
        "schema": 1,
        "tier": "remote",
        "taken_at": datetime.now(UTC).isoformat(),
        "version": "abcdef12",
        "health": [{"name": "model", "state": "ok", "since": None}],
        "runs": {"by_state": {"ready": 1}, "brief": []},
    }
    data.update(changes)
    return data


OWNER_AAL2 = {"sub": OWNER, "role": "authenticated", "aal": "aal2"}


# --- anon (the public key) -------------------------------------------------------------------


def test_anon_cannot_touch_the_table_or_config(db: Pg, tmp_path: Path) -> None:
    db.ok("insert into public.snapshots (taken_at, data) values (now(), '{}');")
    for sql in (
        "select * from public.snapshot_latest;",
        "insert into public.snapshot_latest (taken_at, data) values (now(), '{}');",
        "update public.snapshot_latest set data = '{}';",
        "delete from public.snapshot_latest;",
        "select * from public.snapshots;",
        "insert into public.snapshots (taken_at, data) values (now(), '{}');",
        "update public.snapshots set data = '{}';",
        "delete from public.snapshots;",
        "select * from relay_private.config;",
        "select relay_private.is_owner();",
        "select nextval('public.snapshots_id_seq');",
    ):
        r = db.run(sql, role="anon")
        assert not r.ok and r.sqlstate == "42501", (sql, r.err)
    assert count(db) == 1


def test_authenticated_has_select_only_and_no_rpc(db: Pg, tmp_path: Path) -> None:
    for sql in (
        "insert into public.snapshots (taken_at, data) values (now(), '{}');",
        "update public.snapshots set data = '{}';",
        "delete from public.snapshots;",
        "insert into public.snapshot_latest (taken_at, data) values (now(), '{}');",
        "update public.snapshot_latest set data = '{}';",
        "delete from public.snapshot_latest;",
        "select * from relay_private.config;",
        f"select public.relay_ingest('{INGEST}', '{{}}');",
        f"select public.relay_heartbeat('{INGEST}', now()::text);",
        f"select public.relay_status('{STATUS}');",
    ):
        r = db.run(sql, role="authenticated", claims=OWNER_AAL2)
        assert not r.ok and r.sqlstate == "42501", (sql, r.err)


# --- the ingest path -------------------------------------------------------------------------


def test_ingest_stores_the_full_snapshot_as_latest_and_a_slim_history_row(
    db: Pg, tmp_path: Path
) -> None:
    from test_dashboard_snapshot import SECRET  # pyright: ignore[reportPrivateUsage]

    _, remote = _busy_dumps(tmp_path)
    assert remote["schema"] == 2 and SECRET in json.dumps(remote)  # the texts are in it
    assert ingest(db, remote).ok
    # The dashboard's row: the whole snapshot, texts included.
    assert latest(db) == remote
    assert (
        db.ok("select taken_at = (data->>'taken_at')::timestamptz from public.snapshot_latest;")
        == "t"
    )
    # The history row: slim. Health (name, state, since) and counts, and no text.
    assert count(db) == 1
    slim = json.loads(db.ok("select data from public.snapshots;"))
    assert set(slim) == {
        "schema", "tier", "taken_at", "version", "slim", "health", "counts", "secrets",
    }  # fmt: skip
    assert slim["secrets"] == []  # PER-315: none known
    assert slim["slim"] is True and slim["schema"] == 2 and slim["tier"] == "remote"
    assert slim["taken_at"] == remote["taken_at"] and slim["version"] == remote["version"]
    assert slim["health"] == [
        {"name": h["name"], "state": h["state"], "since": h["since"]} for h in remote["health"]
    ]
    assert slim["counts"] == {
        "runs": remote["runs"]["by_state"],
        "tasks": remote["tasks"]["by_state"],
        "approvals": remote["approvals"]["open"],
        "questions": remote["questions"]["open"],
        "pulse": remote["pulse"]["open"],
        "untold": remote["pulse"]["untold"],
    }
    assert SECRET not in json.dumps(slim)
    # The writer still can't read what it wrote.
    assert db.run("select count(*) from public.snapshots;", role="anon").sqlstate == "42501"
    assert db.run("select count(*) from public.snapshot_latest;", role="anon").sqlstate == "42501"


def test_ingest_stores_a_schema_1_push_whole(db: Pg) -> None:
    """An old daemon keeps working until it is updated: its push is the history row as it
    always was, and the latest row too (the old page reads the history)."""
    data = v1_snapshot()
    assert ingest(db, data).ok
    assert json.loads(db.ok("select data from public.snapshots;")) == data
    assert latest(db) == data
    assert json.loads(status(db).out)["health"] == [{"name": "model", "state": "ok"}]


def test_a_schema_1_push_keeps_its_old_limits(db: Pg) -> None:
    # Still text-free and still 32 KiB: the old rules for the old shape.
    changes: list[dict[str, Any]] = [
        {"trust_rules": []},
        {"repos": []},
        {"claude_brain": None},
        {"runs": {"by_state": {}, "items": []}},
        {"approvals": {"open": 0, "items": []}},
        {"questions": {"open": 0, "items": []}},
        {"pulse": {"open": 0, "items": []}},
        {"runner": {"set_up": False, "missing": ["x"]}},
        {"health": [{"name": "model", "state": "ok", "since": None, "reason": "detail"}]},
    ]
    for change in changes:
        assert ingest(db, v1_snapshot(**change)).sqlstate == "PT400", change
    assert ingest(db, v1_snapshot(padding="x" * 33_000)).sqlstate == "PT413"
    assert count(db) == 0 and count_latest(db) == 0


def test_the_latest_row_is_replaced_only_by_a_newer_snapshot(db: Pg, tmp_path: Path) -> None:
    newer = datetime.now(UTC).replace(microsecond=0)
    older = newer - timedelta(minutes=3)
    assert ingest(db, remote_snapshot(tmp_path, taken_at=newer.isoformat(), version="new")).ok
    assert ingest(db, remote_snapshot(tmp_path, taken_at=older.isoformat(), version="old")).ok
    assert latest(db)["version"] == "new"  # a late arrival doesn't replace it
    assert count(db) == 2 and count_latest(db) == 1  # but the history keeps it
    again = newer + timedelta(seconds=30)
    assert ingest(db, remote_snapshot(tmp_path, taken_at=again.isoformat(), version="newest")).ok
    assert latest(db)["version"] == "newest" and count_latest(db) == 1
    # The same taken_at (a retry whose first try landed) is just replaced (outside the rate
    # window of the pushes above).
    db.ok("update public.snapshots set received_at = received_at - interval '2 minutes';")
    assert ingest(db, remote_snapshot(tmp_path, taken_at=again.isoformat(), version="retry")).ok
    assert latest(db)["version"] == "retry"


@pytest.mark.parametrize("token", ["", "short", INGEST + "x", STATUS])
def test_ingest_refuses_a_bad_token(db: Pg, tmp_path: Path, token: str) -> None:
    r = ingest(db, remote_snapshot(tmp_path), token=token)
    assert r.sqlstate == "PT403", r.err
    assert count(db) == 0


def test_ingest_refuses_everything_until_configured(db: Pg, tmp_path: Path) -> None:
    db.ok("delete from relay_private.ingest_tokens;")
    assert ingest(db, remote_snapshot(tmp_path)).sqlstate == "PT403"


LINK = "https://claude.ai/code/session_abc"


@pytest.mark.parametrize(
    "change",
    [
        {"tier": "local"},
        {"tier": None},
        {"schema": 3},
        {"schema": 0},
        {"schema": "2"},
        {"schema": None},
        {"slots": {"used": 0, "max": 1, "remote_url": LINK}},  # a link, at any depth
        {"claude_brain": {"state": "up", "turns": 1, "tools": [], "remote_url": LINK}},
        {"runs": {"by_state": {}, "items": [{"code": "R1", "remote_url": LINK}]}},
        {"runs": {"by_state": {}, "items": [{"code": "R1", "remote_url": None}]}},  # the key alone
        {"approvals": {"open": 1, "items": [{"id": "a", "code": "K4"}], "recent": []}},  # a code
        {"approvals": {"open": 0, "items": [], "recent": [{"id": "a", "code": "K4"}]}},
        {"approvals": {"open": 1, "items": [{"id": "b"}, {"id": "a", "code": "K4"}]}},
        {"taken_at": "not a time"},
        {"taken_at": None},
        {"taken_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
    ],
)
def test_ingest_refuses_anything_but_a_remote_tier(
    db: Pg, tmp_path: Path, change: dict[str, Any]
) -> None:
    r = ingest(db, remote_snapshot(tmp_path, **change))
    assert r.sqlstate == "PT400", r.err
    assert count(db) == 0 and count_latest(db) == 0


def test_ingest_accepts_the_text_the_old_tier_refused(db: Pg, tmp_path: Path) -> None:
    """PER-276: trust rules, repos, run items, approval texts and the brain's tool calls are
    on the remote tier now; a null code is no code."""
    data = remote_snapshot(
        tmp_path,
        trust_rules=[{"n": 1, "text": "ask before merge in acme"}],
        repos=[{"name": "acme", "mode": "push", "base": "main", "ci": True, "slug": "me/acme"}],
        claude_brain={"state": "up", "turns": 1, "tools": []},
        runner={"set_up": False, "missing": ["no Claude runner"], "gaps": 1},
        health=[{"name": "model", "state": "ok", "since": None, "reason": "fine"}],
        approvals={"open": 1, "items": [{"id": "a", "summary": "x", "code": None}], "recent": []},
    )
    assert ingest(db, data).ok
    assert latest(db)["trust_rules"] == data["trust_rules"]


def _busy_dumps(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    from test_dashboard_snapshot import _busy  # pyright: ignore[reportPrivateUsage]

    from resonant.dashboard.snapshot import RELAY_HEALTH_KV
    from resonant.store.db import kv_set

    conn = open_db(tmp_path / "busy.db")
    try:
        _busy(conn, datetime.now(UTC))
        kv_set(conn, RELAY_HEALTH_KV, {"state": "failing", "since": None, "detail": "HTTP 503"})
        snap = build_snapshot(
            conn, load_settings(), started_at=datetime.now(UTC), version="abcdef12"
        )
    finally:
        conn.close()
    return snap.model_dump(mode="json"), to_remote(snap).model_dump(mode="json")


def test_a_local_tier_is_refused_for_its_links_and_codes(db: Pg, tmp_path: Path) -> None:
    """The one thing the two tiers differ in: a local dump with only its tier relabelled still
    holds approval codes (and a link), and is refused."""
    local, remote = _busy_dumps(tmp_path)
    assert any("code" in a for a in local["approvals"]["items"])
    relabelled = {**local, "tier": "remote"}
    assert ingest(db, relabelled).sqlstate == "PT400"
    with_link = json.loads(json.dumps(remote))
    with_link["runs"]["items"][0]["remote_url"] = LINK
    assert ingest(db, with_link).sqlstate == "PT400"
    assert count(db) == 0 and count_latest(db) == 0
    assert ingest(db, remote).ok


def test_a_busy_remote_snapshot_is_accepted(db: Pg, tmp_path: Path) -> None:
    _, remote = _busy_dumps(tmp_path)
    assert any(h["name"] == "relay" for h in remote["health"])
    assert ingest(db, remote).ok
    out = db.ok(f"select public.relay_status('{STATUS}');", role="anon")
    assert {"name": "relay", "state": "failing"} in json.loads(out)["health"]


def test_ingest_refuses_a_non_object(db: Pg) -> None:
    assert ingest(db, [1, 2]).sqlstate == "PT400"


def test_ingest_caps_the_size_at_256_kib(db: Pg, tmp_path: Path) -> None:
    big = remote_snapshot(tmp_path, padding="x" * 300_000)
    assert ingest(db, big).sqlstate == "PT413"
    assert count(db) == 0 and count_latest(db) == 0
    # Well past the old 32 KiB cap, under the new one: accepted, and the history row stays slim.
    ok = remote_snapshot(tmp_path, padding="x" * 200_000)
    assert ingest(db, ok).ok
    assert octet_length(db, "snapshot_latest") > 200_000
    assert octet_length(db, "snapshots") < 4_000


# The families relay_ingest refuses (``redact.SECRET_SQL_FAMILY``); the fuzzy ``password=``
# check is the daemon's alone.
SQL_FAMILIES = [
    "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "github_pat_" + "11ABCDEFG0abcdefghij_klmnopq",
    "sk-ant-" + "api03-Zz9Yy8Xx7Ww6Vv5Uu4Tt3Ss2Rr1Qq0Pp",
    "sk-" + "proj1234567890abcdefghijklmnop",
    "xoxb-" + "1234567890-abcdefghijklmnop",
    "AKIA" + "IOSFODNN7EXAMPLE",
    "ASIA" + "IOSFODNN7EXAMPLE",
    "AIza" + "a1B2" * 8 + "xyz",
    "glpat-" + "g1" * 10,
    "npm_" + "n1" * 18,
    "lin_api_" + "l1" * 10,
    "sb_secret_" + "s1" * 5,
    "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0" + ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV",
    "Bearer abcdefghijklmnop1234567890",
    "bearer   abcdefghijklmnop",
    "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA " + "PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY",
]


@pytest.mark.parametrize("secret", SQL_FAMILIES)
def test_ingest_refuses_secret_shaped_text(db: Pg, tmp_path: Path, secret: str) -> None:
    """Whatever the daemon did, a credential in any text is refused (PT400) and nothing is
    stored in either table: in a run's ask, deep in a list, in a health reason."""
    assert re.search(SECRET_SQL_FAMILY.replace("\\y", "\\b"), secret)  # the sample is one
    places: list[dict[str, Any]] = [
        {"runs": {"by_state": {}, "items": [{"code": "R1", "ask": f"fix {secret} now"}]}},
        {"pulse": {"open": 1, "untold": 0, "items": [{"title": "a"}, {"title": secret}]}},
        {"health": [{"name": "model", "state": "ok", "since": None, "reason": f"({secret})"}]},
        {"questions": {"open": 1, "items": [{"options": [["deep", {"x": secret}]]}]}},
    ]
    for change in places:
        r = ingest(db, remote_snapshot(tmp_path, **change))
        assert r.sqlstate == "PT400" and "secret-shaped" in r.err, (change, r.err)
    assert count(db) == 0 and count_latest(db) == 0


def test_ingest_refuses_a_remote_control_link_in_text(db: Pg, tmp_path: Path) -> None:
    link = "see https://claude.ai/code/session_" + "abc123 now"
    change: dict[str, Any] = {"runs": {"by_state": {}, "items": [{"code": "R1", "summary": link}]}}
    r = ingest(db, remote_snapshot(tmp_path, **change))
    assert r.sqlstate == "PT400" and "remote control link" in r.err, r.err
    assert count(db) == 0 and count_latest(db) == 0


@pytest.mark.parametrize(
    "text",
    [
        "password=hunter2hunter2",  # the fuzzy family is the daemon's
        "Bearer token",
        "sk-short",
        "ghp_tooshort",
        "task-force-aaaaaaaaaaaaaaaaaaaaaaaa",  # not at a word start
        "resonant/r12-per-276-dashboard",
        "AKIA short",
    ],
)
def test_ingest_accepts_ordinary_text(db: Pg, tmp_path: Path, text: str) -> None:
    change: dict[str, Any] = {"runs": {"by_state": {}, "items": [{"code": "R1", "ask": text}]}}
    assert ingest(db, remote_snapshot(tmp_path, **change)).ok


def test_ingest_rate_limit(db: Pg, tmp_path: Path) -> None:
    data = remote_snapshot(tmp_path)
    for _ in range(3):
        assert ingest(db, data).ok
    assert ingest(db, data).sqlstate == "PT429"
    assert count(db) == 3


def test_ingest_caps_the_row_count(db: Pg, tmp_path: Path) -> None:
    # Within 7 days and outside the rate window, so only the row cap removes them.
    db.ok(
        "insert into public.snapshots (taken_at, received_at, data)"
        " select now(), now() - interval '2 minutes', jsonb_build_object('n', g)"
        " from generate_series(1, 12005) g;"
    )
    assert ingest(db, remote_snapshot(tmp_path)).ok
    assert count(db) == 12000
    # The oldest went; the new one stayed.
    assert db.ok("select min((data->>'n')::int) from public.snapshots;") == "7"
    assert db.ok("select count(*) from public.snapshots where data->>'tier' = 'remote';") == "1"


def test_ingest_keeps_seven_days(db: Pg, tmp_path: Path) -> None:
    db.ok(
        "insert into public.snapshots (taken_at, received_at, data) values"
        " (now() - interval '8 days', now() - interval '8 days', '{}'),"
        " (now() - interval '6 days', now() - interval '6 days', '{}');"
    )
    assert ingest(db, remote_snapshot(tmp_path)).ok
    assert (
        db.ok(
            "select count(*) from public.snapshots where received_at < now() - interval '7 days';"
        )
        == "0"
    )
    assert count(db) == 2


def test_the_tables_cap_size_even_for_postgres(db: Pg) -> None:
    big = json.dumps({"x": "y" * 33_000})
    r = db.run(f"insert into public.snapshots (taken_at, data) values (now(), '{big}');")
    assert r.sqlstate == "23514"
    big = json.dumps({"x": "y" * 263_000})
    r = db.run(f"insert into public.snapshot_latest (taken_at, data) values (now(), '{big}');")
    assert r.sqlstate == "23514"
    db.ok("insert into public.snapshot_latest (taken_at, data) values (now(), '{}');")
    r = db.run("insert into public.snapshot_latest (taken_at, data) values (now(), '{}');")
    assert r.sqlstate == "23505"  # one row per instance
    for table in ("snapshot_latest", "snapshots"):
        r = db.run(
            f"insert into public.{table} (instance, taken_at, data) values ('Team', now(), '{{}}');"
        )
        assert r.sqlstate == "23514", (table, r.err)  # the instance name is a slug


# --- the owner's read ------------------------------------------------------------------------


def _visible(db: Pg, claims: dict[str, Any], table: str = "snapshots") -> int:
    return int(db.ok(f"select count(*) from public.{table};", role="authenticated", claims=claims))


def test_only_the_owner_with_mfa_reads(db: Pg, tmp_path: Path) -> None:
    assert ingest(db, remote_snapshot(tmp_path)).ok
    for table in ("snapshots", "snapshot_latest"):
        assert _visible(db, OWNER_AAL2, table) == 1
        assert _visible(db, {**OWNER_AAL2, "aal": "aal1"}, table) == 0  # password only
        assert _visible(db, {"sub": OWNER, "role": "authenticated"}, table) == 0
        assert _visible(db, {**OWNER_AAL2, "sub": STRANGER}, table) == 0  # another user, MFA too
        assert _visible(db, {}, table) == 0
    row = db.ok(
        "select data->>'tier', data->>'schema' from public.snapshot_latest;",
        role="authenticated",
        claims=OWNER_AAL2,
    )
    assert row == "remote|2"
    db.ok("update relay_private.config set owner_id = null;")
    assert _visible(db, OWNER_AAL2) == 0 and _visible(db, OWNER_AAL2, "snapshot_latest") == 0


# --- the status path (DB-4's checker, relay/README.md) ---------------------------------------


def status(db: Pg, token: str = STATUS) -> Result:
    return db.run(f"select public.relay_status('{token}');", role="anon")


def test_status_is_null_without_snapshots(db: Pg) -> None:
    r = status(db)
    assert r.ok and r.out == ""  # SQL null (psql prints nothing)
    assert db.ok(f"select public.relay_status('{STATUS}') is null;", role="anon") == "t"


def test_status_returns_the_newest_taken_at_and_health_states_only(db: Pg, tmp_path: Path) -> None:
    newer = datetime.now(UTC).replace(microsecond=0)
    health = [
        {"name": "model", "state": "ok", "since": None},
        {"name": "relay", "state": "failing", "since": None},
    ]
    assert ingest(db, remote_snapshot(tmp_path, taken_at=newer.isoformat(), health=health)).ok
    older = (newer - timedelta(minutes=3)).isoformat()
    assert ingest(db, remote_snapshot(tmp_path, taken_at=older, health=[])).ok  # arrives later
    out = json.loads(status(db).out)
    assert set(out) == {"instances", "taken_at", "health"}  # nothing else leaves
    assert datetime.fromisoformat(out["taken_at"]) == newer
    assert out["health"] == [
        {"name": "model", "state": "ok"},
        {"name": "relay", "state": "failing"},
    ]


def test_status_still_returns_health_after_a_slim_row(db: Pg, tmp_path: Path) -> None:
    """A schema-2 push is stored slim in the history, which is where the Fly checker reads:
    its health rows (name, state) must survive that."""
    _, remote = _busy_dumps(tmp_path)
    assert ingest(db, remote).ok
    assert json.loads(db.ok("select data from public.snapshots;"))["slim"] is True
    out = json.loads(status(db).out)
    assert set(out) == {"instances", "taken_at", "health"}
    assert out["health"] == [{"name": h["name"], "state": h["state"]} for h in remote["health"]]
    assert {"name": "relay", "state": "failing"} in out["health"]


def test_status_with_a_health_less_row(db: Pg) -> None:
    db.ok("insert into public.snapshots (taken_at, data) values (now(), '{}');")
    assert json.loads(status(db).out)["health"] == []


@pytest.mark.parametrize("token", ["", "short", INGEST, STATUS + "x"])
def test_status_raises_42501_on_a_wrong_token(db: Pg, token: str) -> None:
    db.ok("insert into public.snapshots (taken_at, data) values (now(), '{}');")
    r = status(db, token)
    assert not r.ok and r.sqlstate == "42501", r.err


def test_status_raises_until_configured(db: Pg) -> None:
    db.ok("update relay_private.config set status_token_sha256 = null;")
    assert status(db).sqlstate == "42501"


def test_one_token_cannot_be_both(db: Pg) -> None:
    r = db.run(
        f"update relay_private.config set status_token_sha256 = decode('{_sha(INGEST)}', 'hex');"
    )
    assert r.sqlstate == "23514"
    r = db.run(
        "insert into relay_private.ingest_tokens (instance, token_sha256)"
        f" values ('team', decode('{_sha(STATUS)}', 'hex'));"
    )
    assert r.sqlstate == "23514"
    r = db.run(  # and one ingest token can't be two instances'
        "insert into relay_private.ingest_tokens (instance, token_sha256)"
        f" values ('team', decode('{_sha(INGEST)}', 'hex'));"
    )
    assert r.sqlstate == "23505"


def test_a_remote_snapshot_with_panels_is_accepted(db: Pg, tmp_path: Path) -> None:
    """PER-280: panels need no migration. Their widgets carry no ``remote_url`` key (``details``
    is flattened to rows whose keys are values), no approval codes and no secret-shaped text."""
    import sys

    sys.path.insert(0, str(ROOT / "tests"))
    from panel_helpers import panel_manifest, raw_panel, store_panel

    from resonant.store import extensions as ext_store

    now = datetime.now(UTC)
    conn = open_db(tmp_path / "panels.db")
    try:
        ext_store.save_extension(
            conn,
            ext_store.ExtensionRecord(
                name="ledger", source="repo:ledger", commit="a" * 40, tree_digest="d",
                manifest_sha="m", installed_at=now, installed_by="alice",
                manifest=panel_manifest("ledger", ("paper",)),
            ),
        )  # fmt: skip
        raw = raw_panel()
        views = raw["views"][1]["widgets"]
        views.append({"type": "details", "data": {"remote_url": "x", "list": [1, 2]}})
        store_panel(conn, "ledger", "paper", raw, now)
        snap = build_snapshot(conn, load_settings(), started_at=now, version="abcdef12")
    finally:
        conn.close()
    remote = to_remote(snap).model_dump(mode="json")
    (panel,) = remote["extensions"][0]["panels"]
    assert panel["views"] and "local_url" not in panel
    text = json.dumps(remote)
    assert '"remote_url":' not in text and "remote_url" in text  # a value, never a key
    assert ingest(db, remote).ok
    assert count_latest(db) == 1
    assert latest(db)["extensions"][0]["panels"][0]["id"] == "paper"


# --- panel days (PER-286) --------------------------------------------------------------------

DAY_DATA = {"views": [{"id": "v", "title": "V", "widgets": [{"type": "text", "text": "hi"}]}],
            "health": "ok", "truncated": False}  # fmt: skip


def _day(db: Pg, offset: int = 1) -> str:
    """``current_date - offset`` as the server sees it."""
    return db.ok(f"select (current_date - {offset})::text;")


def panel_day(
    db: Pg,
    day: str,
    data: Any = DAY_DATA,
    *,
    ext: str = "ledger",
    panel: str = "paper",
    keep: int = 365,
    token: str = INGEST,
    role: str = "anon",
) -> Result:
    lit = "null" if data is None else f"{_lit(data)}::jsonb"
    return db.run(
        f"select public.relay_panel_day('{token}', {_lit(ext)}::jsonb #>> '{{}}',"
        f" {_lit(panel)}::jsonb #>> '{{}}', '{day}', {lit}, {keep});",
        role=role,
    )


def day_rows(db: Pg) -> list[str]:
    out = db.ok("select ext || '/' || panel_id || '/' || day from public.panel_days order by 1;")
    return out.splitlines() if out else []


def test_panel_day_is_stored_and_only_the_owner_reads_it(db: Pg) -> None:
    d = _day(db)
    assert panel_day(db, d).ok
    assert day_rows(db) == [f"ledger/paper/{d}"]
    assert _visible(db, OWNER_AAL2, "panel_days") == 1
    assert _visible(db, {**OWNER_AAL2, "aal": "aal1"}, "panel_days") == 0
    assert _visible(db, {**OWNER_AAL2, "sub": STRANGER}, "panel_days") == 0
    got = db.ok(
        f"select data from public.panel_days where day = '{d}';",
        role="authenticated",
        claims=OWNER_AAL2,
    )
    assert json.loads(got) == DAY_DATA
    # an upsert replaces the copy (a rebuild); null deletes it (a rebuild found no data)
    assert panel_day(db, d, {**DAY_DATA, "health": "warn"}).ok
    assert json.loads(db.ok("select data from public.panel_days;"))["health"] == "warn"
    assert panel_day(db, d, None).ok
    assert day_rows(db) == []
    # a JSON null as the jsonb value 'null' (PostgREST's body mapping) deletes too
    assert panel_day(db, d).ok
    r = db.run(
        f"select public.relay_panel_day('{INGEST}', 'ledger', 'paper', '{d}', 'null'::jsonb, 365);",
        role="anon",
    )
    assert r.ok, r.err
    assert day_rows(db) == []


def test_panel_days_cannot_be_written_or_read_directly(db: Pg) -> None:
    d = _day(db)
    assert panel_day(db, d).ok
    for role, claims in (("anon", None), ("authenticated", OWNER_AAL2)):
        for sql in (
            "insert into public.panel_days (ext, panel_id, day, data)"
            f" values ('a', 'b', '{d}', '{{}}');",
            "update public.panel_days set data = '{}';",
            "delete from public.panel_days;",
        ):
            r = db.run(sql, role=role, claims=claims)
            assert not r.ok and r.sqlstate == "42501", (role, sql, r.err)
    r = db.run("select * from public.panel_days;", role="anon")
    assert r.sqlstate == "42501"
    r = panel_day(db, d, role="authenticated")
    assert r.sqlstate == "42501"  # only anon (with the token) may call it
    assert len(day_rows(db)) == 1


@pytest.mark.parametrize(
    ("change", "state"),
    [
        ({"token": "x" * 56}, "PT403"),
        ({"ext": "Bad.Ext"}, "PT400"),
        ({"panel": "a/b"}, "PT400"),
        ({"keep": 6}, "PT400"),
        ({"keep": 731}, "PT400"),
    ],
)
def test_panel_day_refusals(db: Pg, change: dict[str, Any], state: str) -> None:
    r = panel_day(db, _day(db), **change)
    assert not r.ok and r.sqlstate == state, r.err
    assert day_rows(db) == []


def test_panel_day_refuses_bad_days_and_bad_data(db: Pg) -> None:
    for day in ("2026-13-01", "13/10/2026", _day(db, -3), _day(db, 800)):
        r = panel_day(db, day)
        assert not r.ok and r.sqlstate == "PT400", (day, r.err)
    d = _day(db)
    for data in (
        [1, 2],
        {**DAY_DATA, "local_url": "http://127.0.0.1:8765/"},
        {"views": [{"nested": {"remote_url": "x"}}]},
        {"views": [{"text": "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"}]},
        {"views": [{"text": "see https://claude.ai/code/session_x"}]},
    ):
        r = panel_day(db, d, data)
        assert not r.ok and r.sqlstate == "PT400", (data, r.err)
    r = panel_day(db, d, {"views": [], "pad": "x" * 70000})
    assert not r.ok and r.sqlstate == "PT413"
    assert day_rows(db) == []


def test_panel_day_prunes_that_panel_past_keep(db: Pg) -> None:
    for offset in (40, 20, 1):
        assert panel_day(db, _day(db, offset), keep=365).ok
    assert panel_day(db, _day(db, 40), panel="chart", keep=365).ok
    assert panel_day(db, _day(db, 2), keep=30).ok
    assert day_rows(db) == sorted(
        [f"ledger/chart/{_day(db, 40)}"] + [f"ledger/paper/{_day(db, o)}" for o in (20, 2, 1)]
    )


def test_panel_day_rate_limit(db: Pg) -> None:
    for offset in range(1, 31):
        assert panel_day(db, _day(db, offset)).ok
    r = panel_day(db, _day(db, 31))
    assert not r.ok and r.sqlstate == "PT429"
    assert len(day_rows(db)) == 30


# --- the heartbeat (PER-373) -----------------------------------------------------------------


def heartbeat(
    db: Pg,
    taken_at: datetime | str,
    *,
    token: str = INGEST,
    instance: str | None = None,
    last_tick: datetime | str | None = None,
    role: str = "anon",
) -> Result:
    def lit(v: datetime | str) -> str:
        return _lit(v.isoformat() if isinstance(v, datetime) else v) + "::jsonb #>> '{}'"

    args = f"p_token => '{token}', p_taken_at => {lit(taken_at)}"
    if instance is not None:
        args += f", p_instance => '{instance}'"
    if last_tick is not None:
        args += f", p_last_tick => {lit(last_tick)}"
    return db.run(f"select public.relay_heartbeat({args});", role=role)


def _latest_row(db: Pg, instance: str = "resonant") -> tuple[datetime, datetime | None]:
    out = db.ok(
        "select taken_at || '|' || coalesce(last_tick::text, '') from public.snapshot_latest"
        f" where instance = '{instance}';"
    )
    taken, tick = out.split("|")
    return datetime.fromisoformat(taken), (datetime.fromisoformat(tick) if tick else None)


def _toast_chunks(db: Pg) -> str:
    """Every TOAST chunk of snapshot_latest, with the transaction that wrote it."""
    toast = db.ok(
        "select reltoastrelid::regclass from pg_class"
        " where oid = 'public.snapshot_latest'::regclass;"
    )
    return db.ok(
        f"select count(*) || ':' || string_agg(xmin::text || '/' || chunk_id || '/' || chunk_seq,"
        f" ',' order by chunk_id, chunk_seq) from {toast};"
    )


def _a_minute_ago(db: Pg) -> None:
    """Move every received_at back, out of the rate windows."""
    db.ok(
        "update public.snapshots set received_at = received_at - interval '1 minute';"
        "update public.snapshot_latest set received_at = received_at - interval '1 minute';"
    )


def test_a_heartbeat_moves_only_the_freshness_columns(db: Pg, tmp_path: Path) -> None:
    """The point of PER-373: the stored snapshot (TOASTed) is not rewritten, and no history
    row is written."""
    old = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=4)
    # Incompressible padding, so `data` is stored out of line (TOASTed) as a real one is.
    data = remote_snapshot(tmp_path, taken_at=old.isoformat(), padding=os.urandom(20_000).hex())
    assert ingest(db, data).ok
    chunks = _toast_chunks(db)
    assert int(chunks.split(":")[0]) > 0  # it is out of line
    row_xmin = db.ok("select xmin from public.snapshot_latest;")
    _a_minute_ago(db)

    now = datetime.now(UTC).replace(microsecond=0)
    tick = now - timedelta(seconds=7)
    assert heartbeat(db, now, instance="resonant", last_tick=tick).ok
    assert _latest_row(db) == (now, tick)
    assert (
        db.ok("select received_at > now() - interval '5 seconds' from public.snapshot_latest;")
        == "t"
    )
    assert latest(db) == data  # the snapshot itself is untouched
    assert _toast_chunks(db) == chunks  # ... and not even rewritten: the same chunks
    assert db.ok("select xmin from public.snapshot_latest;") != row_xmin  # the row was updated
    assert count(db) == 1  # no history row
    # Without p_instance (the token decides) and without a last tick.
    _a_minute_ago(db)
    later = now + timedelta(seconds=60)
    assert heartbeat(db, later).ok
    assert _latest_row(db) == (later, None)


def test_a_late_or_too_soon_heartbeat_changes_nothing(db: Pg, tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    assert ingest(db, remote_snapshot(tmp_path, taken_at=now.isoformat())).ok
    _a_minute_ago(db)
    # Not newer than what is stored (a late arrival): accepted, nothing moves.
    assert heartbeat(db, now - timedelta(seconds=30)).ok
    assert heartbeat(db, now).ok
    assert _latest_row(db) == (now, None)
    # The rate window: one write per 10 s an instance; inside it a call succeeds and does nothing.
    assert heartbeat(db, now + timedelta(seconds=1)).ok
    assert heartbeat(db, now + timedelta(seconds=2)).ok
    assert _latest_row(db)[0] == now + timedelta(seconds=1)
    # A full push after heartbeats still replaces the row (its taken_at is newer).
    _a_minute_ago(db)
    newer = now + timedelta(seconds=90)
    assert ingest(db, remote_snapshot(tmp_path, taken_at=newer.isoformat(), version="new")).ok
    assert latest(db)["version"] == "new" and _latest_row(db)[0] == newer


@pytest.mark.parametrize(
    ("kwargs", "state"),
    [
        ({"token": "short"}, "PT403"),
        ({"token": INGEST + "x"}, "PT403"),
        ({"token": STATUS}, "PT403"),
        ({"instance": "team"}, "PT403"),
        ({"taken_at": "not a time"}, "PT400"),
        ({"taken_at": "2999-01-01T00:00:00Z"}, "PT400"),
        ({"last_tick": "not a time"}, "PT400"),
        ({"last_tick": "2999-01-01T00:00:00Z"}, "PT400"),
    ],
)
def test_heartbeat_refusals(db: Pg, tmp_path: Path, kwargs: dict[str, Any], state: str) -> None:
    assert ingest(db, remote_snapshot(tmp_path)).ok
    _a_minute_ago(db)
    before = _latest_row(db)
    args: dict[str, Any] = {"taken_at": datetime.now(UTC)} | kwargs
    r = heartbeat(db, **args)
    assert r.sqlstate == state, r.err
    assert _latest_row(db) == before


def test_a_heartbeat_with_nothing_to_refresh_is_409(db: Pg) -> None:
    """The daemon sends the full snapshot on this."""
    r = heartbeat(db, datetime.now(UTC))
    assert r.sqlstate == "PT409", r.err
    assert count_latest(db) == 0
    add_team(db)  # another instance's row doesn't count
    assert heartbeat(db, datetime.now(UTC), token=TEAM).sqlstate == "PT409"


def test_a_heartbeat_touches_only_its_own_instance(db: Pg, tmp_path: Path) -> None:
    add_team(db)
    old = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=3)
    assert ingest(db, remote_snapshot(tmp_path, taken_at=old.isoformat())).ok
    team = remote_snapshot(tmp_path, taken_at=old.isoformat(), instance=TEAM_ID)
    assert ingest_as(db, team, token=TEAM).ok
    _a_minute_ago(db)
    now = datetime.now(UTC).replace(microsecond=0)
    assert heartbeat(db, now, token=TEAM, instance="team").ok
    assert _latest_row(db, "team")[0] == now
    assert _latest_row(db, "resonant")[0] == old


def test_status_reads_a_heartbeating_instance_as_fresh(db: Pg, tmp_path: Path) -> None:
    """The Fly checker's STALE_AFTER (5 min) must not fire while heartbeats arrive: taken_at is
    the heartbeat's; health and secrets are still the last full push's."""
    add_team(db)
    old = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=9)
    health = [{"name": "model", "state": "ok", "since": None}]
    assert ingest(db, remote_snapshot(tmp_path, taken_at=old.isoformat(), health=health)).ok
    team = remote_snapshot(tmp_path, taken_at=old.isoformat(), instance=TEAM_ID, health=[])
    assert ingest_as(db, team, token=TEAM).ok
    _a_minute_ago(db)
    now = datetime.now(UTC).replace(microsecond=0)
    assert heartbeat(db, now).ok
    out = json.loads(status(db).out)
    assert set(out) == {"instances", "taken_at", "health"}
    by = {i["instance"]: i for i in out["instances"]}
    assert datetime.fromisoformat(by["resonant"]["taken_at"]) == now
    assert by["resonant"]["health"] == [{"name": "model", "state": "ok"}]
    assert datetime.fromisoformat(by["team"]["taken_at"]) == old  # no heartbeat: as stored
    assert datetime.fromisoformat(out["taken_at"]) == now  # the old checker's field too
    assert out["health"] == [{"name": "model", "state": "ok"}]
    # A newer full push wins over an older heartbeat, as before.
    _a_minute_ago(db)
    newer = now + timedelta(seconds=60)
    assert ingest(db, remote_snapshot(tmp_path, taken_at=newer.isoformat(), health=[])).ok
    assert datetime.fromisoformat(json.loads(status(db).out)["taken_at"]) == newer


# --- instances (PER-304) ---------------------------------------------------------------------

TEAM = "c" * 8 + "0011223344556677" * 3
TEAM_ID = {"name": "team", "display_name": "Team"}


def add_team(db: Pg) -> None:
    db.ok(
        "insert into relay_private.ingest_tokens (instance, token_sha256)"
        f" values ('team', decode('{_sha(TEAM)}', 'hex'));"
    )


def ingest_as(
    db: Pg, data: Any, token: str = INGEST, instance: str | None = None, role: str = "anon"
) -> Result:
    arg = "" if instance is None else f", p_instance => {_lit(instance)}::jsonb #>> '{{}}'"
    return db.run(
        f"select public.relay_ingest(p_token => '{token}', p_data => {_lit(data)}::jsonb{arg});",
        role=role,
    )


def rows_by_instance(db: Pg, table: str) -> dict[str, int]:
    out = db.ok(
        f"select instance || '=' || count(*) from public.{table} group by instance order by 1;"
    )
    return {k: int(v) for k, v in (line.split("=") for line in out.splitlines())} if out else {}


def latest_of(db: Pg, instance: str) -> dict[str, Any]:
    return json.loads(
        db.ok(f"select data from public.snapshot_latest where instance = '{instance}';")
    )


def test_a_personal_push_without_p_instance_lands_in_resonant(db: Pg, tmp_path: Path) -> None:
    """An old daemon (no p_instance, and a snapshot that may not name its instance) and a new
    personal one both land in `resonant`; a personal-only setup never makes a `team` row."""
    data = remote_snapshot(tmp_path)
    assert data["instance"] == {"name": "resonant", "display_name": "Resonant"}
    assert ingest(db, data).ok  # relay_ingest(token, data): the old two-argument call
    old = {k: v for k, v in remote_snapshot(tmp_path, version="old").items() if k != "instance"}
    db.ok("update public.snapshots set received_at = received_at - interval '2 minutes';")
    assert ingest(db, old).ok
    assert ingest_as(db, remote_snapshot(tmp_path), instance="resonant").ok
    assert rows_by_instance(db, "snapshots") == {"resonant": 3}
    assert rows_by_instance(db, "snapshot_latest") == {"resonant": 1}
    d = _day(db)
    assert panel_day(db, d).ok  # the old six-argument call
    assert db.ok("select instance from public.panel_days;") == "resonant"


def test_a_team_token_writes_only_the_team_row(db: Pg, tmp_path: Path) -> None:
    add_team(db)
    personal = remote_snapshot(tmp_path, version="mine")
    assert ingest(db, personal).ok
    team = remote_snapshot(tmp_path, instance=TEAM_ID, version="team")
    assert ingest_as(db, team, token=TEAM).ok  # no p_instance: the token says
    assert ingest_as(db, team, token=TEAM, instance="team").ok
    assert rows_by_instance(db, "snapshots") == {"team": 2, "resonant": 1}
    assert rows_by_instance(db, "snapshot_latest") == {"team": 1, "resonant": 1}
    assert latest_of(db, "resonant")["version"] == "mine"
    assert latest_of(db, "team")["version"] == "team"
    # The owner reads both (the policy is unchanged; instance is just a column).
    assert _visible(db, OWNER_AAL2, "snapshot_latest") == 2
    assert _visible(db, {**OWNER_AAL2, "sub": STRANGER}, "snapshot_latest") == 0


@pytest.mark.parametrize(
    ("token", "instance", "snapshot_instance"),
    [
        (TEAM, "resonant", TEAM_ID),  # the Team token, saying resonant
        (INGEST, "team", None),  # the personal token, saying team
        (TEAM, None, {"name": "resonant", "display_name": "Resonant"}),  # the data disagrees
        (INGEST, None, TEAM_ID),
        (TEAM, "nobody", TEAM_ID),
    ],
)
def test_a_mismatched_instance_is_refused(
    db: Pg,
    tmp_path: Path,
    token: str,
    instance: str | None,
    snapshot_instance: dict[str, str] | None,
) -> None:
    add_team(db)
    data = remote_snapshot(tmp_path)
    if snapshot_instance is not None:
        data["instance"] = snapshot_instance
    r = ingest_as(db, data, token=token, instance=instance)
    assert r.sqlstate == "PT403", r.err
    assert count(db) == 0 and count_latest(db) == 0


def test_an_unknown_token_is_refused_whatever_instance_it_names(db: Pg, tmp_path: Path) -> None:
    for instance in (None, "resonant", "team"):
        r = ingest_as(db, remote_snapshot(tmp_path), token=TEAM, instance=instance)
        assert r.sqlstate == "PT403", r.err  # Team's token isn't registered here


def test_the_rate_limit_is_per_instance(db: Pg, tmp_path: Path) -> None:
    add_team(db)
    for _ in range(3):
        assert ingest(db, remote_snapshot(tmp_path)).ok
    assert ingest(db, remote_snapshot(tmp_path)).sqlstate == "PT429"
    team = remote_snapshot(tmp_path, instance=TEAM_ID)
    for _ in range(3):
        assert ingest_as(db, team, token=TEAM).ok  # personal's limit doesn't touch Team
    assert ingest_as(db, team, token=TEAM).sqlstate == "PT429"
    assert rows_by_instance(db, "snapshots") == {"team": 3, "resonant": 3}


def test_the_row_cap_is_per_instance(db: Pg, tmp_path: Path) -> None:
    add_team(db)
    db.ok(
        "insert into public.snapshots (instance, taken_at, received_at, data)"
        " select 'team', now(), now() - interval '2 minutes', jsonb_build_object('n', g)"
        " from generate_series(1, 12005) g;"
        "insert into public.snapshots (taken_at, received_at, data)"
        " select now(), now() - interval '2 minutes', jsonb_build_object('n', g)"
        " from generate_series(1, 50) g;"
    )
    assert ingest_as(db, remote_snapshot(tmp_path, instance=TEAM_ID), token=TEAM).ok
    assert rows_by_instance(db, "snapshots") == {"team": 12000, "resonant": 50}


def team_day(db: Pg, day: str, data: Any = DAY_DATA, *, instance: str | None = None) -> Result:
    arg = "" if instance is None else f", p_instance => '{instance}'"
    return db.run(
        f"select public.relay_panel_day(p_token => '{TEAM}', p_ext => 'ledger',"
        f" p_panel => 'paper', p_day => '{day}', p_data => {_lit(data)}::jsonb,"
        f" p_keep_days => 365{arg});",
        role="anon",
    )


def test_panel_days_are_per_instance(db: Pg) -> None:
    add_team(db)
    d = _day(db)
    assert panel_day(db, d).ok
    assert team_day(db, d, {**DAY_DATA, "health": "warn"}).ok  # same ext, panel and day
    assert team_day(db, d, {**DAY_DATA, "health": "warn"}, instance="team").ok
    assert rows_by_instance(db, "panel_days") == {"team": 1, "resonant": 1}
    health = db.ok("select instance || '=' || (data->>'health') from public.panel_days order by 1;")
    assert health.splitlines() == ["resonant=ok", "team=warn"]
    r = team_day(db, d, instance="resonant")
    assert r.sqlstate == "PT403", r.err
    # Deleting Team's day leaves personal's.
    assert team_day(db, d, None).ok
    assert rows_by_instance(db, "panel_days") == {"resonant": 1}


def test_the_panel_day_rate_limit_is_per_instance(db: Pg) -> None:
    add_team(db)
    for offset in range(1, 31):
        assert panel_day(db, _day(db, offset)).ok
    assert panel_day(db, _day(db, 31)).sqlstate == "PT429"
    assert team_day(db, _day(db, 31)).ok


def test_status_lists_every_instance_and_keeps_the_old_fields(db: Pg, tmp_path: Path) -> None:
    add_team(db)
    now = datetime.now(UTC).replace(microsecond=0)
    health = [{"name": "model", "state": "ok", "since": None}]
    assert ingest(db, remote_snapshot(tmp_path, taken_at=now.isoformat(), health=health)).ok
    out = json.loads(status(db).out)
    assert set(out) == {"instances", "taken_at", "health"}
    # The old shape, for a checker from before: personal's newest snapshot.
    assert datetime.fromisoformat(out["taken_at"]) == now
    assert out["health"] == [{"name": "model", "state": "ok"}]
    # Team has a token but never pushed.
    assert [i["instance"] for i in out["instances"]] == ["resonant", "team"]
    mine, team = out["instances"]
    assert team == {"instance": "team", "taken_at": None, "health": [], "secrets": []}
    assert set(mine) == {"instance", "taken_at", "health", "secrets"}
    assert mine["secrets"] == []  # PER-315: none known
    assert datetime.fromisoformat(mine["taken_at"]) == now and mine["health"] == out["health"]

    earlier = now - timedelta(minutes=2)
    failing = [{"name": "slack", "state": "failing", "since": None}]
    team_snap = remote_snapshot(
        tmp_path, instance=TEAM_ID, taken_at=earlier.isoformat(), health=failing
    )
    assert ingest_as(db, team_snap, token=TEAM).ok
    out = json.loads(status(db).out)
    mine, team = out["instances"]
    assert datetime.fromisoformat(team["taken_at"]) == earlier
    assert team["health"] == [{"name": "slack", "state": "failing"}]
    # Team's newer or older push never changes the old top-level fields.
    assert datetime.fromisoformat(out["taken_at"]) == now
    assert out["health"] == [{"name": "model", "state": "ok"}]


def test_status_for_a_personal_only_project(db: Pg, tmp_path: Path) -> None:
    assert ingest(db, remote_snapshot(tmp_path)).ok
    out = json.loads(status(db).out)
    assert [i["instance"] for i in out["instances"]] == ["resonant"]


def test_status_keeps_the_old_fields_when_only_another_instance_pushed(
    db: Pg, tmp_path: Path
) -> None:
    add_team(db)
    assert ingest_as(db, remote_snapshot(tmp_path, instance=TEAM_ID), token=TEAM).ok
    out = json.loads(status(db).out)
    assert out["taken_at"] is None and out["health"] == []
    assert [i["instance"] for i in out["instances"]] == ["resonant", "team"]


# --- PER-315: credential expiries ------------------------------------------------------------

SECRET_EXPIRY_MIGRATION = (
    ROOT / "supabase" / "migrations" / "20261123000000_relay_secret_expiry.sql"
)


def _expiries(n: int, now: datetime) -> list[dict[str, Any]]:
    refs = ["relay/supabase_key", "runner/claude_token", "core/notify_token_team",
            "slack/bot_token", "github/token", "linear/token", "runner/github_token"]  # fmt: skip
    return [
        {"ref": refs[i], "expires_at": (now + timedelta(days=i)).isoformat(), "days_left": i,
         "source": "assumed" if i == 1 else "owner", "probe": "ok" if i == 2 else None}
        for i in range(n)
    ]  # fmt: skip


def test_the_slim_row_and_status_keep_the_soonest_5_expiries(db: Pg, tmp_path: Path) -> None:
    add_team(db)
    now = datetime.now(UTC).replace(microsecond=0)
    secrets = _expiries(7, now)
    data = remote_snapshot(tmp_path, taken_at=now.isoformat(), secrets=secrets)
    Snapshot.model_validate(data)  # a snapshot the daemon could send
    assert ingest(db, data).ok  # ref names like relay/supabase_key aren't secret-shaped
    assert latest(db)["secrets"] == secrets  # the page's row: all of them, whole
    slim = json.loads(db.ok("select data from public.snapshots;"))
    want = [{k: e[k] for k in ("ref", "expires_at", "days_left")} for e in secrets[:5]]
    assert slim["secrets"] == want
    out = json.loads(status(db).out)
    assert set(out) == {"instances", "taken_at", "health"}  # the old checker's shape
    mine, team = out["instances"]
    assert mine["secrets"] == want
    assert team["secrets"] == []  # never pushed


def test_an_old_daemons_push_has_no_expiries(db: Pg, tmp_path: Path) -> None:
    data = remote_snapshot(tmp_path)
    assert "secrets" not in data  # nothing configured: the key is left out
    assert ingest(db, data).ok
    assert json.loads(status(db).out)["instances"][0]["secrets"] == []
    # A schema 1 push (stored whole) and a bad shape read as none too.
    db.ok("truncate public.snapshots;")
    assert ingest(db, v1_snapshot()).ok
    assert json.loads(status(db).out)["instances"][0]["secrets"] == []
    db.ok("truncate public.snapshots;")
    db.ok("""insert into public.snapshots (taken_at, data) values (now(), '{"secrets": 3}');""")
    assert json.loads(status(db).out)["instances"][0]["secrets"] == []


def test_the_expiry_migration_on_the_schema_before_it(tmp_path: Path) -> None:
    """Applied over PER-304's schema with a row from an old daemon: that row reads as no
    expiries, the old checker's fields are unchanged, and a new push carries them."""
    before = [m for m in MIGRATIONS if m.name < SECRET_EXPIRY_MIGRATION.name]
    assert len(before) == MIGRATIONS.index(SECRET_EXPIRY_MIGRATION)
    with cluster(before) as db:
        db.ok(
            f"update relay_private.config set owner_id = '{OWNER}',"
            f" status_token_sha256 = decode('{_sha(STATUS)}', 'hex');"
            "insert into relay_private.ingest_tokens (instance, token_sha256)"
            f" values ('resonant', decode('{_sha(INGEST)}', 'hex'));"
        )
        old = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
        assert ingest(db, remote_snapshot(tmp_path, taken_at=old.isoformat())).ok
        was = json.loads(status(db).out)
        assert "secrets" not in was["instances"][0]
        db.ok(SECRET_EXPIRY_MIGRATION.read_text())
        out = json.loads(status(db).out)
        assert (out["taken_at"], out["health"]) == (was["taken_at"], was["health"])
        assert out["instances"][0]["secrets"] == []
        assert ingest(db, remote_snapshot(tmp_path, secrets=_expiries(1, old))).ok
        assert json.loads(status(db).out)["instances"][0]["secrets"][0]["ref"] == (
            "relay/supabase_key"
        )


# --- the migration on today's schema ---------------------------------------------------------

INSTANCES_MIGRATION = ROOT / "supabase" / "migrations" / "20261120000000_relay_instances.sql"


def test_the_migration_keeps_existing_rows_and_the_token_as_resonant(tmp_path: Path) -> None:
    """Applied to a copy of the schema before it, with rows in every table: they all become
    `resonant`'s, the configured ingest token keeps working (now as `resonant`), and an old
    two-argument push lands there."""
    before = [m for m in MIGRATIONS if m.name < INSTANCES_MIGRATION.name]
    assert INSTANCES_MIGRATION in MIGRATIONS and len(before) == MIGRATIONS.index(
        INSTANCES_MIGRATION
    )
    with cluster(before) as db:
        db.ok(
            f"update relay_private.config set owner_id = '{OWNER}',"
            f" ingest_token_sha256 = decode('{_sha(INGEST)}', 'hex'),"
            f" status_token_sha256 = decode('{_sha(STATUS)}', 'hex');"
        )
        old = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
        assert ingest(db, remote_snapshot(tmp_path, taken_at=old.isoformat(), version="pre")).ok
        assert panel_day(db, _day(db)).ok
        db.ok(INSTANCES_MIGRATION.read_text())

        assert rows_by_instance(db, "snapshots") == {"resonant": 1}
        assert rows_by_instance(db, "snapshot_latest") == {"resonant": 1}
        assert rows_by_instance(db, "panel_days") == {"resonant": 1}
        assert latest_of(db, "resonant")["version"] == "pre"
        token_row = db.ok(
            "select instance || '=' || encode(token_sha256, 'hex')"
            " from relay_private.ingest_tokens;"
        )
        assert token_row == f"resonant={_sha(INGEST)}"
        assert (
            db.ok(
                "select count(*) from information_schema.columns"
                " where table_schema = 'relay_private' and column_name = 'ingest_token_sha256';"
            )
            == "0"
        )
        # The old daemon's call, unchanged, replaces the same row.
        assert ingest(db, remote_snapshot(tmp_path, version="post")).ok
        assert rows_by_instance(db, "snapshot_latest") == {"resonant": 1}
        assert latest_of(db, "resonant")["version"] == "post"
        assert panel_day(db, _day(db, 2)).ok
        assert rows_by_instance(db, "panel_days") == {"resonant": 2}
        # The old checker's fields are still there.
        assert set(json.loads(status(db).out)) == {"instances", "taken_at", "health"}
        assert _visible(db, OWNER_AAL2, "snapshot_latest") == 1


def test_the_migration_on_an_unconfigured_project(tmp_path: Path) -> None:
    before = [m for m in MIGRATIONS if m.name < INSTANCES_MIGRATION.name]
    with cluster(before) as db:
        db.ok(INSTANCES_MIGRATION.read_text())
        assert db.ok("select count(*) from relay_private.ingest_tokens;") == "0"
        assert ingest(db, remote_snapshot(tmp_path)).sqlstate == "PT403"


HEARTBEAT_MIGRATION = ROOT / "supabase" / "migrations" / "20261219000000_relay_heartbeat.sql"


def test_the_heartbeat_migration_keeps_the_latest_rows(tmp_path: Path) -> None:
    """Applied to the schema before it, with a pushed snapshot: the row stays, an old daemon's
    push keeps working, and a heartbeat refreshes it."""
    before = [m for m in MIGRATIONS if m.name < HEARTBEAT_MIGRATION.name]
    assert HEARTBEAT_MIGRATION in MIGRATIONS and len(before) == MIGRATIONS.index(
        HEARTBEAT_MIGRATION
    )
    with cluster(before) as db:
        db.ok(
            f"update relay_private.config set owner_id = '{OWNER}',"
            f" status_token_sha256 = decode('{_sha(STATUS)}', 'hex');"
            "insert into relay_private.ingest_tokens (instance, token_sha256)"
            f" values ('resonant', decode('{_sha(INGEST)}', 'hex'));"
        )
        old = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
        assert ingest(db, remote_snapshot(tmp_path, taken_at=old.isoformat(), version="pre")).ok
        db.ok(HEARTBEAT_MIGRATION.read_text())
        assert latest_of(db, "resonant")["version"] == "pre"
        assert _latest_row(db) == (old, None)
        _a_minute_ago(db)
        now = datetime.now(UTC).replace(microsecond=0)
        assert heartbeat(db, now).ok
        assert datetime.fromisoformat(json.loads(status(db).out)["taken_at"]) == now
        assert ingest(db, remote_snapshot(tmp_path, version="post")).ok  # an old daemon
        assert latest_of(db, "resonant")["version"] == "post"
