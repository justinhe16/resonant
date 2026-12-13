# ruff: noqa: RUF001 (the multiplication sign in "Fired again: x2" is what the thread says)
"""PER-370 on-call watchers: app senders (``from_apps``: only a listed app passes the drop
step, never our own bot), the alert text (``events.alert_text``: text, blocks, attachments,
links kept), coalescing by alert key (repeats and resolves fold into the run's thread and
reach the active run as notes), storms (one run), paging (``notify`` tags on the start line
and the end text, never on repeats), the usage-limit start line, restarts (kv state), the
rate cap, the tools (who may set ``notify``) and watcher seeds. No Claude, no network: the
Slack side runs over ``gateway/slack/fixtures`` fakes."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, cast

import pytest
from test_registered_jobs import NOW, Clock, FakeRunner, Recorder, call, task_of
from test_slack_channel import BOT, CAROL, World, make, submitter
from test_watchers import SUPPORT, add_watcher, components, principals, settings, watcher

from resonant import channel_watchers as cw
from resonant import registered_jobs as rj
from resonant.channel_watchers import ChannelWatchers, FilterError, parse_filter
from resonant.components import Components
from resonant.config import Settings, WatchersConfig, load_settings
from resonant.executor import ToolFailed
from resonant.gateway.slack import events as ev
from resonant.gateway.slack.fixtures import message
from resonant.store import jobs as store
from resonant.store import runs as runs_store
from resonant.store.db import kv_get
from resonant_sdk import Event

__all__ = ["components", "settings"]  # fixtures used by the tool tests below

ALERTS = "C0ALERTS"
LOGFIRE = "Logfire"
ON_CALL: dict[str, Any] = {"from_apps": [LOGFIRE], "notify": ["alice", "bob"]}


# --- the Slack side -----------------------------------------------------------------------------


def app_message(
    text: str,
    *,
    name: str = LOGFIRE,
    bot_id: str = "B0LOGFIRE",
    channel: str = ALERTS,
    ts: str = "1700000000.000100",
    subtype: str | None = "bot_message",
    user: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A monitoring app's post: ``bot_message`` (or a plain app post with ``user``)."""
    env = message(user or "U0NOBODY", text, channel=channel, ts=ts, subtype=subtype,
                  bot_id=bot_id)  # fmt: skip
    event = cast(dict[str, Any], env["payload"])["event"]
    if user is None:
        del event["user"]
    event["username"] = name
    event["bot_profile"] = {"name": name, "app_id": "A0LOGFIRE"}
    event.update(extra)
    return env


def on_call_watcher(db: sqlite3.Connection, flt: dict[str, Any] | None = None) -> store.Job:
    job = store.create(
        db,
        name="on-call",
        schedule="",
        tz="UTC",
        prompt="Investigate the alert; fix it when it's a bug.",
        repo=None,
        output="thread",
        created_by="bob",
        channel_ref=None,
        now=NOW,
        kind="watch",
        watch_channel=ALERTS,
        watch_filter={**(ON_CALL if flt is None else flt), cw.CHANNEL_NAME_KEY: "alerts"},
    )
    return job


@pytest.fixture
async def sw(db: sqlite3.Connection) -> AsyncIterator[World]:
    world = make(db)
    world.slack.watchers = cw.WatchIndex(db)
    await world.slack.start(submitter(world))
    world.slack.bot_id = "B0SELF"
    yield world
    await world.slack.stop()


def matches(w: World) -> list[Event]:
    return [e for e in w.events if e.type == cw.WATCH_EVENT]


async def test_a_listed_app_reaches_the_watcher_with_its_alert_text(sw: World) -> None:
    job = on_call_watcher(sw.slack.conn)
    plain = watcher(sw.slack.conn, {"contains": ["error"]})  # #support: not this channel
    other = store.create(  # same channel, but lists no app: never sees one
        sw.slack.conn, name="humans", schedule="", tz="UTC", prompt="p", repo=None,
        output="thread", created_by="bob", channel_ref=None, now=NOW, kind="watch",
        watch_channel=ALERTS, watch_filter={"contains": ["error"]},
    )  # fmt: skip
    env = app_message(
        "",
        attachments=[
            {
                "title": "High error rate on api",
                "title_link": "https://logfire.example/alerts/1",
                "fields": [{"title": "Service", "value": "api"}],
                "footer": "Logfire",
            }
        ],
    )
    await sw.socket.deliver(env)
    (e,) = matches(sw)
    assert e.payload["watcher_id"] == job.id != plain.id != other.id
    assert e.payload["app"] == LOGFIRE and e.payload["sender"] == LOGFIRE
    assert e.payload["identity"] == "app:B0LOGFIRE" and e.payload["outside"] is True
    assert e.payload["text"] == (
        "High error rate on api (https://logfire.example/alerts/1)\nService: api\nLogfire"
    )
    assert sw.web.reactions == []  # never routed, no 👀


@pytest.mark.parametrize(
    "env",
    [
        app_message("High error rate", name="Unlisted", bot_id="B0OTHER"),  # not listed
        app_message("High error rate", bot_id="B0SELF"),  # our own bot id, even if listed
        app_message("High error rate", user=BOT, subtype=None),  # our own bot user
        app_message("High error rate", subtype="message_changed"),  # an app's edit
        app_message("High error rate", subtype="message_deleted"),  # an app's delete
        app_message("High error rate", channel="C0ELSEWHERE"),  # listed, another channel
    ],
)
async def test_unlisted_apps_our_own_bot_and_app_edits_are_dropped(
    sw: World, env: dict[str, Any]
) -> None:
    on_call_watcher(sw.slack.conn)
    await sw.socket.deliver(env)
    assert sw.events == []


async def test_a_plain_app_post_passes_and_the_app_id_lists_it_too(sw: World) -> None:
    on_call_watcher(sw.slack.conn, {"from_apps": ["a0logfire"]})  # by app id, any case
    await sw.socket.deliver(app_message("CPU high", subtype=None, user="U0LOGFIREBOT"))
    (e,) = matches(sw)
    assert e.payload["text"] == "CPU high"


async def test_people_never_match_an_on_call_watcher(sw: World) -> None:
    on_call_watcher(sw.slack.conn, {"from_apps": [LOGFIRE], "contains": ["error"]})
    await sw.socket.deliver(message(CAROL, "error rate looks resolved?", channel=ALERTS))
    assert sw.events == []
    await sw.socket.deliver(app_message("High error rate", ts="1700000009.000100"))
    assert len(matches(sw)) == 1  # the filter's contains still applies to the app's text


async def test_bots_stay_dropped_with_no_watcher_that_opts_in(sw: World) -> None:
    watcher(sw.slack.conn, {"contains": ["error"]})  # a watcher, but not for apps
    await sw.socket.deliver(app_message("error", channel=SUPPORT))
    assert sw.events == []


def test_parse_message_drops_bots_by_default() -> None:
    env = app_message("x")
    got = ev.parse_message(cast(dict[str, Any], env["payload"]), team_id="T0TEAM",
                           bot_user_id=BOT)  # fmt: skip
    assert got == ev.Dropped("bot")


def test_alert_text_reads_blocks_attachments_and_keeps_links() -> None:
    event: dict[str, Any] = {
        "text": "Alert: <https://x.example/a|High latency> &lt;p99&gt;",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": "High latency"}},
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "*p99* is 2.1s on <#C0API|api>"},
                "fields": [{"type": "mrkdwn", "text": "*Env:* prod"}],
            },
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "since 14:02"}]},
            {
                "type": "rich_text",
                "elements": [
                    {
                        "type": "rich_text_section",
                        "elements": [
                            {"type": "text", "text": "Runbook: "},
                            {"type": "link", "url": "https://x.example/rb", "text": "here"},
                            {"type": "user", "user_id": "U1"},
                        ],
                    }
                ],
            },
        ],
        "attachments": [
            {"pretext": "<!here>", "text": "details", "fallback": "ignored", "footer": "Logfire"}
        ],
    }
    assert ev.alert_text(event).splitlines() == [
        "Alert: High latency (https://x.example/a) &lt;p99&gt;",
        "High latency",
        "*p99* is 2.1s on #api",
        "*Env:* prod",
        "since 14:02",
        "Runbook: here (https://x.example/rb)<@U1>",
        "@here",
        "details",
        "Logfire",
    ]
    assert ev.alert_text({"text": "same", "attachments": [{"fallback": "same"}]}) == "same"
    assert len(ev.alert_text({"text": "x" * 50_000})) == ev.ALERT_MAX


async def test_a_long_alert_is_clipped_not_dropped(db: sqlite3.Connection) -> None:
    world = make(db)
    world.slack.watchers = cw.WatchIndex(db)
    await world.slack.start(submitter(world))
    try:
        on_call_watcher(db)
        await world.socket.deliver(app_message("boom " * 10_000))
        (e,) = matches(world)
        assert len(e.payload["text"]) == world.slack.config.max_body_chars
    finally:
        await world.slack.stop()


async def test_a_person_replying_in_a_watched_thread_is_noted(sw: World) -> None:
    on_call_watcher(sw.slack.conn)
    await sw.socket.deliver(app_message("High error rate"))
    await sw.socket.deliver(
        message(
            CAROL,
            "looking at it",
            channel=ALERTS,
            ts="1700000005.000100",
            thread_ts="1700000000.000100",
        )
    )
    assert cw.humans_in(sw.slack.conn, f"{ALERTS}:1700000000.000100") == ["Carol"]
    assert len(matches(sw)) == 1  # the reply starts nothing (no include_replies)


# --- filters and keys ---------------------------------------------------------------------------


def test_on_call_filter_fields() -> None:
    f = parse_filter({
        "from_apps": ["Logfire", "Sentry"], "coalesce": r"alert:(\w+)", "coalesce_minutes": 30,
        "storm_threshold": 3, "resolved": r"back to normal", "notify": ["@alice", "bob"],
    })  # fmt: skip
    assert f.on_call and f.window == timedelta(minutes=30) and f.threshold == 3
    assert f.notify == ("alice", "bob") and f.lists_app(["sentry"])
    assert parse_filter(f.to_json()) == f
    assert not parse_filter({"contains": ["bug"]}).on_call  # every other watcher: as before
    assert parse_filter({"contains": ["bug"], "notify": ["alice"]}).on_call is False
    for bad, why in [
        ({"from_apps": ["x"], "coalesce_minutes": -1}, "coalesce_minutes"),
        ({"from_apps": ["x"], "storm_threshold": 0}, "storm_threshold"),
        ({"from_apps": ["x"], "storm_threshold": True}, "storm_threshold"),
        ({"from_apps": ["x"], "coalesce": "(a+)+"}, "filter coalesce has a nested"),
        ({"from_apps": ["x"], "resolved": 3}, "resolved is a regex"),
        ({"notify": ["alice"]}, "needs a filter"),
    ]:
        with pytest.raises(FilterError, match=why):
            parse_filter(bad)


def test_title_key_ignores_state_severity_numbers_and_ids() -> None:
    a = cw.title_key("[FIRING:2] High error rate on api-7f3a9c1 (https://x.example/1)\nmore")
    b = cw.title_key(":white_check_mark: RESOLVED: high error rate on api-0b12ee9")
    c = cw.title_key("CRITICAL High error rate on api 503")
    assert a == b == c == "high error rate on api"
    assert cw.title_key("Disk full on db") != a
    assert cw.title_key("") == "alert"
    assert cw.says_resolved("✅ High error rate") and cw.says_resolved("[Recovered] x")
    assert not cw.says_resolved("Unresolved issues rising\nresolved: 0")


# --- the runs -----------------------------------------------------------------------------------


@dataclass
class DeskRunner(FakeRunner):
    """A FakeRunner whose active runs take notes (the worker desk's message path)."""

    notes: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])

    def deliver_message(self, code: str, text: str) -> Any:
        self.notes.append((code, text))
        return None


class Gate:
    """A sleep that waits until released (the gather window, under test control)."""

    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def __call__(self, _: float) -> None:
        await self.release.wait()


def on_call(
    db: sqlite3.Connection,
    runner: FakeRunner | None,
    ch: Recorder,
    *,
    gather: float = 0,
    cap: int = 20,
    clock: Clock | None = None,
    sleep: Any = None,
) -> ChannelWatchers:
    return ChannelWatchers(
        db,
        config=WatchersConfig(max_per_hour=cap, storm_gather_s=gather),
        principals=principals(),
        model=None,
        runner=lambda: runner,  # type: ignore[arg-type,return-value]
        channel=ch,  # type: ignore[arg-type]
        clock=clock or Clock(),
        sleep=sleep or Gate(),
    )


def alert(job: store.Job, text: str, n: int, *, clock: Clock | None = None) -> Event:
    ts = f"17000{n:05d}.000100"
    w = cw.Watcher(job, cast(cw.Filter, cw.job_filter(job)))
    return cw.match_event(w, text=text, identity="app:B0LOGFIRE", sender=LOGFIRE,
                          channel=ALERTS, ts=ts, thread_ts=ts, at=(clock or Clock())(),
                          principal=job.created_by, app=LOGFIRE)  # fmt: skip


def audited(db: sqlite3.Connection, action: str) -> int:
    row = db.execute("SELECT COUNT(*) FROM audit_log WHERE action = ?", (action,)).fetchone()
    return int(row[0])


def thread(n: int) -> str:
    return f"{ALERTS}:17000{n:05d}.000100"


def texts(ch: Recorder) -> list[tuple[str, str | None]]:
    return [(t, None if ref is None else ref.thread) for _, t, ref in ch.sent]


async def test_a_flapping_alert_is_one_run_with_its_repeats_counted_in_its_thread(
    db: sqlite3.Connection,
) -> None:
    runner, ch, clock = DeskRunner(db), Recorder(), Clock()
    job = on_call_watcher(db)
    w = on_call(db, runner, ch, clock=clock)
    await w.route(alert(job, "[FIRING] High error rate on api-7f3a9c1", 1, clock=clock))
    clock.now = NOW + timedelta(minutes=3)
    await w.route(alert(job, "[FIRING] High error rate on api-0b12ee9", 2, clock=clock))
    clock.now = NOW + timedelta(minutes=6)
    await w.route(alert(job, "[FIRING] High error rate on api-7f3a9c1", 3, clock=clock))
    (c,) = runner.calls  # one run
    assert c["job"] == store.RunLink(job.id, None, tainted=True, notify=("<@U1>", "<@U2>"))
    assert c["channel_ref"]["thread"] == thread(1)
    assert "This is an on-call alert" in c["ask"] and "<message>From Logfire:\n[FIRING]" in c["ask"]
    assert texts(ch) == [
        ("<@U1> <@U2> On it: investigating this alert as R1.", thread(1)),
        ("Fired again: ×2 since 17:00.", thread(1)),  # no tags on repeats
        ("Fired again: ×3 since 17:00.", thread(1)),
    ]
    assert [code for code, _ in runner.notes] == ["R1", "R1"]
    assert "fired again (×3 since 17:00)" in runner.notes[1][1]
    assert "<message>[FIRING] High error rate on api-7f3a9c1</message>" in runner.notes[1][1]
    assert store.tainted_run(db, "R1")


async def test_a_resolve_before_the_investigation_started_is_handed_to_the_run(
    db: sqlite3.Connection,
) -> None:
    runner, ch, clock = DeskRunner(db), Recorder(), Clock()
    job = on_call_watcher(db)
    w = on_call(db, runner, ch, clock=clock)
    await w.route(alert(job, "High error rate on api", 1))  # R1 is queued, not started
    clock.now = NOW + timedelta(minutes=2)
    await w.route(alert(job, "✅ Resolved: High error rate on api", 2, clock=clock))
    assert len(runner.calls) == 1
    assert texts(ch)[-1] == ("Resolved at 17:02.", thread(1))
    ((code, note),) = runner.notes
    assert code == "R1" and "reported resolved at 17:02" in note and "and end" in note
    assert "If it resolved before you found a cause" in runner.calls[0]["ask"]
    state = cast(dict[str, Any], kv_get(db, cw.COALESCE_KV + job.id))
    assert state["t:high error rate on api"]["resolved"].startswith("2026-11-20T17:02")


async def test_a_resolve_for_an_unknown_alert_starts_nothing(db: sqlite3.Connection) -> None:
    runner, ch = DeskRunner(db), Recorder()
    job = on_call_watcher(db)
    await on_call(db, runner, ch).route(alert(job, "RESOLVED: Disk full on db", 1))
    assert runner.calls == [] and ch.sent == []
    assert audited(db, "watch.resolved_unknown") == 1


async def test_a_repeat_after_its_run_ended_folds_in_within_the_window_only(
    db: sqlite3.Connection,
) -> None:
    runner, ch, clock = DeskRunner(db), Recorder(), Clock()
    job = on_call_watcher(db, {**ON_CALL, "coalesce_minutes": 30})
    w = on_call(db, runner, ch, clock=clock)
    await w.route(alert(job, "Disk full on db", 1))
    runs_store.finish(db, "R1", "done", step="reply", summary="cleaned up")
    ended = cast(runs_store.Run, runs_store.get(db, "R1")).ended_at
    assert ended is not None
    clock.now = ended + timedelta(minutes=10)
    await w.route(alert(job, "Disk full on db", 2, clock=clock))
    assert len(runner.calls) == 1 and runner.notes == []  # ended: said, no note
    assert texts(ch)[-1][0].startswith("Fired again: ×2")
    clock.now = ended + timedelta(minutes=45)
    await w.route(alert(job, "Disk full on db", 3, clock=clock))
    assert len(runner.calls) == 2  # past the window: a new run, tagged again
    assert texts(ch)[-1] == ("<@U1> <@U2> On it: investigating this alert as R2.", thread(3))


async def test_the_coalesce_regex_picks_the_key(db: sqlite3.Connection) -> None:
    runner, ch = DeskRunner(db), Recorder()
    job = on_call_watcher(db, {"from_apps": [LOGFIRE], "coalesce": r"rule=(\w+)"})
    w = on_call(db, runner, ch)
    await w.route(alert(job, "Errors on api rule=api_errors", 1))
    await w.route(alert(job, "Different words entirely rule=api_errors", 2))
    await w.route(alert(job, "Errors on api rule=db_disk", 3))
    assert len(runner.calls) == 2
    await cw.close_regex_worker()


async def test_an_alert_storm_is_one_run(db: sqlite3.Connection) -> None:
    runner, ch, gate = DeskRunner(db), Recorder(), Gate()
    job = on_call_watcher(db)
    w = on_call(db, runner, ch, gather=20, sleep=gate)
    titles = ["API errors", "DB latency", "Queue backlog", "Cache misses", "5xx on web",
              "Login failures", "Worker crashes"]  # fmt: skip
    for n, t in enumerate(titles, 1):
        await w.route(alert(job, t, n))
    await w.route(alert(job, "API errors", 8))  # a repeat while held: counted
    assert runner.calls == []  # held for the gather window
    held = cast(dict[str, Any], kv_get(db, cw.GATHER_KV + job.id))
    assert len(held["items"]) == 7
    gate.release.set()
    for _ in range(20):
        await asyncio.sleep(0)
        if runner.calls:
            break
    await asyncio.sleep(0)
    (c,) = runner.calls
    assert "7 alerts fired at once" in c["ask"] and "likely one cause" in c["ask"]
    assert "[1] from Logfire, fired 2 times:\nAPI errors" in c["ask"]
    assert texts(ch) == [
        ("<@U1> <@U2> On it: 7 alerts at once, likely one cause: investigating them "
         "together as R1.", thread(1)),
    ]  # fmt: skip
    assert kv_get(db, cw.GATHER_KV + job.id) is None
    # a new alert while the storm run goes joins it; a repeat of one of them folds in
    await w.route(alert(job, "Disk full on db", 9))
    await w.route(alert(job, "Queue backlog", 10))
    assert len(runner.calls) == 1
    assert texts(ch)[1:] == [
        ("Also firing: Disk full on db", thread(1)),
        ("Fired again: ×2 since 17:00.", thread(1)),
    ]
    assert len(runner.notes) == 2
    await w.aclose()


async def test_a_few_alerts_at_once_are_separate_runs(db: sqlite3.Connection) -> None:
    runner, ch = DeskRunner(db), Recorder()
    job = on_call_watcher(db)
    w = on_call(db, runner, ch, gather=20)
    for n, t in enumerate(["API errors", "DB latency"], 1):
        await w.route(alert(job, t, n))
    await w.flush(job.id)
    assert [c["channel_ref"]["thread"] for c in runner.calls] == [thread(1), thread(2)]
    await w.aclose()


async def test_a_resolve_while_held_and_a_person_in_the_thread_reach_the_ask(
    db: sqlite3.Connection,
) -> None:
    runner, ch = DeskRunner(db), Recorder()
    job = on_call_watcher(db)
    w = on_call(db, runner, ch, gather=20)
    await w.route(alert(job, "API errors", 1))
    cw.note_human(db, thread(1), "Carol", NOW)
    await w.route(alert(job, "RESOLVED API errors", 2))
    await w.flush(job.id)
    (c,) = runner.calls
    assert "People already replied in the alert's thread" in c["ask"]
    assert "Don't duplicate their work or argue with them" in c["ask"]
    # the names come from Slack: inside the untrusted block, never in the instructions
    head, _, block = c["ask"].rpartition("<message>")
    assert "Carol" not in head and "Logfire" not in head
    assert block.startswith("Already replying in the alert's thread: Carol\n\nFrom Logfire:")
    assert "reported resolved before you started" in c["ask"]
    assert [t for t, _ in texts(ch)] == [
        "<@U1> <@U2> On it: investigating this alert as R1.",
        "Resolved at 17:00.",
    ]
    await w.aclose()


async def test_a_restart_keeps_the_coalescing_and_the_held_alerts(db: sqlite3.Connection) -> None:
    runner, ch = DeskRunner(db), Recorder()
    job = on_call_watcher(db)
    await on_call(db, runner, ch).route(alert(job, "API errors", 1))
    restarted = on_call(db, runner, ch)  # a new daemon: only the store carries over
    await restarted.route(alert(job, "API errors", 2))
    assert len(runner.calls) == 1 and texts(ch)[-1][0].startswith("Fired again: ×2")
    # held alerts: re-armed by resume()
    first = on_call(db, runner, ch, gather=20)
    await first.route(alert(job, "DB latency", 3))
    await first.aclose()  # the daemon stops mid-gather
    assert len(runner.calls) == 1

    async def at_once(_: float) -> None:
        return None

    again = on_call(db, runner, ch, gather=20, sleep=at_once)
    again.resume()
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(runner.calls) == 2 and runner.calls[1]["channel_ref"]["thread"] == thread(3)


async def test_a_flood_of_held_alerts_is_capped(db: sqlite3.Connection) -> None:
    runner, ch = DeskRunner(db), Recorder()
    job = on_call_watcher(db)
    w = on_call(db, runner, ch, gather=20)
    for n in range(cw.HELD_MAX + 5):
        await w.route(alert(job, f"Alert number {chr(65 + n % 26)}{chr(65 + n // 26)}", n))
    held = cast(dict[str, Any], kv_get(db, cw.GATHER_KV + job.id))
    assert len(held["items"]) == cw.HELD_MAX
    assert audited(db, "watch.dropped") == 5
    await w.flush(job.id)
    assert len(runner.calls) == 1  # one storm run
    await w.aclose()


async def test_held_alerts_wait_for_the_runner(db: sqlite3.Connection) -> None:
    ch = Recorder()
    runner: DeskRunner | None = None
    job = on_call_watcher(db)
    w = ChannelWatchers(
        db, config=WatchersConfig(storm_gather_s=20), principals=principals(), model=None,
        runner=lambda: runner, channel=ch, clock=Clock(), sleep=Gate(),  # type: ignore[arg-type]
    )  # fmt: skip
    await w.route(alert(job, "API errors", 1))
    await w.flush(job.id)  # no runner yet: still held, re-armed
    assert kv_get(db, cw.GATHER_KV + job.id) is not None
    runner = DeskRunner(db)
    await w.flush(job.id)
    assert len(runner.calls) == 1 and kv_get(db, cw.GATHER_KV + job.id) is None
    await w.aclose()


async def test_paused_or_killed_drops_and_audits_the_match(db: sqlite3.Connection) -> None:
    runner, ch = DeskRunner(db, refuse="Resonant is paused."), Recorder()
    job = on_call_watcher(db)
    w = on_call(db, runner, ch)
    await w.route(alert(job, "API errors", 1))
    assert ch.sent == []  # no start line, no tags
    assert audited(db, "watch.refused") == 1
    assert kv_get(db, cw.COALESCE_KV + job.id) is None  # nothing to fold into
    runner.refuse = None
    await w.route(alert(job, "API errors", 2))  # after resuming, the next one starts
    assert len([c for c in runner.calls]) == 2 and texts(ch)[0][0].endswith("as R1.")


async def test_at_the_usage_limit_the_start_line_says_it_waits(db: sqlite3.Connection) -> None:
    runner, ch = DeskRunner(db), Recorder()
    parked = runs_store.create(db, repo="", ask="x", principal="bob", session_id="s",
                               max_seconds=60)  # fmt: skip
    runs_store.update(db, parked.code, status="waiting", waiting_since=NOW,
                      wait_reason="usage_reset")  # fmt: skip
    job = on_call_watcher(db)
    await on_call(db, runner, ch).route(alert(job, "API errors", 1))
    assert texts(ch) == [
        ("<@U1> <@U2> Noted: investigating this alert as R2 when Claude is available (the "
         "usage limit is reached).", thread(1)),
    ]  # fmt: skip


async def test_max_per_hour_still_caps_new_runs(db: sqlite3.Connection) -> None:
    runner, ch = DeskRunner(db), Recorder()
    job = on_call_watcher(db)
    w = on_call(db, runner, ch, cap=2)
    for n, t in enumerate(["API errors", "DB latency", "Queue backlog"], 1):
        await w.route(alert(job, t, n))
    assert len(runner.calls) == 2
    fresh = store.get(db, job.id)
    assert fresh is not None and fresh.state == "paused"
    await w.route(alert(job, "API errors", 4))  # paused: even a repeat starts nothing
    assert len(runner.calls) == 2


async def test_a_plain_watcher_is_unchanged_but_can_tag(db: sqlite3.Connection) -> None:
    runner, ch = DeskRunner(db), Recorder()
    job = watcher(db, {"contains": ["bug"], "notify": ["alice"]})
    w = on_call(db, runner, ch)
    w1 = cw.Watcher(job, cast(cw.Filter, cw.job_filter(job)))
    for n in (1, 2):
        ts = f"170000000{n}.000100"
        await w.route(cw.match_event(w1, text="Found a bug", identity=f"slack:{CAROL}",
                                     sender="Carol", channel=SUPPORT, ts=ts, thread_ts=ts,
                                     at=NOW, principal="bob"))  # fmt: skip
    assert len(runner.calls) == 2  # no coalescing for a watcher that isn't on-call
    assert [t for t, _ in texts(ch)] == [
        "<@U1> On it: investigating this alert as R1.",
        "<@U1> On it: investigating this alert as R2.",
    ]


async def test_the_end_text_tags_the_notify_people(db: sqlite3.Connection) -> None:
    from types import SimpleNamespace

    from resonant.runners.claude import ClaudeRunner

    run = runs_store.create(db, repo="", ask="x", principal="bob", session_id="s",
                            max_seconds=60)  # fmt: skip
    store.link_run(db, run.code, store.RunLink("J1", None, tainted=True,
                                               notify=("<@U1>", "<@U2>")))  # fmt: skip
    assert store.run_link(db, run.code) == store.RunLink("J1", None, True, ("<@U1>", "<@U2>"))
    ch = Recorder()

    async def send_run(r: runs_store.Run, text: str, *, dedupe_key: str | None) -> None:
        await ch.send(r.principal, text, dedupe_key=dedupe_key)

    me = SimpleNamespace(conn=db, channel=ch, _send_run=send_run)
    await ClaudeRunner._send_end(me, run, "R1 done: it was a bad deploy.")  # type: ignore[arg-type]
    assert ch.sent[0][1] == "<@U1> <@U2> R1 done: it was a bad deploy."


# --- the tools and seeds ------------------------------------------------------------------------


async def test_only_staff_set_notify_and_only_for_people_on_slack(
    components: Components, db: sqlite3.Connection
) -> None:
    out = await add_watcher(components, db, filter={"from_apps": ["Logfire"],
                                                    "notify": ["alice", "bob"]})  # fmt: skip
    assert "(apps: Logfire) (alerts coalesce by key) (tags alice, bob)" in out["text"]
    job = store.get(db, "J1")
    assert job is not None and (job.watch_filter or {})["notify"] == ["alice", "bob"]
    with pytest.raises(ToolFailed, match="only the owner or an approver can set notify"):
        await call(components, "add_job", {"channel": "#support", "prompt": "p",
                                           "filter": {"from_apps": ["x"], "notify": ["bob"]}},
                   task_of(db, "carol"))  # fmt: skip
    with pytest.raises(ToolFailed, match="dave isn't a principal"):
        await add_watcher(components, db, filter={"from_apps": ["x"], "notify": ["dave"]})


def test_a_watcher_seed(resonant_home: Any, db: sqlite3.Connection) -> None:
    s: Settings = load_settings(
        dry_run=False,
        timezone="UTC",
        jobs={"seed": [{"key": "on-call", "name": "on-call", "channel": ALERTS,
                        "channel_name": "alerts", "prompt": "Investigate the alert.",
                        "filter": ON_CALL}]},
    )  # fmt: skip
    (seed,) = s.jobs.seed
    assert seed.out == "thread"
    (jid,) = rj.seed(db, s, owner="alice", now=NOW)
    job = store.get(db, jid)
    assert job is not None and job.kind == "watch" and job.watch_channel == ALERTS
    f = cw.job_filter(job)
    assert f is not None and f.on_call and f.notify == ("alice", "bob")
    assert rj.seed(db, s, owner="alice", now=NOW) == []  # once
    for bad, why in [
        ({"channel": ALERTS}, "needs a filter"),
        ({"channel": ALERTS, "filter": {"nope": 1}}, "unknown keys"),
        ({"schedule": "0 9 * * 1", "channel": ALERTS, "filter": ON_CALL}, "a schedule"),
        ({"schedule": "0 9 * * 1", "output": "thread"}, "output must be"),
    ]:
        with pytest.raises(ValueError, match=why):
            load_settings(dry_run=False, jobs={"seed": [{"key": "x", "name": "x",
                                                         "prompt": "p", **bad}]})  # fmt: skip
