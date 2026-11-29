# Pulse plan (Phase 3.5): the hourly briefing, urgent interrupts, extension reports

> Historical design doc: the Phase 3.5 plan and build log for the hourly pulse, urgent interrupts and extension reports; details may have changed since; see [`architecture.md`](architecture.md) and [`interfaces.md`](interfaces.md) for the current design.

Status: **implemented** (2026-10-14): P35-1 to P35-6, PRs #50 and #52 to #55 and the final one (P35-6, e2e, go-live step 13, docs). Approved by the owner the same day. Built with robot-surf: worktree, tests, PR, CI, code-review agent, squash-merge to `main`. The e2e is `tests/test_e2e_pulse.py` (U1 to U9); the live checklist is go-live [step 13](go-live.md#13-phase-35-the-pulse). It builds on Phase 3 ([`phase3-plan.md`](phase3-plan.md)): the scheduler, jobs, the fd-3 event pipe, the notifier and `core/briefing`.

**Goal.** Resonant tells the owner things when they matter, not just at 08:00:
- **Urgent** reports text right away, at any hour. Example: "Acme is failing, triaging".
- **Normal** reports are batched into an hourly "btw" message. Example: PnL moved.
- **Low** reports wait for the 08:00 briefing.
- The 08:00 briefing always sends, even when it has nothing: one short line, `Morning. Nothing for today.` (or a variant).
- Nothing is said twice: an item is mentioned again only when its state changes.

Any extension can report items, so future extensions (Acme on-call, a trading bot) plug in with no core changes.


### As built (deviations from the design below)

- **Health stays with the monitor.** No `core/health` items: the `HealthMonitor` already alerts on degrade and recovery, so the pulse would only say it twice. Approvals are not pulse items since PER-261 (`core/remind` reminds once at half the TTL).
- **Briefing Updates exclude `core` (except `notice/`) and muted sources.** They list open items at any urgency that the owner hasn't heard (new, or changed since told), from every source alike (PER-350): an item told live and unchanged since isn't repeated.
- **Ordering.** Urgent first, then normal, then low; oldest first within each, so an overflow can't starve old items.
- **Clears of urgent items inherit urgent.** The "recovered" for an urgent item is texted at once however the extension rated the clear (clamped to the grant), including a clear of something the owner never heard.
- **All recipients refuse.** An urgent send that no approver takes leaves the item pending (`pulse.unreachable`) for the hourly pulse.
- **Inflight record per dedupe key.** `deliver()` (shared by the pulse and the briefing) stores the exact text and the (source, key, fingerprint) of its items in kv `pulse.inflight:<key>` before sending, so a rerun resends the same text and marks exactly those items told, compare-and-set. P35-6 added: a new key first finishes any other unsent record, because a job that raised after its send is not rerun by the scheduler.
- **Stale reports.** A retried older report (row `updated_at` newer than the event's `occurred_at`) is dropped (`pulse.stale`).
- **Held urgent items ride the pulse** (paused, muted, capped), including after a mute ends, unless their `ttl` expired.
- **Tool runs don't persist fd-3 events**, so reporters must be jobs; the example's `incident` is a job plus a tool that writes its state.
- **Quiet items (BF-1).** A report can say it has nothing to say: `report(..., quiet=True)` (github's all-zero `github/summary`). Ingest stores it cleared and told at once, so the briefing's Updates and the hourly pulse leave it out, with no `✓`; the next report that isn't quiet opens it again as news. Without the field a report is not quiet, so older extensions work as before. The briefing, empty after that, is one line (`briefing.nothing_line`, a few variants by date); the hourly pulse with nothing pending sends nothing, as before. The Workers and approvals sections were already left out when empty.
- **Wording (PER-266).** A `ready` run's quiet PR reads `Waiting on you to merge: R5 fix login (#16, ~6h)` and a run queued behind the slot limit (its task waits on `resource`) `Queued behind other runs: R9 docs pass (~5h)`, not "got dropped"; the stall keys and state are unchanged, so the new wording never re-announces. An open PR of the owner's that is not a run's reads the same way when its latest `pr_active` says `ci` is `passing` or `none` (a repo with no checks) and no changes are requested: `Waiting on you to merge: resonant#155 fix login (~4h quiet)`, closing `Needs you: merge resonant#155.`; failing or pending CI, or an event without `ci`, stays `Looks like … got dropped`. Stalls already told stay visible on a `Quiet: …` status line (never a reason to send). An untold `merged/` item more than 3 days old when the pulse or briefing refreshes (a long pause, say) is dropped, not said. A watch that expires without firing leaves a low `core/notice/watch/<id>/ended` item, `W3 iPhone 17 in stock ended without firing`, which the briefing's Updates lists (the only core items it shows: untold brain notices) and which expires with its 24h TTL.
- **In Claude's voice (PER-273, [`brain-plan.md`](brain-plan.md#per-273-proactive-texts-in-claudes-voice-2026-10-23)).** With `brain.voice` on (the default) Claude writes the prose of the hourly pulse and of the briefing, one `claude -p` call each, from the same items as facts: the workers' news (a run's end, a merge, a stall, a review request) and what is still going. Code keeps the rest, verbatim, after the prose: a ⚠ line, a run's side-effect line (`R4 along the way: ...`), a merged run's `deps changed` line, the extension items (`[name]` prefix, anti-spoofing) and worker questions, the briefing's health line and Updates items, and `+N more`; then a code-built closing line, `No action needed.` or `Needs you: ...` (the briefing's carries the approval codes, which Claude never sees). No `btw:` or section labels in a voiced text. A pulse or briefing with no workers' news (or an empty one) stays code-built and makes no call. The text is guarded (headers, questions, asks, slash commands, unsourced numbers or names, a link that isn't an item's, an item left out, a claimed change the facts don't back); any miss, a Claude that is down, paused, over `brain.voice.daily_cap`, at its usage limit or slow (`timeout_s`) sends the code-built text exactly. Exactly once is unchanged: the voice runs inside `deliver(rewrite=)` before the inflight record is written, so the record holds the voiced text (`voice: true`); a rerun of the key, a catch-up or `_finish_unsent` resends it and never calls Claude again; a cancel during the call leaves no record and sends nothing, and the items stay pending. `/pulse`, `/pulse now`'s preview and `pulse_preview` stay code-built.
- **A system text (PER-274, [`brain-plan.md`](brain-plan.md)).** What `deliver` sent is recorded in `system_texts` (kind `pulse` or `briefing`, from the key; `ref` = the dedupe key, so once per key; migration 024) with the items' told marks, so both brains read it in the transcript as Resonant's own turn and "Already told" leaves out the items a shown text told. `outside` unless it lists only core notices (and, for the briefing, names no worker).
- **Heartbeat (PER-303, Phase 8, the team instance).** `pulse.heartbeat.room` (off by default) makes `core/pulse` also post one code-built alive line an hour to a room (`#team-pulse` on the team instance): `✓ Team up · healthy · running R12 · next job J3 at 14:00`, `⏸ Team paused · …`, plus degraded health rows and waiting approvals. It runs after the owner step whether or not that sent, needs no owner, ignores the briefing hour, pause and (unless `quiet_hours: true`) the quiet hours, dedupes `heartbeat:<date>:<HH>` through `deliver`, and is a `heartbeat` system text of `room:<key>`. Contract: [`interfaces.md`](interfaces.md#hourly-pulse-resonantextensionspulse_job).
- **Workers (EM-6, [`employee-plan.md`](employee-plan.md#d5-reporting-and-urgency)).** Claude workers report through `core` items keyed `run/<code>`, rendered in a `Workers:` section after the other lines of the pulse (and of the briefing, which otherwise skips `core` items). When a pulse has news, it also lists the workers still running, already told, for status; they never make a pulse send on their own. A full message drops worker lines first (the section is last, unless it holds an urgent line, then it goes first) and never ends on a bare header; `+N more` counts news left out, not headers or status lines.

---

## 1. Owner decisions

| # | Question | Decision |
|---|---|---|
| Q1 | Interruptions | `urgent` texts immediately, **including in quiet hours**. `normal` goes in the next hourly pulse. `low` waits for 08:00. |
| Q2 | Stale detection | Rules, not a model: a key plus a fingerprint of the item's state. A model can rank later (the nudges design, PER-265). |
| Q3 | Quiet hours | 00:00–06:00 local. Only `urgent` goes out. Normal items held over show in the 06:00 pulse. |
| Q4 | Hourly cap | None. A pulse is one message an hour at most, and only when something changed. (The existing 20/h per-extension cap on immediate sends stays, as flood protection against a broken extension.) |
| Q5 | Re-mentions | A pending approval is mentioned again once by the next hourly pulse after 10 minutes. (Planned as 4 hours; as built it is capped at half of `gate.approval_ttl_s` (30 minutes), or the approval would expire first.) |

## 2. The line of communication

Pull, over the pipe Phase 3 already has. Nothing outside the Mini pushes in.

1. The extension declares jobs as today (cron, at most every 5 minutes) and, new, a `report:` section in `resonant.yaml` that sets the **highest urgency it may use**. That grant is shown on the `ext add` review screen, so an extension can only interrupt you if you approved it to.
2. Each run checks its world (the Acme API, the trading bot's ledger) and writes **reports** to fd 3 with the SDK helper:
   ```python
   from emit import report
   report("acme/incident/INC-412", "Acme failing: checkout 5xx, triaging",
          urgency="urgent", state={"status": "triaging", "sev": 2})
   ...
   report("acme/incident/INC-412", "Acme recovered", urgency="normal",
          state={"status": "resolved"}, clear=True)
   report("trader/pnl/today", "PnL -$1.8k today", urgency="normal",
          state={"bucket": -2})        # coarse state = only "real" changes count
   ```
3. The daemon stores each report as an event (`ext.<name>.item`) in the run's transaction, then the loop routes it to the **pulse** (not the notifier).
4. The pulse upserts the item, clamps its urgency to the manifest grant, and compares its fingerprint (sha256 of the canonical `{title, state}` JSON, or `state` alone when given) with the last one **told** to the owner:
   - same: stale, nothing to say;
   - new or changed: `urgent` sends now, `normal` waits for the next pulse, `low` waits for 08:00.

Latency for urgent: one job period (≥ 5 minutes) plus a loop tick. A **local push endpoint** (a long-running bot calling the daemon directly, with a per-extension token) is a follow-up, for when 5 minutes is too slow.

The extension decides what counts as a real change by what it puts in `state` (bucket the PnL, leave timestamps out). The daemon never interprets `state`; it only hashes it.

## 3. Design

### D1. Items store (`store/pulse.py`, migration 005)

```sql
CREATE TABLE pulse_items (
    source          TEXT NOT NULL,      -- 'core' or the extension name
    key             TEXT NOT NULL,      -- 1..120 chars, [a-z0-9/._:-]
    title           TEXT NOT NULL,      -- sanitized, ≤ 200 chars
    urgency         TEXT NOT NULL CHECK (urgency IN ('urgent', 'normal', 'low')),
    fingerprint     TEXT NOT NULL,
    cleared         INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL,
    expires_at      TEXT NOT NULL,      -- updated_at + ttl (default 24h, max 7d)
    told_fingerprint TEXT,              -- what the owner last heard
    told_at         TEXT,
    PRIMARY KEY (source, key)
);
```
- `upsert(...)` returns `new | changed | same`, compared with `told_fingerprint`, so A→B→A after B was told is a change again, and a report the owner never heard (paused, muted) is still pending.
- `pending(kind)`: untold, uncleared, unexpired items at an urgency.
- `mark_told(items, at)`: sets `told_fingerprint`/`told_at`.
- A `clear=True` report is told once (if it changed since the last told) and then drops out of every listing.
- Old rows (cleared or expired for 7 days) are pruned by the hourly job.

### D2. SDK and manifest
- `resonant_sdk/emit.py`: `report(key, title, *, urgency="normal", state=None, clear=False, ttl="24h", quiet=False)` (`quiet`: BF-1, above), stdlib only, copied next to the script like `emit()`. It writes one `{"type": "item", ...}` event with a unique dedupe key, so re-reporting is never dropped at ingest. The pulse does the dedupe.
- Manifest: `report: {max_urgency: urgent | normal | low}` (default absent: reports are refused and audited `pulse.refused`). `item` is a reserved event type: it can't be in `notify.on`. `ext validate` and the install screen show the grant: `may interrupt you any time (urgent)`.
- Config: `pulse: {enabled: true, quiet_hours: "00:00-06:00", remention_after: "10m"}`.

### D3. Ingest and the urgent path (`extensions/pulse.py`)
`wiring.route_event` sends `ext.<name>.item` events to `Pulse.route`; other `ext:*` events still go to the notifier. For one item event:
1. Not from a loaded extension, no `report:` grant, or a bad payload: consumed, audited `pulse.refused`.
2. Clamp the urgency to the grant. Sanitize the title with the notifier's `render` rules (the anti-spoofing stays the same).
3. Upsert. `same`: done.
4. Urgent and new or changed, and not paused, muted, baselined or over the 20/h cap: send `[acme] 🔴 Acme failing: …` to the extension's approvers, with dedupe key `pulse:urgent:<event id>:<recipient>`, then `mark_told`. Otherwise it stays pending and the next pulse picks it up (held urgent items aren't lost; they ride the next pulse).

Exactly once comes from the same mechanism as notify: the event is stored before it's routed, the send is deduped by event id, and `mark_told` runs after the send.

The first run after install is a baseline (as for notify): items are stored as told, nothing is sent.

### D4. The hourly pulse and the 08:00 briefing (`core/pulse`)
- One core job, cron `0 * * * *` in `settings.timezone`, catch-up 50 minutes. It skips the briefing's hour (the briefing covers it), quiet hours, and paused.
- Core items are refreshed in-process first:
  - Health stays with the monitor, which already alerts (no `core/health` items).
  - `core/approval/<code>`: an approval pending for `remention_after` (normal), one re-mention. As built: capped at half the approval TTL; with the defaults (10 and 30 minutes) only approvals asked between :30 and :50 past an hour are caught by the next pulse. Superseded by PER-261: `core/remind` texts `[A7] still waiting, expires in 15 min` once at half the TTL, and this item is gone.
- It collects untold `normal` and `urgent` items (the urgent ones were held), from extensions that aren't muted, and sends one message if there are any:
  ```
  btw:
  [acme] ✓ Acme recovered
  [trader] PnL -$1.8k today
  ✋ A7 still waiting: restart ollama?
  ```
  Dedupe `pulse:<local date>:<HH>`, then `mark_told`. Nothing changed: nothing sent.
- `core/briefing` keeps its sections and adds an **Updates** section: every open (uncleared, unexpired) item at any urgency, changed-since-told first (since PER-350 only those: one already told and unchanged is left out), up to 8 lines (`+N more`). It then marks them told. The 600-char cap becomes 1,000.
- The briefing's hard-coded GitHub line is replaced by a `github/summary` `low` item from the digest job.

### D5. Commands
- `/pulse`: what the next pulse would say, and how many items are open per source. Read-only.
- `/pulse now`: sends the pending pulse now (owner only, keyed per minute like `/ext run core/briefing`).
- An unknown `/<word>` that names an extension shipped in `extensions/` but not installed replies `github isn't installed. On the Mini: resonant ext add repo:github`.

## 4. Tickets

| Ticket | Title | Depends on | Wave |
|---|---|---|---|
| P35-1 | Items store + migration 005, SDK `report()`, manifest `report:` grant, `pulse:` config | — | 1 |
| P35-2 | Ingest + urgent path (`Pulse.route`, wiring, baseline, mute, pause, cap), install-screen grant line | 1 | 2 |
| P35-3 | `core/pulse` hourly job, core items, quiet hours, briefing **Updates** section | 1 | 2 |
| P35-4 | github digest → `github/summary` item (drop the hard-coded line); example extension gets a fake `pnl` reporter | 2, 3 | 3 |
| P35-5 | `/pulse`, `/pulse now`, "isn't installed" reply | 3 | 3 |
| P35-6 | e2e (urgent at 03:00, normal held to 06:00, A→B→A, crash between send and told, pause), docs, go-live step 13, `--check` row `pulse scheduled`, follow-ups | all | 4 |

## 5. Exit criteria (e2e, `tests/test_e2e_pulse.py`)

| # | Scenario | Pass condition |
|---|---|---|
| U1 | Urgent at 03:00 | Texted within one tick of the report, exactly once, even after a restart. |
| U2 | Normal at 03:00 | Nothing until the 06:00 pulse, then one `btw` message. |
| U3 | Same state reported every 5 minutes | Told once. A→B→A: told three times. |
| U4 | Nothing changed in an hour | No pulse message. |
| U5 | 08:00 | The briefing always sends, with the Updates section; the 08:00 pulse doesn't. |
| U6 | Paused | Nothing sent; after `/resume` the next pulse carries what changed, once. |
| U7 | Grant | An extension granted `normal` that reports `urgent` waits for the pulse. One with no grant is refused. |
| U8 | Muted | Its items are skipped while muted and not replayed after. (As built: a held item still open when the mute ends is told once in the first pulse after; one that expired never is.) |
| U9 | Approval re-mention | Once, by the first pulse after 10 minutes, before it expires. |

## 6. Risks

- **An extension spams urgent.** Only with an `urgent` grant you approved; the 20/h cap; `/ext mute`; dedupe by fingerprint means a stuck "failing" says it once.
- **Spoofing.** Titles go through the notifier's sanitizer and a code-built `[name]` prefix, so a report can't look like an approval prompt.
- **Missed hour.** A daemon down over an hour catches up within 50 minutes; past that, the items stay pending and ride the next pulse.
- **State churn.** A `state` that includes a timestamp would make every report a change. The SDK docs and the example say to keep `state` coarse; `/pulse` shows per-source counts so a noisy source is easy to spot and mute.

## 7. Deferred (to follow-ups)
- Local push endpoint for long-running processes (per-extension token, loopback only).
- Model ranking, "not useful" feedback and per-item snooze (the nudges follow-up).
- Status relay visibility of pending items.
