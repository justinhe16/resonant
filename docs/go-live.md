# Mac mini go-live checklist

This takes the Mac mini from fresh to "I can text Resonant". Work through it in order. Every step has a **verify** command and the **expected** result. Don't move on until it matches.

The iMessage channel stays **off** (`channels.imessage.enabled: false`, the default) until steps 1–5 pass. Step 6 turns it on. `dry_run` stays `true` until stage B of step 11.

Re-check the automated parts at any time. The check is read-only: it installs nothing and edits nothing.

```sh
scripts/bootstrap.sh --check
```

It prints `PASS`, `FAIL` or `SKIP` for each step and exits non-zero if a required step fails. A `FAIL ... (advisory)` line is worth fixing but doesn't fail the check.

Paths below assume the defaults: the repo in `~/resonant` and runtime state in `~/.resonant`. `resonant` means `~/resonant/.venv/bin/resonant` if it isn't on your `PATH`.

## 1. Run bootstrap on the Mini

```sh
git clone <repo-url> ~/resonant && cd ~/resonant   # the clone URL in the README quick start
scripts/bootstrap.sh
```

The script is idempotent. It never overwrites existing files in `~/.resonant`, and it creates config with `install -m 600`. Note the **Full Disk Access** interpreter path it prints. You need it in step 5.

- **Verify:** `scripts/bootstrap.sh --check` and `ls -l ~/.resonant`
- **Expected:** `python env (.venv)  PASS` and `config.yaml loads  PASS`. `config.yaml` and `principals.yaml` are `-rw-------`.

## 2. Disk, power and reboots

- Turn **FileVault on** (System Settings → Privacy & Security → FileVault).
- Put the Mini on a **UPS**.
- Turn **automatic macOS updates off** (System Settings → General → Software Update → Automatic Updates: off for "Install macOS updates").
- **Never sleep**, and power back on after an outage: `sudo pmset -a sleep 0 disksleep 0 standby 0 autorestart 1 womp 1`. The display can still sleep. A sleeping Mini doesn't read `chat.db`, so texts would wait until it wakes. `autorestart 1` matters most without a UPS: after a power cut the Mini boots by itself (to the FileVault login screen, see below).
- **Keep-awake LaunchAgent.** `resonant daemon install` (and bootstrap) installs `com.resonant.caffeinate`, which runs `/usr/bin/caffeinate -i -m -s` under launchd (RunAtLoad, KeepAlive) and holds the sleep assertions while you're logged in. It is on by default (`power.keep_awake: true`); a hand-installed agent with that label is replaced, not duplicated. Setting it to `false` and reinstalling removes that agent, whoever installed it. Keep the `pmset` line above as well: caffeinate only runs in your login session.
- For planned reboots, use `sudo fdesetup authrestart`. It unlocks the disk once, so the Mini comes back up logged in.

FileVault disables auto-login. After a power loss or a crash reboot, the Mini waits at the login screen. Resonant and Messages don't start until someone logs in. That is the expected recovery path, not a bug. The dead-man switch (step 7, set up in step 15) is what alerts you: the Mini's snapshots stop, and your phone gets a push within about 5 minutes.

- **Verify:** `fdesetup status`, `defaults read /Library/Preferences/com.apple.SoftwareUpdate AutomaticallyInstallMacOSUpdates`, `pmset -g | grep -E ' sleep|autorestart'` and `pmset -g assertions | grep caffeinate`
- **Expected:** `FileVault is On.`, `0`, `sleep 0` and `autorestart 1`, and caffeinate holding `PreventSystemSleep` / `PreventUserIdleSystemSleep`. `--check` shows `keep-awake  PASS` (advisory). If the key doesn't exist, check System Settings directly. `--check` shows `FileVault  PASS  on`. Confirm the UPS by pulling its wall plug for a few seconds: the Mini stays on.

### Backups of the store (BK-1)

The daemon backs `~/.resonant/resonant.db` up every day at 03:30 (`backup.daily_at`, your timezone) to `~/.resonant/backups/daily/resonant-YYYY-MM-DD.db`. It keeps the newest 7 copies plus the newest 4 Sunday ones, and runs while paused. Each copy is made with SQLite's backup API and checked before it replaces anything, so a bad copy never pushes out a good one. Nothing is texted on success. After 36h with no good copy you get one `hey, some issues here: backup: no successful backup in 37h …` and later a `resolved: backup is healthy again`. Copies you made yourself (for example before a migration) are never pruned, wherever they are.

- **Optional, a second disk:** create a folder on another disk (or in iCloud Drive), then tell Claude to set `backup.extra_dir: /Volumes/<disk>/resonant` and restart. Resonant never creates that folder, so an unplugged disk shows up as `backup  DEGRADED … extra copy failing: extra_dir does not exist (disk not mounted?)` within 36h instead of silently writing to the boot disk. An iCloud Drive folder is uploaded by macOS, not by Resonant. The copy holds your messages, tasks and approvals, so pick a place you trust. Use a folder of its own: retention deletes old `resonant-YYYY-MM-DD.db` files there too.
- **Verify:** `resonant backup now`, then `resonant backup list` and `resonant status`.
- **Expected:** `backup ok: …/backups/daily/resonant-<today>.db (<size>, integrity ok, <n> ms)`; `list` shows that file; `status` shows `backup      <time> (0h ago)` and, once the health monitor has run, `backup  ok`. `ls -ld ~/.resonant/backups/daily` shows `drwx------`, and the file `-rw-------`.

#### Restoring the store

Only if the store is damaged or a bad change has to be undone. Everything since the backup (tasks, approvals, runs, kv state) is lost.

1. Pick a copy: `resonant backup list`.
2. Stop the daemon so launchd doesn't restart it: `resonant daemon uninstall --no-ollama --no-keep-awake`. `resonant status` shows `daemon  DOWN (launchd: False)`. `resonant backup restore` refuses while the daemon's API answers or its LaunchAgent is loaded, and prints these steps.
3. Restore: `resonant backup restore ~/.resonant/backups/daily/resonant-<date>.db`. It checks the file (integrity, a Resonant store, a schema this code knows), asks, saves the current store to `~/.resonant/backups/pre-restore/` (never pruned; the raw files in a folder if the store is too damaged to copy), and restores. Expected: `<file>: integrity ok, schema v<n>`, `the old store was saved to …`, `restored …`, `the restored store is PAUSED …`.
4. Start it again: `resonant daemon install`. An older copy is migrated on start.
5. Check: `resonant status` (`daemon  up`, `autonomy off  (PAUSED)`) and `scripts/bootstrap.sh --check`, then text `/status`. When it looks right, text `/resume` (or `resonant resume`): the restored store always starts paused, because the copy's own kill-switch state may be older than your last `/kill`.

- **Rollback:** restore the `pre-restore` copy the same way.

### Two daemons on one checkout (PER-290)

Resonant can run more than one *instance* on the Mini, each with its own home, channels, principals, extensions, Claude workers and relay identity. The default instance is `resonant` (`~/.resonant`, the personal assistant over iMessage); a second one, such as the team coworker in Slack (`team`, set up in [Add a second instance](#add-a-second-instance) below), lives in `~/.resonant-<name>`. Once it is installed (`resonant --instance <name> daemon install`), both daemons run from `~/resonant` and its `.venv`, each with its own home. The second instance's install never touches the Ollama or keep-awake agents: those stay the default instance's, and the second instance uses the same Ollama. The commands below use `team` as the example name.

- **Deploy:** text `/update` to the default instance. It pulls and syncs once; if the pull adds a migration it backs up both stores first (`backups/daily/resonant-<date>.db` and `~/.resonant-team/backups/daily/team-<date>.db`); then it restarts the other instance, then itself. Each says "Back up" on its own channel. A stopped instance stays stopped (`Team: stopped, not started`). By hand: `uv sync`, `launchctl kickstart -k gui/$(id -u)/com.resonant.team.daemon`, then `launchctl kickstart -k gui/$(id -u)/com.resonant.daemon`. The second instance's own `/update` is refused: code updates come from the default instance.
- **Kill switch:** the default instance's `/kill` (or `resonant kill`) pauses the other instance too, within a tick, and names it in the reply (`Team: paused`, or `Team: couldn't pause (…)`; the default instance is paused either way). The default instance's `/resume` resumes the other one only if that pause came from the default instance: a pause an approver made on the team instance stays.
- **Verify:** `resonant status` and `resonant --instance team status` both show `daemon up`; after a `/kill`, `resonant --instance team status` shows `(PAUSED)`.
- **Rollback (both):** `cd ~/resonant && git checkout <previous commit> && uv sync`, then kickstart both daemons as above (`git checkout main` before the next `/update`, which refuses a detached checkout; a migration can't be undone this way: restore each store from the backup the deploy took, `resonant backup restore …` and `resonant --instance team backup restore …`, with each daemon stopped). To take the second instance out entirely: `resonant --instance team daemon uninstall` (it removes only `com.resonant.team.daemon`).

### Add a second instance

A second instance is configuration, not code: the same checkout and the same core, with its own config file, principals, Keychain service and LaunchAgent. The example here is the team coworker in Slack, instance `team` (display name "Team"); pick your own name and substitute it everywhere. What the name derives (see the header of [`config/team.example.yaml`](../config/team.example.yaml)): home `~/.resonant-team`, LaunchAgent `com.resonant.team.daemon`, Keychain service `resonant-team`, worker dirs `~/team/runs` and `~/team/code`.

1. **Config.** Copy the example into the instance's home, private:

   ```sh
   mkdir -p -m 700 ~/.resonant-team
   install -m 600 config/team.example.yaml ~/.resonant-team/config.yaml
   ```

   Edit it: `instance.name` and `display_name`, a free `api.port` (the example uses `7778`; the default instance has `7777`, and install refuses a port that is in use), `channels.slack.team_id`, `bot_user_id` and the `rooms` channel ids (invite the bot to each), and the `runner.session_env` refs your workers need. The brain's and the workers' rules start from [`config/team/brain-rules.example.md`](../config/team/brain-rules.example.md) and [`config/team/worker-rules.example.md`](../config/team/worker-rules.example.md); keep your real copies outside the repo, at the `instructions_file` paths the config names.
2. **Principals.** `install -m 600 config/principals.example.yaml ~/.resonant-team/principals.yaml`, then list who may ask for what on this instance: the owner (with a `slack:U…` identity), approvers and per-tool grants for members. This file is the instance's own; the default instance's `principals.yaml` doesn't apply here.
3. **Slack tokens,** in that instance's Keychain (the values go on the hidden prompt, never in the file):

   ```sh
   resonant --instance team secret set slack/bot_token   # xoxb-…
   resonant --instance team secret set slack/app_token   # xapp-…, connections:write
   ```

   `resonant --instance team secret list` shows both. Workers need a Claude credential of the instance's own (`runner/claude_token`, from `claude setup-token`), set the same way, plus any `session_env` secrets.
4. **Urgent items to the owner (optional).** Set the same `core/notify_token` value in both Keychains, `resonant --instance team secret set core/notify_token` and `resonant secret set core/notify_token_team`, then `resonant --instance team notify-owner test`.
5. **Install its LaunchAgent:** `resonant --instance team daemon install`. It installs only `com.resonant.team.daemon` and says the Ollama and keep-awake agents are left to the default instance.
6. **Relay (optional).** Give the instance its own ingest token as in [`supabase/README.md`](../supabase/README.md#a-second-instance-per-304), and have it watched from Fly (step 15, [A second instance on the relay](#a-second-instance-on-the-relay-per-305)).

- **Verify:** `resonant --instance team status` and `resonant --instance team secret list`.
- **Expected:** `daemon up`, the Slack channel connected, and a mention of the bot in one of its rooms gets a reply in the thread.
- **Rollback:** `resonant --instance team daemon uninstall`. Its home and Keychain items stay until you remove them.

## 3. Resonant's Apple ID

Resonant has its own Apple ID so that it can text you, and you can text it.

- Create a dedicated Apple ID with an **email handle**, e.g. a new `@icloud.com` address. Do **not** attach a phone number. Resonant uses iMessage only, never SMS.
- Sign it into **Messages.app** on the Mini. In Messages → Settings → iMessage, enable only that email address under "You can be reached for messages at".
- Set the handle in `~/.resonant/config.yaml`. It must be the lowercase email.

  ```yaml
  channels:
    imessage:
      self_handle: resonant@example.com
  ```

- **Verify:** `scripts/bootstrap.sh --check`, then from your phone send an iMessage to the handle.
- **Expected:** `imessage self_handle set  PASS  <your handle>` (the example value fails). The message on your phone turns blue ("iMessage"), not green, and it appears in Messages.app on the Mini.

## 4. Principals

Resonant only reads from, and only ever messages, handles listed in `~/.resonant/principals.yaml`. Your messages can arrive from your phone number **or** your Apple ID email, depending on which device sends them, so list both:

```yaml
principals:
  owner:
    role: owner
    identities: ["imessage:+15551234567", "imessage:you@icloud.com"]
```

Phone numbers are E.164 (`+` and the country code, no spaces). Emails are lowercase.

- **Verify:** `scripts/bootstrap.sh --check`
- **Expected:** `owner has imessage identity  PASS  2 handle(s)`. The example handles from `principals.example.yaml` fail.

## 5. Privacy permissions

Apple doesn't let a script grant these. Do them by hand in System Settings → Privacy & Security.

- **Full Disk Access** for the exact interpreter path that bootstrap prints (also shown by `--check` as `Full Disk Access target`). It looks like `~/.local/share/uv/python/cpython-3.12.*/bin/python3.12`. Click `+`, press ⌘⇧G and paste the path. The daemon reads `~/Library/Messages/chat.db` through this grant. A Python upgrade changes the path and silently drops the grant, so re-run `scripts/bootstrap.sh` after upgrading Python and re-grant the new path.
- **Automation** (the daemon controls Messages). macOS prompts the first time Resonant sends. Click **Allow**. You can review it later under Privacy & Security → Automation.

macOS grants Full Disk Access per app. `--check` reads `chat.db` as your terminal, so to get a `PASS` there, the terminal app needs Full Disk Access too. The daemon's own access is what the self-test proves.

- **Verify:** `resonant selftest imessage`
- **Expected:** the self-test reports that it sent a message to `self_handle` and read it back from `chat.db`, and it exits 0. This also triggers the Automation prompt on the first run. `--check` never runs the self-test because it sends a real message; it prints a `SKIP` pointing here. The self-test is safe while the daemon is running. Run from a terminal, it proves the terminal's Automation grant; the daemon's own grant is proven by its startup self-test.

## 6. Turn the channel on

Only after steps 1–5 pass. In `~/.resonant/config.yaml`:

```yaml
channels:
  imessage:
    enabled: true
```

Then reload the daemon and check it:

```sh
resonant daemon install   # reloads the LaunchAgents with the new config
resonant status
```

- **Verify:** `resonant status`, then text "hi" to the Resonant handle from your phone.
- **Expected:** `daemon  up (launchd: True)`, `dry_run  True`, and exit code 0. `--check` shows `daemon up  PASS` and `imessage channel enabled  PASS  enabled: True`. You get a reply on your phone.

## 7. Dead-man switch

The dead-man switch is the status relay: an app on Fly alerts your phone when the Mini's snapshots stop. It needs Supabase and Fly, so it is set up in [step 15](#15-phase-4-the-remote-dashboard-and-the-dead-man-switch); skip this step until then. `--check` reports `dead-man switch` as advisory: `PASS` once the relay is on (or the older `health.healthchecks_url` is set).

## 8. Local model

Ollama runs as a LaunchAgent, and bootstrap pulls `model.name` (default `qwen3:30b-a3b-instruct-2507-q4_K_M`, ~19 GB). Use an instruct (non-thinking) build: plain `qwen3:30b-a3b` is the thinking-only Thinking-2507 build, and the probe's tool-call check fails on it.

- **Verify:** `resonant model probe`, then `resonant model bench`
- **Expected:** the probe reports the model is loaded with the configured context length, and exits 0. The bench prints latency and tokens/sec. **Record the numbers** (date, model, macOS version) in your notes so regressions are visible. `--check` runs the probe (required). `curl -s http://127.0.0.1:11434/api/tags` should also list the model.

## 9. Router evals

*Gone: PER-256 deleted the labeler and `resonant eval router` (the local model no longer chooses an intent). Gate on the task eval below, on your own texts (the owner eval set, PER-248: see [`evals/README.md`](../evals/README.md#drafting-from-your-texts)).*

### End-to-end latency (Phase 1 exit criterion)

- **Verify:** `resonant bench e2e --model real --n 20` (after step 8, with the model warm). It runs the real reader, router, brain and channel against the configured Ollama model in a throwaway home, with a fake chat.db and a recording osascript runner, so it never texts anyone and is safe next to the live daemon.
- **Expected:** exit 0: `fast` p50 ≤ 1000 ms and `route` p50 ≤ 3000 ms (a greeting through the brain: the triage call and its reply; Claude's answers are not in this bench, PER-256). **Record the numbers** (date, model, macOS version) in the latency table in `docs/architecture.md`, replacing "pending go-live checklist".

### Task evals (the brain's bar, BR-6)

Since PER-256 the local model only routes and Claude answers. The old loop scored **91.0%** on the repo's example set (`--repeat 3`, bar ≥ 85%, no unapproved write); the example set now has scripted Claude plans and `guard` rows, and CI runs it with `--model scripted`. Run the task eval on your own texts before you rely on it, and again after a prompt or model change. Each text runs through the real router, brain, gate and channel in a fresh temp home with its own seeded world (repos, runs, files, notes, extensions): it never reads your state or `~/code`, never texts anyone, starts no Claude session (`ask_claude` is only recorded) and runs no side effect beyond the temp home's notes, reminders and facts. It is safe next to the live daemon, but it shares Ollama's one slot, so run it when you aren't texting Resonant.

- **Verify:** `resonant eval task` (after step 8, model warm). Without `--set` it uses `~/.resonant/evals/task.jsonl` when you have one, else the repo's `evals/task.example.jsonl`. `--only <id or category>` reruns a slice.
- **Expected:** `[loop]` accuracy ≥ 85% with `unapproved 0` and no timeouts (exit 0). A live local run grades routing only for the rows Claude would answer (`delegated`), so read the failed cases (text, route, reply) printed under it. The summary goes to `~/.resonant/evals/results/task-<ts>.json` (no texts); compare runs there after a model change. Record the accuracy and p50/p95 latency in `docs/brain-plan.md` §6.
- **Cold model.** The first triage call after anything else used the model (a restart, a fold, the pulse, an eval run) pays Ollama's prefill again (a few hundred tokens now). Texting "hey" once after a restart warms it.
- **Routing (BR-10).** The report adds `route` (how many turns went to Claude), accuracy per route, `kept wrong` (turns answered here that should have gone to Claude), triage accuracy on rows with an expected route. A live run never starts Claude: a handed-over turn is graded on routing, writes and forbidden tools only (`delegated`). `--route claude` checks every turn hands over cleanly. `--live-claude` (manual) grades a real Claude session's answers.

### Triage and Claude with Resonant's tools (BR-10, PER-256)

The local model's one call on each chat turn types the message; code decides who answers it (`brain.route: triage`, the default). Only a greeting or an ack (at most 6 words, nothing asked) and a plain "anything new?" stay here: a canned or one-line reply, or the news built from code. Everything else goes to Claude, whose answer arrives alone (no prefix); a short ack goes out first only if it takes over 8 s (`brain.claude_session.ack_after_s`). Claude has Resonant's tools (runs, PRs, notes, reminders, logs, extensions…) through the same gate, approvals and trust rules; its own tools stay read-only plus the gated shell, and it never sends email or changes calendar events.

- **Knobs** (`~/.resonant/config.yaml`, then `resonant restart`): `brain.route` (`triage` | `claude`: `claude` sends small talk and news too; `local` is deprecated and read as `triage`), `brain.triage.timeout_s` (8: past it the turn goes to Claude), `brain.ask_claude.resonant_tools` (true), `brain.claude_session.ack_after_s` (8) and `retry_after_s` (60). `brain.mode` and `brain.triage.bias` are ignored (a warning at start).
- **Usage.** Every substantive text is one message to Claude on your Claude subscription. There is no daily cap by default (`brain.ask_claude.daily_cap: 0`; set a number to have one) and a runaway guard of 60 messages an hour (`brain.claude_session.max_per_hour`). Past either you get one text saying so, and approvals and `/status` still work until it passes. When Claude hits its usage limit you get one text (`I'm at my Claude limit until 3pm; I can still do approvals and /status.`), later texts get `Still at my Claude limit until 3pm.`, and Claude comes back on its own after the reset. Nothing is answered in its place. When Claude is down (a crash, not logged in) you get `Claude is unavailable right now; approvals and /status still work. I'll try again in a minute.` and one retry.
- **How to go back.** `brain: {ask_claude: {resonant_tools: false}}` makes Claude read-only again, as in BR-5. There is no local-model answering to go back to (the intents path was deleted).
- **Over iMessage** (the phone test list; check `/approvals` and the replies):
  1. "hey": `Hey!` or a short line, a second or two, no Claude.
  2. "what's R4 doing" or "remind me in 10 minutes to stretch": one Claude answer (the reminder reply confirms after the tool ran), no prefix.
  3. "why did the last resonant PR change the router?": the answer naming the PR and what changed; a short lowercase ack first only if it took over ~8 s.
  4. A link ("summarise https://…"): Claude's summary.
  5. "compare what R3 and R4 did and add a note with the differences": Claude's answer with `Added note …` as a report line (or, if it read a page or a file first, an approval prompt after the answer: `yes` adds it once, `no` replies `Not done.`).
  6. "how much did I spend last week" (no money tool installed): never an invented amount; Claude says it can't check, or `I couldn't check that just now.`
  7. "merge R3" (a run with a ready PR; L2 asks): Claude's answer says it's waiting on your yes, the approval prompt follows it (no code in Claude's text), `no` replies `Not done.` (`yes` merges once).
  8. "don't ask me before making linear tickets": `allow_tools` is asked and the reply says it waits on your yes. A bare `yes` right after a Claude answer asks for the code (`Reply yes A7 to confirm.`).
  9. A follow-up after (3): "and who merged it?": Claude answers using the earlier answer.
  10. `/kill`, then any text Claude would answer: no Claude session starts (asks are refused while paused) and nothing changes; `/resume` after.
  11. From a member's phone (if you have one): small talk works; anything else gets `I can only take that from the owner right now.`

### The Claude brain: one long-lived session (BR-11)

Since BR-11 the hard texts above all go to **one** Claude session that stays up (the "Claude brain"): it remembers the conversation itself, so a follow-up doesn't have to restate things, and it skips a cold start per text. It still has only the read-only built-ins plus Resonant's tools through the gate; nothing about approvals changes. It starts on the first hard text after a restart (resuming the same conversation when it can), restarts itself after a crash or a hang (primed with a short summary from Resonant's own records), and starts a fresh one after 50 turns or 12 hours. One text at a time: a second text while one is in flight gets an ack like `on it (after "why is R4 slow", then this)` at once, and past `queue_max` (5) waiting you're told it's busy.

- **Knobs** (`~/.resonant/config.yaml`, then `resonant restart`): `brain.claude_session: {enabled: true, remote_control: false, rotate_turns: 50, rotate_hours: 12, turn_timeout_s: 240, queue_max: 3, max_per_hour: 60, pause_check_s: 5, transcript_days: 14, max_turns: 40}`. `enabled: false` goes back to a separate `claude -p` per hard text (BR-10). `remote_control: true` asks the session for a Remote Control link when it starts: `/status` and the dashboard's Claude card show it (`Claude brain: up · N turns · Remote Control: https://claude.ai/code/…`), so you can open the same conversation in the Claude app.
- **Over iMessage** (BR-11 phone tests, after the BR-10 list):
  1. "why is R4 slow?", then "and how do I fix it?": two answers; the second clearly knows the first. `/status` shows `Claude brain: up · 2 turns`.
  2. Two hard texts back to back: the second one's ack says `(after "…", then this)`; the answers come in order.
  3. `resonant restart`, then a follow-up: the answer still knows the earlier question (the session resumed).
  4. `/kill`: `/status` shows `Claude brain: down`; `/resume`, then a hard text: it starts again.
  5. Optional, with `remote_control: true`: the link on `/status` opens the session in the Claude app.

### Batch approvals (BA-1)

Since BA-1 a text that needs several changes asks **once**: Claude (or the local model) keeps proposing, every change that needs your yes waits, and after the answer one prompt lists them all. `yes` runs each once, in order, and replies with a line per change; `no` (or 30 minutes of nothing) runs none. One change still gets the old single prompt. Up to 10 changes wait on one yes (`gate.batch_max`), and up to 5 changes that don't need asking (L3, or a standing "don't ask") run per text.

- **Over iMessage** (needs the Linear extension, step 12 Optional; or swap in any two notes, watches or merges):
  1. "close RES-12, RES-14, RES-15 and RES-19" (real keys from your Linear, ones you're happy to close): Claude's answer saying it's waiting on your yes (no code in it), then **one** message: `[D7] OK to make these 4 changes?` with `1. linear: save issue id="RES-12", state="Done"` … `4. …` and `Reply yes / no, or yes 1,3 D7 for just those.`
  2. `/approvals` shows it as one line (`D7 · 4 changes: …`); `/approvals D7` lists each change with its args.
  3. `yes`: one reply with four `Done: linear: save issue …` lines; Linear shows the four closed. `yes` again: `Nothing is waiting for approval.`
  4. Repeat with "comment 'test' on RES-12 and delete RES-14" (if you add an L1 tool) or any batch with a destructive change: the prompt ends `Some can't be undone. Reply yes D7 / no, or yes 1,3 D7 for just those.`; a plain `yes` gets `Reply yes D7 to confirm.`
  5. Repeat (1), then `no`: `Not done.`, nothing changes in Linear.
  5b. Repeat (1), then `yes 1,3 D7` (PER-255): one reply, `Done:` for RES-12 and RES-15 and `Not done: … (not approved).` for the other two; Linear shows only those two closed. `yes 5 D7` on a fresh batch of four gets `Not done: D7 has 4 changes. Reply yes 1,3 D7 with numbers from its list.` and nothing changes.
  6. "dont ask for perms for linear tickets": an approval prompt naming exactly what stops asking (`stop asking before linear.save_comment and linear.save_issue when you ask in chat …? Reply yes / no`); `yes` → `Rules: don't ask before running linear.save_comment in linear (rule N); … linear.save_issue … (rule M). Changes after outside content still ask.` `/rules` lists both.
  7. Then (1) again: no prompt; Claude's answer ends with the four `Done: linear: save issue …` lines. (If Claude read the tickets first, e.g. "read RES-12 and close it", the saves still ask, as one batch: it read outside content.) `/rules forget <N>` (each) goes back to asking.
  8. `/kill` between a batch prompt and your `yes`: `Not done: Resonant is paused (/kill), so none of the 4 changes ran.`; `/resume` after.

## 10. Remote dashboard access

On the Mini, the dashboard is at `http://127.0.0.1:7777/` and needs no setup. The API binds to `127.0.0.1` only (config validation enforces it), so from anywhere else you use the remote copy, which the status relay feeds: set it up in [step 15](#15-phase-4-the-remote-dashboard-and-the-dead-man-switch). iMessage doesn't need it.

## 11. Phase 2: approvals, then real ops

Two stages. Stage A checks every Phase 2 path with `dry_run: true`, so ops tools only say what they would do. Stage B turns `dry_run` off so `/restart` and `/update` act. Codes in the replies (`A7`, `D7`) vary: use the one you get. Times and commits are examples.

### Stage A: `dry_run: true`

Deploy Phase 2. The live checkout must be on `main`, not a detached HEAD (`/update` needs it in stage B):

```sh
cd ~/resonant && git switch main && git pull --ff-only && uv sync --frozen
resonant daemon install   # also installs the keep-awake agent (step 2)
```

`~/.resonant/logs/resonant.jsonl` shows `gate=policy dry_run=True`, and `scripts/bootstrap.sh --check` shows `store schema <n>  PASS` (the latest migration; 11 today) and `dry_run  PASS  true`. Then text Resonant:

1. **Notes (no prompt).** `/note milk` → `Saved note 1: "milk"`. `/notes` → `Notes (1):` / `1. milk`. `/unnote 1` → `Deleted note 1.`. `/notes` → `No notes.`
2. **L1 needs the code.** `/note a`, then `/notes clear` → `[D7] delete all 1 note? This can't be undone. Reply yes D7 / no`. A plain `yes` → `Reply yes D7 to confirm.` and nothing is deleted. `yes D7` → `Cleared 1 note.`. Repeat with `no` → `Not done.`
3. **Reminders.** `/remind in 2 min test` → `⏰ Reminder 1 set for 3:02pm: "test"`, and `⏰ test` arrives on time. `/remind in 5 min x`, then `resonant daemon install` (a restart): it still fires, once. `/remind in 1 h y`, `/reminders` lists it, `/unremind 3` → `Cancelled reminder 3.` and it never fires. `/remind 3 x` → `say 3pm or 15:00. Usage: /remind <when> <text>`.
4. **Dry-run ops and reads.** `/restart ollama` → `Dry run: would restart Ollama`. `/restart resonant` → `Dry run: would restart Resonant`. `/update` → `Dry run: would update Resonant`. `/disk` and `/logs 5` answer.
5. **Discovery.** `/projects` lists recent work by state (`/note` items show as `command · /note`, never the text). `/help` lists every command, `/help rem` only the reminder ones, and `/remnd 3pm x` → `Unknown command /remnd. Did you mean /remind?` with nothing run.
6. **Chat phrasing.** "remind me in 10 minutes to stretch" → `⏰ Reminder N set for …: "stretch"`. "what can you do?" answers from the command list. "clear my notes" → `[D7] delete all … notes? …`; reply `no` → `Not done.`. "restart ollama" → `Dry run: would restart Ollama`.
7. **Kill switch.** `/kill` → `kill switch engaged`. `/note y` → `[A7] add note text="y"? Reply yes / no` (explicit commands ask now). Send `/kill` again: it is a command, not an answer, and the note stays pending. `yes` → `Saved note …: "y"`. `/resume` → `resumed: autonomy on, unpaused`, and `/note z` runs with no prompt again.

- **Verify:** `resonant approvals list` and `scripts/bootstrap.sh --check`
- **Expected:** `no pending approvals`; `autonomy on  PASS` and `approvals not stale  PASS`.

### Stage B: `dry_run: false`

Set both in `~/.resonant/config.yaml`. `ops.uv_path` is the absolute path from `which uv`, since launchd's `PATH` has no Homebrew:

```yaml
dry_run: false
ops:
  uv_path: /opt/homebrew/bin/uv
```

Then `resonant daemon install` and `resonant status` (`dry_run  False`). `--check` shows `dry_run  PASS  false (Phase 2 gate installed)`, `ops.uv_path set  PASS` (required now) and `repo on main and clean  PASS`. Then:

1. **Restart Ollama.** `/restart ollama` → `Restarted Ollama.`; `resonant model probe` still passes.
2. **Restart Resonant.** `/restart resonant` → `Restarting Resonant…`, then a few seconds later `Back up (a1b2c3d), down 6s`.
3. **Chat asks first.** "please restart resonant" → `[A7] restart Resonant? Reply yes / no`. `no` → `Not done.`. Ask again and reply `yes` → `Restarting Resonant…`, then `Back up …`. "please restart ollama" (L3) just runs → `Restarted Ollama.`
4. **Update.** On a clean `main`, `/update` → `Already up to date (a1b2c3d).`, or `Updated a1b2c3d → e4f5a6b, restarting…` then `Back up …`. Then `touch ~/resonant/x` and `/update` → `Failed: update Resonant (working tree has changes; not updating)`; `rm ~/resonant/x`. On a detached HEAD or another branch it refuses too (`not on main`).
5. **Crash mid-approval.** "please restart resonant", then before replying `kill -9 $(pgrep -f 'resonant daemon run')`. launchd restarts the daemon; reply `yes` → it restarts exactly once and says `Back up …`.
6. **Clean up.** `resonant approvals list` → `no pending approvals`.

- **Verify:** `scripts/bootstrap.sh --check` and `resonant status`
- **Expected:** exit 0, `dry_run  False`.
- **Rollback:** `/kill` (everything above L0 asks), or set `dry_run: true` and run `resonant daemon install`.

## 12. Phase 3: extensions, jobs and the briefing

Stage B of step 11 is done (`dry_run: false`). Deploy Phase 3 with `/update` (or `git pull --ff-only && uv sync --frozen` and `resonant daemon install`). `~/.resonant/logs/resonant.jsonl` shows `extensions=0` on start, and `scripts/bootstrap.sh --check` shows `store schema <n>  PASS` (the latest migration; 11 today), `extensions dir  PASS  none installed yet` and `briefing scheduled  PASS  daily 08:00 …; next …`.

The shipped manifests list the approver `owner`, so the owner in `~/.resonant/principals.yaml` must be named `owner`, as in step 4. Otherwise `ext add` refuses with `approver 'owner' is not a known principal`.

Codes (`A7`, `D7`), times, pins, PR numbers and counts below are examples.

### In the terminal on the Mini

1. **The GitHub token.** Create a fine-grained personal access token limited to the repos you want watched, with repository permissions Metadata, Contents, Pull requests, Checks and Actions, all **read** (see [`extensions/github/README.md`](../extensions/github/README.md#token)). Then:

   ```sh
   resonant secret set github/token     # paste it at the hidden prompt, twice
   resonant secret check github/token   # github/token: ok (no prompt)
   resonant secret list ~/resonant/extensions/github   # github/token ... present
   ```

   `set` says `stored github/token`. No Keychain dialog may appear for `check`. If one does, the item's access list doesn't trust `/usr/bin/security`: `resonant secret rm github/token` and set it again from this terminal.

2. **Install github.** `resonant ext add repo:github`. Check the screen:
   - the heading `github repo:github@<commit> digest <digest>`;
   - **Escalations** first: the secret `token`, the approver `owner`, `merge_pr` (L1), and `its code runs gh (network)` (the manifest's `bins: [gh]`: `gh` is pinned by its real path, so it must be the Homebrew one at `/opt/homebrew/bin/gh`; a `gh` a worker could replace is refused);
   - then the tools (`prs`, `pr`, `rerun_failed` L3, `merge_pr` L1), the jobs `watch` (every 10 minutes, L0) and `digest` (07:50, L0), no notify events (GH-2: nothing texts on its own; the hourly rollup reads the watch), and the health check.

   Type `github`. (If a later `brew upgrade gh` removes the pinned keg, the extension isn't loaded and `bootstrap.sh --check` shows `argv0 missing`; `resonant ext update github` pins the new one.) It prints `Installed github repo:github@…` and `Restarting the daemon; it texts you when it's back.`, and over iMessage you get `Back up, down 4s` / `Installed github`.

3. **Optional: the example.** `resonant ext add repo:example`, type `example`. Its `morning-ping` texts `[example] ping` on weekday mornings from the second run on. Skip it if you don't want that.

4. `scripts/bootstrap.sh --check`: `extension github pin  PASS  enabled, <commit> digest <digest>, copy ok`, `secret github/token  PASS  present (value not read)`, `extension jobs scheduled  PASS  2 job(s); next github/watch …`.

### Over iMessage

1. **List.** `/ext list` → `Extensions (1):`, then `github · enabled · <commit> digest <digest> · 4 tools`, `- digest (L0) · next tomorrow 7:50am · never run`, `- watch (L0) · next …`, then `core · built in` and `- briefing (L0) · next tomorrow 8:00am · …`. Once the health check has run, the github line ends `· health ok`.
2. **Help.** `/help github` lists `/github prs`, `/github pr <repo> <number>`, `/github rerun_failed <repo> <number>` (L3) and `/github merge_pr <repo> <number> <head_sha>` (L1). `/gihub prs` → `Unknown command /gihub. Did you mean /github?`, and nothing runs.
3. **PRs, no prompt.** `/github prs` → `github prs: 3 open PRs, 1 failing CI, 0 awaiting your review`. This is also the daemon-side Keychain check: the daemon read the token with nobody at the screen. If no Keychain dialog appeared on the Mini and the reply isn't `Not done: secret github/token …`, the LaunchAgent reads it without a prompt.
4. **Chat.** "show my PRs" → an answer about your open PRs (the router labels it `extension:github`).
5. **No token anywhere.** On the Mini, `grep -c '<first 6 chars of the token>' ~/.resonant/logs/resonant.jsonl` and `sqlite3 ~/.resonant/resonant.db "SELECT COUNT(*) FROM audit_log WHERE detail LIKE '%<first 6 chars>%'"` both print `0`.
6. **Watch.** `/ext run github/watch` → `github/watch: done: 3 PRs watched, 5 events` (CI events plus one `pr_active` per open PR). Nothing arrives: the watch never texts on its own (GH-2), and the first run after install is a baseline, so PRs that were already quiet or merged aren't announced by the rollup either.
7. **CI goes red, quietly.** Push a commit that fails CI to a scratch PR. No text. "any of my PRs failing CI?" → the scratch PR with its failing check. Merge another PR of yours: the next top of the hour, `btw:` / `Workers:` / `Merged: resonant#40 <title>`. Leave a PR untouched for 4 hours: once, `Looks like resonant#41 <title> (~4h quiet) got dropped. You should take a look.`
8. **A text for one repo, then mute.** "text me right away when CI fails in resonant" → `Rule added: text right away on ci_failed in resonant (rule N).`. Break CI again: within about 10 minutes, once, `[github] ✗ resonant#41 CI failed (<workflow>)`. `/ext mute github 1h` → `Muted github until 3:45pm.`; break it again: nothing arrives, then or later. `/ext mute github off` → `Unmuted github.`, and `/rules forget N`.
9. **Briefing.** `/ext run core/briefing` → the briefing (one line per section with something in it, e.g. `▶ 1 running, 1 waiting (approval)`, or one short line such as `Morning. Nothing for today.`), then `Briefing sent.`. The next morning it arrives by itself at 08:00, with the 07:50 github summary under `Updates:` (`[github] 3 open PRs, 1 failing CI, 2 awaiting your review`).
10. **Kill switch.** `/kill` → `kill switch engaged`. Due jobs are skipped: `sqlite3 ~/.resonant/resonant.db "SELECT at, extension, tool FROM audit_log WHERE action = 'job.skipped_paused' ORDER BY id DESC LIMIT 3"` shows the next `job_watch`. Any extension process still running is killed (`job.killed`), and no notifications or briefing are sent. `/ext run github/watch` → `Paused: nothing runs until /resume.`. `/resume` → `resumed: autonomy on, unpaused`; the skipped runs are not caught up, and the next `watch` runs on time.
11. **Tamper.** On the Mini: `chmod u+w ~/.resonant/extensions/github/README.md && echo x >> ~/.resonant/extensions/github/README.md`, then `/restart resonant`. After `Back up …` you get, once: `github changed on disk since you approved it; disabled. resonant ext update github to review`. `/ext list` shows `github · disabled_tampered · …`, and `/github prs` no longer exists. In the terminal, `resonant ext update github` shows the changed file and the full review; type `github`. `Back up …` / `Updated github`, and `/ext list` shows it `enabled` again.

### Optional: the writes

Only if you want them (see the github README). Edit the token: Actions **read and write** for `rerun_failed`; Contents and Pull requests **read and write** for `merge_pr`. The Keychain item doesn't change.

- `/github rerun_failed alice/resonant 41` on a PR with a failed run: it runs without asking (L3) and replies `Done: github: rerun failed …`. With nothing to re-run it replies `Failed: github: rerun failed …` and changes nothing.
- `/github pr alice/resonant 41` shows the head SHA. `/github merge_pr alice/resonant 41 <sha>` → `[D7] … merge pr …? This can't be undone. Reply yes D7 / no`. `no` → `Not done.`. Only `yes D7` merges, and only if the head is still `<sha>` and checks are green.

### Optional: Linear (an MCP server over HTTP)

[`extensions/linear`](../extensions/linear/README.md) wires Linear's hosted MCP server (`https://mcp.linear.app/mcp`) with a personal API key as its bearer token. Reads are L0; `save_issue` and `save_comment` are L2 (a plain yes first).

1. In Linear's settings, create a **personal API key** (Read only, or Read + Write for the two writes).
2. `resonant secret set linear/token` (paste it at the hidden prompt), then `resonant secret check linear/token` → `linear/token: ok`.
3. `resonant ext add repo:linear`. It first asks `MCP server linear at https://mcp.linear.app/mcp needs linear/token to list its tools.` / `Send linear/token to mcp.linear.app now? [y/N]`; answer `y`. The screen shows `! mcp server "linear" calls "https://mcp.linear.app/mcp" (http, network), sends secret token as its bearer token`, one `! mcp tool … pin <12 hex>` line per tool (reads `read L0`, the writes `write L2: asks`), and a note listing the server tools it never exposes. Type `linear`. If it says `mcp server linear has no tool <name> (renamed? it has <names>)`, Linear renamed a tool: see the README. (Before LN-2 it also refused with `mcp tool save_issue: its schema has a bad 'pattern' value` or `… value under not or oneOf`; long or ECMA-only patterns are now dropped, rewriting `oneOf`/`not` over them so the check is only looser, so neither line should appear. If an `mcp tool …: its schema has a bad … value` line still does, note the tool and keyword for a ticket.)
4. Over iMessage: "what's on my Linear" → your issues (labeled `extension:linear`, no asking). "make a Linear ticket for <x>" → `[A…] … save issue …? Reply yes / no`; `no` → `Not done.` "add a comment on <KEY-123> saying <x>" → `… save comment …? Reply yes / no`.
5. `/kill` while a Linear call runs ends it (`maybe happened` for a write); `/resume` brings it back.

- **Verify:** `scripts/bootstrap.sh --check`
- **Expected:** exit 0; `extension github pin`, `secret github/token`, `extension jobs scheduled` and `briefing scheduled` all `PASS` (and `extension linear pin`, `secret linear/token` if you installed it).
- **Secret expiries (PER-313):** one `secret expiry <ref>` row per present secret. `FAIL 0 … unknown: resonant secret expiry <ref> --expires-in <N>d` means no expiry is recorded and none is assumed: run that command with the token's real lifetime (the owner does, or Claude when you give the date in words). An expired one is `FAIL 1` with its renew command. `runner/claude_token` is assumed to last 365 days from when it was set (`assumed`).
- **Rollback:** `resonant ext remove github`, type `github`: its tools, jobs and commands go after the restart. It keeps `~/.resonant/ext-data/github/` (`--purge` deletes it) and prints `resonant secret rm github/token` for the token it leaves. `/kill` stops everything at once in the meantime.

## 13. Phase 3.5: the pulse

Step 12 is done. Deploy with `/update` (or `git pull --ff-only && uv sync --frozen` and `resonant daemon install`). `scripts/bootstrap.sh --check` shows `store schema <n>  PASS` (the latest migration; 11 today) and `pulse scheduled  PASS  hourly America/Los_Angeles; quiet 00:00-06:00; next …`. The pulse sends nothing until an installed extension with a `report:` grant reports something.

Times, codes and figures below are examples.

### Over iMessage

1. **Status.** `/pulse` → `Nothing new since the last update.` (plus `Open: …` per source once items exist). `/pulse now` → `Nothing new to send.`
2. **List.** `/ext list` shows `- pulse (L0) · next …` under `core · built in`, next to `briefing`.
3. **The github summary.** With github installed (step 12), the 07:50 `digest` reports a low item, so nothing is texted for it. The next 08:00 briefing shows it under `Updates:` (`[github] 3 open PRs, 1 failing CI, 2 awaiting your review`); a later morning with the same counts leaves it out (the owner heard it). A hard-coded line is no longer in the briefing.
4. **Try the urgent path (the example).** On the Mini: `resonant ext add repo:example`, type `example`. Then over iMessage:
   - `/ext run example/incident` once. This is the job's silent baseline, so nothing arrives.
   - `/example incident failing` → within 5 minutes, once, at any hour: `[example] 🔴 Demo service failing: checkout 5xx`. A second `/ext run example/incident` says nothing more (same state, told once).
   - `/example incident resolved` → within 5 minutes: `[example] ✓ Demo service recovered`.
   - `/example incident resolved` again → `no incident open`, and nothing is texted.
5. **Try the hourly "btw".** The example's fake `pnl` reports at `:55`, and a job's first run after install is a silent baseline, so run `/ext run example/pnl` once first. After that, at the top of an hour in which the rounded figure moved (it follows the hour), one message: `btw:` / `[example] PnL -$1.8k today`. Or `/pulse` to preview it and `/pulse now` to send it. Nothing is sent in an hour where nothing changed.
6. **Kill switch.** `/kill` pauses the scheduler, so no job runs and no report arrives while paused. With a `pnl` item pending, `/pulse now` → `Paused: pulse not sent.` Then `/resume`: the next pulse carries the pending `pnl` change, once. An urgent report is not held in a queue while paused: set `/example incident failing` after `/resume` and the `incident` job texts it within 5 minutes.
7. **Mute.** `/ext mute example 1h`: example items are skipped by the pulse and the briefing. `/pulse` shows `example 1 (muted until …)` under `Open:`.
8. **Clean up.** On the Mini: `resonant ext remove example`, type `example`.

### What to expect

- Urgent items text immediately at any hour, at most 20 an hour per extension. Normal items go out in one `btw:` message at the top of each hour, never between 00:00 and 06:00 (the 06:00 pulse carries what was held), and never in the 08:00 hour (the briefing covers it). The briefing always sends, even as one short line (`Morning. Nothing for today.`).
- An item the owner has heard is not told again until its state changes (`A`, `B`, `A` is three tellings).
- An approval asked between :30 and :50 past an hour and still waiting at the top of the hour is mentioned once in that `btw:` (re-mentions need it 10 minutes old, and approvals expire after 30). Others expire before a pulse sees them.

- **Verify:** `scripts/bootstrap.sh --check`
- **Expected:** exit 0; `pulse scheduled  PASS`. The row is a `FAIL` (required) if `pulse.enabled` is false.
- **Rollback:** `pulse: {enabled: false}` in `~/.resonant/config.yaml` and `resonant daemon install` stops the hourly pulse (urgent reports and the briefing's Updates still work); `resonant ext remove <name>` removes a noisy reporter; `/ext mute <name> 8h` quiets one for now.

## 14. Employee mode: Claude workers

Step 13 is done. Deploy with `/update` (or `git pull --ff-only && uv sync --frozen`), then do terminal step 1 below before anything else. Workers need a Claude credential: with the default `runner.guard: off` your own `claude` login on the Mini is enough (step 2); until one works, everything else keeps working, while `/runs` and "spawn a claude to …" answer `The runner isn't set up: a Claude login (or secret runner/claude_token …)` and nothing can start a run.

**You can start with just Claude** (steps 1 and 2). Workers run as soon as it is set: a scratch run works fully, and a repo run works in a worktree of your checkout and commits to its local branch, but can't push or open a PR yet. The start reply says so up front (`On it: R1 · web. … Heads up: no push yet (GitHub App not set up); the work stays on a local branch.`) and the end reply names the branch (`R1 done (4m): work is on local branch resonant/r1-… in ~/code/web; can't push yet: the GitHub App isn't set up.`). Steps 3 and 4 unlock the rest, in any order: the GitHub App lets workers push and open PRs (it needs step 4 too, since Resonant finds and checks the PR with its own token), and Resonant's own token unlocks cloning private repos (until then a private repo needs a checkout already in `~/code/<name>`; a public one is cloned anonymously), naming repos it hasn't seen, merging, creating repos, adding CI and fork runs. Each of those says what it needs when asked, and `/runs` lists what's still missing.

What you get ([`employee-plan.md`](employee-plan.md)): you text Resonant like an employee. "spawn a claude to build out the search page in web" gets `On it: R4 · web.`, and a Claude Code worker starts in a git worktree of your real checkout, `~/code/<repo>`, with your `.env` files, Docker and the network. An ask with no repo ("do a manual db update in acme-prod …") gets an empty scratch dir. Workers act on standing trust. They ask you only for something net new (a new system, a new kind of action, anything irreversible, anything that costs money), and they ask questions when they need you (`R4 asks: …`). Good news (a PR, done, merged) goes into the hourly digest; failures, questions and checks text you right away. **By default there is no sandbox** (`runner.guard: off`, GD-1): a worker runs like you at the keyboard of this dedicated Mini, with your real `HOME`, so it loads your `~/.claude` (skills such as `/robot-surf`, your `CLAUDE.md`, settings and MCP servers) and, with no token set, your `claude` login. It follows the trust rules because it is told to; nothing stops it reading the Keychain or `~/.resonant`. `runner.guard: thin` brings back the **thin guard** (a macOS sandbox that only protects Resonant itself: workers can't write `~/.resonant` or the installed daemon, read the Keychain or Messages, signal the daemon, add auto-start entries or reach the API port), at the cost of your Claude setup and of working on Resonant itself. Codes (`R1`, `K4`), PR numbers and times below are examples.

### In the terminal on the Mini

1. **Reinstall the LaunchAgents.** The daemon's PATH is now system-only, so it never runs a tool a worker could replace:

   ```sh
   resonant daemon install
   ```

   `resonant status` shows `daemon  up`. `scripts/bootstrap.sh --check` shows `store schema 12  PASS` and `runs table  PASS`.
2. **Claude Code, `gh` and a Claude login.** Claude Code must be installed (`claude --version`), and so must `gh` at `/opt/homebrew/bin/gh` (`runner.gh_path`; `brew install gh` if it isn't). With the default `runner.guard: off`, **your own login is enough**: run `claude` once in the Mini's terminal and log in (`claude auth status` says you are). Resonant checks it with `claude auth status` (cached for 10 minutes) and asks for a token only when no login works. Optional, and required with `runner.guard: thin`: a token. `claude setup-token` prints a long-lived token for your subscription, then:

   ```sh
   resonant secret set runner/claude_token    # paste it at the hidden prompt, twice
   ```

   A set token wins over your login. For API billing instead, set `runner/anthropic_key` (and `runner.max_budget_usd` in config); it is used only when no token is set, and it is the only time `ANTHROPIC_API_KEY` reaches a worker.
3. **The GitHub App** (workers' per-run tokens: one repo, one hour, PRs as `<app>[bot]`; [`repos-plan.md`](repos-plan.md) D10, kept by the employee plan). Without it workers still run and commit locally; this is what lets them push and open PRs:
   1. On github.com: Settings → Developer settings → GitHub Apps → New GitHub App. Any name and homepage URL; untick **Webhook → Active**.
   2. Repository permissions:
      - **Read and write:** Contents, Pull requests, Issues, Workflows, Actions.
      - **Read-only:** Checks, Commit statuses, Metadata.
      - **No Administration** (leave it at "No access"), and no organization or account permissions.
   3. Create it, then **Install App** on your account, for **All repositories** (this also covers forks made later).
   4. On the app's page, **Generate a private key**. It downloads a `.pem`. Store it and delete the file:

      ```sh
      resonant secret set runner/github_app_key --from-file ~/Downloads/<app>.<date>.private-key.pem
      rm ~/Downloads/<app>.<date>.private-key.pem
      ```

   5. Tell Claude the **App ID** (on the app's General page) and the **installation ID** (the number at the end of `github.com/settings/installations/<id>`). They aren't secret. Claude adds them to `~/.resonant/config.yaml` and restarts the daemon:

      ```yaml
      runner:
        github_app: {app_id: 123456, installation_id: 78901234}
      ```

4. **Resonant's own GitHub token** (`runner/github_token`: daemon-only, never in a worker; it reads repos and CI, keeps the mirrors, checks and merges PRs, creates repos and adds starter CI). Without it workers still run on repos you have checked out (or public ones); a push needs it as well as the App. A **fine-grained** personal access token, resource owner your account, **All repositories**:
   - **Read and write:** Contents, Pull requests, Administration (to create repos), Workflows (starter CI).
   - **Read-only:** Checks, Commit statuses, Metadata.

   ```sh
   resonant secret set runner/github_token
   ```

5. **Optional: the upstream-PR token** (`runner/github_public_token`, fork runs only: PRs to other people's public repos). A **classic** token with only the `public_repo` scope. Without it, fork runs are refused with a sentence naming it; nothing else needs it.

   ```sh
   resonant secret set runner/github_public_token
   ```

6. **Only with `runner.guard: thin`: the authenticated sandbox probe.** With the default `off`, `resonant sandbox check` prints `guard: off …` and skips every probe (`--thin` probes the profile anyway, before you switch). Under `thin` it proves the guard's denies and that a real `claude -p` authenticates inside it:

   ```sh
   read -rs T   # paste the Claude token, then Enter; nothing is shown or saved to history
   CLAUDE_CODE_OAUTH_TOKEN="$T" resonant sandbox check; unset T
   ```

   No row `FAIL`, and `claude -p with CLAUDE_CODE_OAUTH_TOKEN` and `daemon env holds no secrets` `PASS` (a `SKIP` whose control can't run here, such as no running Docker socket, is fine). The token is in that one command's environment only: don't put it in a file, a command line or the LaunchAgent. Run `resonant sandbox check` again after every macOS update.
7. `scripts/bootstrap.sh --check`, all advisory:
   - `runs table  PASS  schema v11` (or later);
   - `runner sandbox`: `SKIP  runner.guard is off: …` (the default), or `PASS` under `thin`;
   - `runner guard  PASS  off: workers run like you at the keyboard …` (or `thin: …`);
   - `runner repo resonant  PASS  /Users/<you>/resonant (registered at start)`: the daemon's own checkout (`ops.repo_path`) is the repo `resonant`, no config needed;
   - `runner github app  PASS  app 123456, installation 78901234`;
   - `runner secret runner/claude_token (or runner/anthropic_key)`: `PASS  present (value not read)`, or with the guard off and no token `PASS  not set: your own claude login works (guard off)`;
   - `runner secret runner/github_token` and `runner secret runner/github_app_key`: `PASS  present (value not read)`. Until steps 3–4 are done, their rows (and `runner github app`) say `FAIL  … workers still run; needed to push and open PRs: …`: advisory, not a blocker;
   - `runner secret runner/github_public_token (fork runs)`: `PASS`, or `SKIP` if you skipped step 5;
   - `runner code dir`: `SKIP` until adding a repo (or its first run) creates `~/code` by cloning the repo there, then `PASS`;
   - `runner repos`: `SKIP` is fine. Repos don't need listing: they are registered the first time you name one (or `/repo add`). An entry in `runner.repos` is only a per-repo override (`path` for a checkout outside `~/code`, `allow_github_changes: false`, `base`);
   - four `SKIP  owner step` rows: the first-run checks below and branch protection;
   - for each `runner.repos` entry, `runner repo <name> has CI`: `SKIP  no mirror yet` until its first run, then `PASS` (a `FAIL` means Resonant won't merge its runs until it has CI: `/repo ci <name>`).

### On GitHub, per repo you care about

- **Branch protection** (or a ruleset) on the base branch, requiring a pull request, with the app **not** in the bypass list. Without it a worker could push to `main` directly. Resonant warns at start (`main isn't protected — the session could push to it directly.`) and fails a run that did it, but the protection is what stops it.
- Require CI in that protection, so a merge can't land red code. Resonant merges only on green CI anyway, and a repo with no `pull_request` workflow can't be merged by Resonant (ask "add CI to <repo>").
- **Actions secrets.** A worker's token can push a workflow that runs on `pull_request` with the repo's secrets before anything is flagged. For a repo whose Actions secrets matter, tell Claude "no CI edits in <repo>": it adds `allow_github_changes: false` for it under `runner.repos`, so the token loses Workflows and `.github/` changes are refused at merge.

### First real run (Claude can do this on the Mini)

A small ask on a repo with CI, from iMessage: `/run <repo> add a blank line at the end of the README`. Check:

- **The worker drove its PR with the App's token.** The PR exists, is opened by `<app>[bot]`, and the transcript (`~/.resonant/runner/transcripts/R1.jsonl`) shows `gh pr create` and `gh pr checks --watch` succeeding. Those two are untested against the real `gh` with an installation token; if either fails, send the error to Claude.
- **The worktree and the checkout.** `~/code/<repo>` was cloned (or your existing checkout was used), the run worked in `~/code/.worktrees/<repo>/R1` on branch `resonant/r1-…`, and your checkout's own branch and files are unchanged. A checkout `.env` was linked into the worktree and not committed.
- **Your Claude setup loaded.** With the guard off the session runs with your `HOME`: the transcript's `init` line lists your MCP servers and skills, and there are no permission errors (`--permission-mode bypassPermissions`); `--max-turns` was accepted. (Under `thin` it has project settings only and passes `--settings '{"sandbox":{"enabled":false}}'`; no `sandbox_apply` errors.)
- **The usage-limit text.** If the subscription's limit is hit, the run goes to `waiting` and resumes by itself. If it fails instead with the limit's text, send the text to Claude (`usage_limit()` in `runners/claude.py`).
- **No token anywhere.** `grep -c '<first 6 chars of each token>' ~/.resonant/logs/resonant.jsonl ~/.resonant/runner/transcripts/R1.jsonl` and the `audit_log` query from step 12 all print `0`.
- **First fork run** (only with step 5): `/run github.com/<someone>/<public repo> fix <something small>`. The fork appears under your account, the App mints a token for it (the session pushes its branch there), Resonant asks `[K4] R1 wants to external_pr on <someone>/<repo>: …`, and only after `yes` does the upstream PR appear.

### Over iMessage

1. **Not set up (before the terminal steps).** `/runs` → `The runner isn't set up: secret runner/claude_token (or runner/anthropic_key). On the Mini: resonant secret set runner/claude_token.`, then one line per GitHub piece still missing (`No push or PRs yet: the GitHub App isn't set up, so workers commit to a local branch. On the Mini: …`). With only the Claude token set, the first line goes and the rest stay: "spawn a claude to fix the typo in the README in <repo>" (a repo checked out in `~/code`) → `On it: R1 · <repo>. … Heads up: no push yet (GitHub App not set up); the work stays on a local branch.`, and later `R1 done (…): work is on local branch resonant/r1-… in ~/code/<repo>; can't push yet: the GitHub App isn't set up.` A private repo with no checkout → `I can't work on <owner>/<repo> yet: there's no checkout at …, and cloning it needs the daemon's GitHub token (runner/github_token). …`.
2. **Spawn a worker in plain words.** "spawn a claude to fix the typo in the README in <repo>" → `On it: R1 · <repo>. Up to 45m. /runs to check, /cancel R1 to stop.` Nothing else is texted when it opens its PR: the next hourly `btw:` has `Workers:` / `R1 done: PR #41 (CI green) · <url>`. `/pulse now` sends it at once.
3. **`/run` texts the end.** `/run <repo> fix the typo in the README` → the same `On it`, then `R1 done: PR #41 (CI green) · <url> · 1 file · 4m` with `/merge R1 to merge it.` and Claude's summary.
4. **A question.** Ask for something with a real choice ("spawn a claude to add search to <repo>, ask me which backend"). You get `R1 asks: …`. Reply in plain words; you get `→ R1` and the worker carries on. With two workers waiting, `R2 <answer>` picks one, a reply about one question's content goes to it (`→ R2 (<question>)`), and an unclear one gets `For R1 (…) or R2 (…)?`. "tell R1 to also update the README" → `→ R1 (message)`.
5. **A net-new check.** A worker about to do something new asks `[K4] R1 wants to deploy on <system>: "…" (new system; yes always = don't ask before deploy in <system>). Reply yes / yes always / no`. `yes always` → `Rule added: don't ask before deploy in <system> (rule 1)`, and the next such deploy doesn't ask.
6. **Teach a rule.** "always ask before merging in trading" → `Rule added: ask before merge in trading (rule 2).` `/rules` lists the rules; `/rules forget 2` drops one. Then "merge R3" on a trading run asks `[F6] merge R3: PR #… Reply yes / no`, while "merge R1" on another repo just merges (`R1 merged: PR #41.`).
7. **A scratch run.** "spawn a claude to check what's using the disk on the Mini" (or anything with no repo) → `On it: R5 · no repo (scratch dir). …`, then in the digest `R5 done: <Claude's summary>`. No PR and no GitHub token.
8. **Several at once.** Start three runs; `/runs` lists them (up to 4 run at once; a waiting one frees its slot). Each one's questions and replies stay with it.
9. **Repos.** `/repos` lists what Resonant knows; `/repo add <owner>/<name>` registers one (`Heads up: main isn't protected.` if it isn't).
10. **Cancel and the kill switch.** `/cancel R1` → `R1 cancelled.` `/kill` during a run → `kill switch engaged, 1 run ended`; `pgrep -fl claude` on the Mini shows nothing of that run within seconds. `/resume` doesn't restart it.
11. **Restart mid-run.** `/restart resonant` while a run works: after `Back up …` the same run finishes, with one PR, not two.
12. **Work on Resonant itself.** "spawn a claude to fix the typo in the README in resonant" → `On it: R1 · resonant.`; it works in `~/code/.worktrees/resonant/R1` (never in `~/resonant`, the live daemon) and opens a PR. "spawn a claude to restart resonant and check it came back" → the worker runs `resonant restart` without asking (your ask said "restart resonant"; "restart it" or "redeploy it" work too), you get `Back up (…)`, and the run resumes and finishes. Without that in the ask the worker's `resonant restart` asks you first: `[K4] R1 wants to restart on resonant: … Reply yes / yes always / no`; `yes always` makes the next one go through. `resonant update` (pull `main`, `uv sync`, restart, as `/update`) works the same way; it deploys only what is merged.

### What to expect

- A run gets 45 minutes of session time (`runner.max_minutes`). Time waiting for your answer doesn't count. An unanswered question times out after 4 hours (`runner.ask_timeout_minutes`), and the worker uses its judgment or stops. The hourly digest repeats unanswered questions.
- Worktrees and run dirs (`~/resonant-runs/R1`) are deleted on merge, on `/cancel`, or 7 days after the run ends. Your checkouts in `~/code` are never deleted, and your own branches are never moved.
- Workers are trusted like you at the keyboard: they can read your `.env` files and the disk, use the network and Docker, change your checkouts' `.git`, and with the guard off (the default) also reach Resonant's own state and the Keychain. They follow the trust rules and ask before anything net new because they are told to; under `thin` the guard also protects Resonant.
- A worker restarts or deploys Resonant only with `resonant restart`/`update`, never `launchctl` by hand (its prompt says so): that way you get `Back up`, and its run resumes without spending one of its two crash attempts.

- **Verify:** `scripts/bootstrap.sh --check` and `resonant sandbox check`.
- **Expected:** exit 0; `runner sandbox  PASS`, `runs table  PASS`, `runner github app  PASS` and the runner secret rows `PASS` once steps 2–4 are done.
- **Rollback:** `/kill` stops every run at once. To put the sandbox back, set `runner: {guard: thin}` in `~/.resonant/config.yaml` and restart (then a token is required, and workers can't work on Resonant's own repo). `resonant secret rm runner/claude_token` keeps new runs from starting; `resonant secret rm runner/github_app_key` keeps new runs from pushing (they commit locally). Revoke `runner/github_token` on github.com and uninstall the App (Settings → Applications) to cut GitHub access.

## 15. Phase 4: the remote dashboard and the dead-man switch

**The local dashboard needs nothing.** On the Mini, open `http://127.0.0.1:7777/`: the daemon serves it with the full local view (runs, asks, approvals, pulse, rules, repos). It is read-only; every action stays on iMessage. This step makes a copy of that view reachable from any browser and adds the alert for when the Mini goes quiet ([`dashboard-plan.md`](dashboard-plan.md)).

How it fits together: every minute the daemon pushes the `remote` tier of the snapshot to a Supabase project: the same data as the local page, texts included, minus the Remote Control links and approval codes (PER-276; secrets are scrubbed from every text, and the database refuses anything secret-shaped). Only you can read it there: password and TOTP, enforced by the database. Nothing connects into the Mini. A small app on Fly serves the dashboard against Supabase (you sign in with password and TOTP) and runs the dead-man checker: no snapshot for 5 minutes, or a health row `failing`, sends a push to your phone through ntfy, and another when it recovers. A power cut, a crash loop, a reboot waiting at the FileVault login or a frozen process all stop the snapshots, so this replaces the old `health.healthchecks_url` ping (which still works if you set it, but isn't needed).

Three credentials, and where each lives:

| What | Where | Who sees it |
|---|---|---|
| The **anon (publishable) key** and the project URL | `relay:` in `~/.resonant/config.yaml` and Fly secrets | public by design: the deployed dashboard ships it, and on its own it can read and write nothing |
| The **ingest token** (the daemon's write credential) | Keychain `relay/supabase_key` on the Mini | only its SHA-256 goes to Supabase |
| The **status token** (the checker's read credential) | Fly secret `RELAY_STATUS_TOKEN` | only its SHA-256 goes to Supabase |

Never use the `service_role` key or the JWT secret anywhere outside Supabase. Each token is made in a shell variable and piped to where it lives, so it never lands in shell history, a command line or on screen. The hashes the commands print aren't secret: paste them where step 6 says.

### Supabase (any browser)

1. **Create the project** at supabase.com (any name and region; the free plan is enough). Then, under **Authentication**:
   - **Sign In / Providers:** turn **Allow new users to sign up** off. Leave Email on.
   - **Multi-Factor:** **TOTP** enabled (the default).
   - **Users → Add user → Create new user:** your email and a strong password, **Auto Confirm User** ticked. This is the only user there will ever be.
   - Optional, if your plan has it: **Sessions** → a time-box or inactivity timeout (plan D5's short sessions).

   From **Project Settings → API Keys**, note the **project URL** (`https://<ref>.supabase.co`) and the **publishable key** (`sb_publishable_…`; the legacy `anon` JWT also works). Not secrets.
2. **Apply the migrations,** in order. **SQL Editor → New query**, paste all of [`supabase/migrations/20261016000000_relay.sql`](../supabase/migrations/20261016000000_relay.sql), **Run**; then the same with [`20261021000000_relay_refuse_claude_brain.sql`](../supabase/migrations/20261021000000_relay_refuse_claude_brain.sql) (PER-263), then [`20261102000000_relay_full_snapshot.sql`](../supabase/migrations/20261102000000_relay_full_snapshot.sql) (PER-276: the full snapshot, `snapshot_latest`, a 256 KiB cap, a slim history, the secret check), then [`20261105000000_relay_panel_days.sql`](../supabase/migrations/20261105000000_relay_panel_days.sql) (PER-286: panel history days), then [`20261120000000_relay_instances.sql`](../supabase/migrations/20261120000000_relay_instances.sql) (PER-304: the relay keyed by instance, one ingest token per instance), then [`20261123000000_relay_secret_expiry.sql`](../supabase/migrations/20261123000000_relay_secret_expiry.sql) (PER-315: credential expiries on `relay_status`), then [`20261219000000_relay_heartbeat.sql`](../supabase/migrations/20261219000000_relay_heartbeat.sql) (PER-373: the daemon's light heartbeat between full snapshots). (Or with the Supabase CLI from the repo: `supabase link --project-ref <ref> && supabase db push`.) **Table Editor** now shows `snapshots` and `snapshot_latest`, empty. On a project already live, a later migration is applied the same way, on its own; it never touches the stored rows or the tokens. **Order for PER-276 on a live project: apply `20261102000000_relay_full_snapshot.sql` first** (an old daemon keeps pushing the old shape, which the new function still accepts, and the old page keeps working), **then** `resonant relay deploy` (step 8: the new page reads `snapshot_latest` and renders an old push with a banner), **then** update the Mini and restart the daemon (schema-2 pushes with text). A new daemon against the old function gets a 400, shows the `relay` row `failing` and Fly alerts, so don't restart the daemon first. **Order for PER-304 (instances) on a live project:** (1) apply `20261120000000_relay_instances.sql`: the default instance's token hash moves to `relay_private.ingest_tokens` as `resonant` and every stored row becomes `resonant`'s, so the old daemon (no `p_instance`) and the old page (one `snapshot_latest` row) keep working; (2) `resonant relay deploy` the page and checker that know instances (PER-305, PER-306); (3) update and restart both daemons (each sends its `p_instance`; a new daemon against an unmigrated project gets `HTTP 404: relay_ingest not found`, so never before step 1); (4) add the second instance's token (here `team`): make it as in step 4 below but with `resonant --instance team secret set relay/supabase_key`, then `insert into relay_private.ingest_tokens (instance, token_sha256) values ('team', decode('<team ingest hash>', 'hex'));` in the SQL editor ([`supabase/README.md`](../supabase/README.md)). Don't add the second instance's token before step 2: the page from before PER-306 expects one `snapshot_latest` row. (5) For the local page's switcher (PER-306), add `instances: [{name: team, url: http://127.0.0.1:7778}]` to the default instance's `~/.resonant/config.yaml` and restart it; `127.0.0.1:7777` then shows `Resonant · Team` in the header, the team instance's data coming through the default instance's API over loopback. **Order for PER-315 (credential expiries) on a live project:** (1) apply `20261123000000_relay_secret_expiry.sql` (it replaces `relay_ingest` and `relay_status` with the same checks; an old daemon's push keeps working and its row reads as `secrets: []`, and the top-level `taken_at`/`health` an old checker reads are unchanged); (2) `resonant relay deploy` (the checker that parses `instances[].secrets` and the page with the Credentials card; an old snapshot just shows no card); (3) restart both daemons (`launchctl kickstart -k gui/$(id -u)/com.resonant.daemon` and `…/com.resonant.team.daemon`) so their snapshots carry `secrets`. Check: the System status column shows a Credentials card with each instance's soonest expiries (none until an expiry is known: `resonant secret list`).
3. **Enroll TOTP**, from a machine with Node and a checkout of the repo (your laptop is fine; the Mini doesn't need Node):

   ```sh
   cd dashboard && npm ci && cd ..
   node supabase/enroll_mfa.mjs --url https://<ref>.supabase.co --anon-key <publishable key> --email <you>
   ```

   It asks the password (hidden), shows a QR code (or the `otpauth://` URI), and asks a code from your authenticator app. It prints `Owner user id, for relay_private.config.owner_id: <uuid>`: keep it for step 6, then clear the terminal's scrollback (it showed the TOTP secret). The dashboard itself can't enroll a factor, on purpose: a stolen password can't add its own.

### The Mini's terminal

4. **The ingest token.** One block, pasted as is:

   ```sh
   T=$(openssl rand -hex 32)
   printf %s "$T" | shasum -a 256 | cut -d' ' -f1     # the ingest hash: keep it for step 6
   printf '%s\n' "$T" | resonant secret set relay/supabase_key
   unset T
   ```

   `resonant secret check relay/supabase_key` → `relay/supabase_key: ok (no prompt)` (the value is never shown).
5. **The Fly app, the status token and the alert topic.** Install the CLI and log in (`fly auth signup` the first time). The login is for creating the app and setting its secrets; deploys use the deploy token of step 8, so it may lapse after that:

   ```sh
   brew install flyctl
   fly auth login
   ```

   Pick an app name (global on Fly; it becomes `https://<name>.fly.dev`), then from the repo root:

   ```sh
   cd ~/resonant
   APP=resonant-relay-<something>
   fly apps create "$APP"
   S=$(openssl rand -hex 32)
   printf %s "$S" | shasum -a 256 | cut -d' ' -f1     # the status hash: keep it for step 6
   TOPIC=resonant-$(openssl rand -hex 16)
   echo "ntfy topic: $TOPIC"                         # type it into the phone in step 9
   {
     echo "SUPABASE_URL=https://<ref>.supabase.co"
     echo "SUPABASE_ANON_KEY=<publishable key>"
     echo "RELAY_STATUS_TOKEN=$S"
     echo "NTFY_TOPIC=$TOPIC"
   } | fly secrets import --app "$APP" --stage
   unset S TOPIC
   fly secrets list --app "$APP"                     # names and digests only
   ```

   `fly apps create` (rather than `fly launch`) leaves `relay/fly.toml` untouched, so the Mini's checkout stays clean for `/update`; every later command names the app with `--app`, so in a new terminal set `APP=…` again first. The ntfy topic is the only thing between your alerts and anyone else: anyone who knows it can read and post to it, so keep it long and random and don't reuse it. Optional extras on the same pipe: `WEBHOOK_URL=https://…` (a JSON POST per alert, alongside or instead of ntfy), `NTFY_URL` and `NTFY_TOKEN` for your own or a protected ntfy server.

### Back in the SQL editor

6. **Tie it together** (paste the user id from step 3 and the two hashes from steps 4 and 5):

   ```sql
   update relay_private.config set
     owner_id            = '<user id>',
     status_token_sha256 = decode('<status hash>', 'hex');
   insert into relay_private.ingest_tokens (instance, token_sha256)
     values ('resonant', decode('<ingest hash>', 'hex'));
   select owner_id, octet_length(status_token_sha256) from relay_private.config;
   select instance, octet_length(token_sha256) from relay_private.ingest_tokens;
   ```

   Expected: your user id and `32`; then `resonant` and `32`. (PER-304: one ingest token per instance, `resonant` for the default instance; a second instance such as `team` adds its own row, see [`supabase/README.md`](../supabase/README.md).) To rotate a token later, make a new one the same way (Keychain or `fly secrets import --app "$APP"`) and update its hash here (`update relay_private.ingest_tokens set token_sha256 = decode('<new hash>', 'hex') where instance = 'resonant';` for the ingest token); until both sides match, that side fails (the `relay` health row goes `failing`, or Fly sends a `read_error` alert).

### Turn the relay on

7. **Tell Claude the project URL and the publishable key** (not secret). Claude adds them to `~/.resonant/config.yaml` and restarts the daemon:

   ```yaml
   relay:
     enabled: true
     supabase_url: https://<ref>.supabase.co
     anon_key: sb_publishable_…
   ```

   Within a minute, `scripts/bootstrap.sh --check` shows `status relay enabled  PASS`, `relay secret relay/supabase_key  PASS  present (value not read)`, `relay pushing  PASS  ok since …` and `dead-man switch  PASS  relay on: …`, and **Table Editor → snapshots** gains a (slim) row a minute (it keeps 7 days) while `snapshot_latest` holds the newest snapshot, whole. `relay pushing  FAIL  failing: HTTP 403: credentials rejected …` means the ingest hash doesn't match the Keychain item (step 4 or 6); `HTTP 404: relay_ingest not found …`, the migration isn't applied.
8. **Deploy the relay** with a deploy token, so later deploys need no `fly auth login` (PER-316). Once, make a deploy token scoped to the app and store it in the default instance's Keychain (the value goes on the hidden prompt, never the command line), and name the app in `~/.resonant/config.yaml`:

   ```sh
   fly tokens create deploy -a "$APP" --expiry 8760h          # prints the token: copy it
   resonant secret set relay/fly_deploy_token --expires-in 365d   # paste it at the prompt
   ```

   ```yaml
   relay:
     fly_app: <your-fly-app>           # your $APP; relay.fly_path if fly isn't on PATH or /opt/homebrew/bin
   ```

   Then deploy (it runs from `ops.repo_path`, `~/resonant`, the build context, because the image copies `dashboard/dist`; `--repo` picks another checkout):

   ```sh
   resonant relay deploy --dry-run    # the command it will run; reads no token
   resonant relay deploy              # fly deploy … --ha=false . with FLY_API_TOKEN in its env only, then fly status
   fly scale count 1 --app "$APP" --yes   # first deploy only
   ```

   It streams fly's output, returns fly's exit code, prints the machine count (and warns when it isn't 1) and audits `relay.deploy`. It refuses on any other instance (`--instance <name>`): the relay is shared and its deploy token is the default instance's. `Fly rejected the token: renew with …` means the token expired or was revoked: make a new one and `resonant secret set` it again. `fly auth login` (step 5) is still what creates the app and sets its secrets; the deploy itself is `fly deploy --app "$APP" --config relay/fly.toml --dockerfile relay/Dockerfile --ha=false .` from the repo root if you ever need it by hand.

   Exactly one machine: the checker keeps its alert state in memory, so two would alert twice. `fly logs --app "$APP"` shows each failed check and every alert sent, never a secret.

### Your phone and the browser

9. **Alerts.** Install the **ntfy** app (App Store or Play Store), **Subscribe to topic**, enter the topic from step 5 (server `ntfy.sh`, the default), and allow notifications. Then clear the Mini's terminal scrollback (**Cmd-K** in Terminal; `clear` alone keeps it).
10. **The remote dashboard.** Open `https://<app>.fly.dev/` on your phone or any browser, sign in with the email, password and a TOTP code. You see the same page as on the Mini (health, runs, tasks, approvals, questions, pulse, extensions, rules and repos, texts included), with "last seen" under a minute; tap any row for its detail. Only the Remote Control links and approval codes stay on the Mini (the code is in the iMessage prompt). Nobody else can sign in (sign-ups are off), and a signed-in session without TOTP reads nothing.
11. **The freeze test** (with Claude watching, if you like). It freezes the whole daemon, watchdog included, which is exactly what the dead-man switch is for:

    ```sh
    pgrep -f 'resonant daemon run$'                  # exactly one pid: the daemon
    kill -STOP $(pgrep -f 'resonant daemon run$')
    ```

    Expected: after about 3 minutes the remote dashboard shows the red **No fresh data for …** banner ("The Mini has stopped sending snapshots"), and about 4–6 minutes after the freeze (5 minutes from the last snapshot, plus up to one check period) your phone gets **Resonant: no snapshots** / `Snapshots stopped: none for …`. Exactly one alert, however long you wait. Then:

    ```sh
    kill -CONT $(pgrep -f 'resonant daemon run$')
    ```

    Expected: within a couple of minutes **Resonant: snapshots back**, and the banner clears. The daemon's watchdog may notice the frozen minutes and exit on resume; launchd restarts it, and `resonant status` shows `daemon  up`. Either way, one recovery alert.

### A second instance on the relay (PER-305)

12. **Watch the second instance from Fly.** After it pushes (its ingest token is in `relay_private.ingest_tokens` and `resonant --instance team status` shows the relay `ok`), have a Slack Incoming Webhook for its pulse channel (for example `#team-pulse`) ready and set it on stdin, so it stays out of history: `{ printf 'SLACK_WEBHOOK_TEAM='; pbpaste; } | fly secrets import --app "$APP"` (it must be `https://hooks.slack.com/...`). Then name the instances to watch, also as Fly secrets (they are deployment-specific, so not in the public `relay/fly.toml`): `fly secrets set RELAY_INSTANCES=resonant,team RELAY_NOTIFY_TEAM=ntfy,slack --app "$APP"` (`RELAY_NOTIFY_TEAM` is optional; see [`relay/README.md`](../relay/README.md)). `fly logs` shows `instances: resonant, team, alerts: resonant -> ntfy; team -> ntfy, slack:team`. Without the webhook the instance is still watched on ntfy; listing `slack` without it refuses to start.
13. **The second instance's freeze test.** `kill -STOP <team daemon pid>` (`launchctl list | grep com.resonant.team.daemon` shows it). Within about 5 minutes (`STALE_AFTER` plus one `CHECK_EVERY`): one ntfy alert **Team: no snapshots** and one `#team-pulse` post `🔴 Team: no snapshot for …`, and nothing for the default instance. Then `kill -CONT <pid>`: within one check, **Team: snapshots back** on ntfy and `✅ Team: back (snapshot …s old)` in Slack.

- **Verify:** `scripts/bootstrap.sh --check`, `fly status --app "$APP"`, and the freeze test above (and the second instance's, once it runs).
- **Expected:** the relay rows and `dead-man switch` `PASS` (all advisory); one Fly machine; one alert on the freeze and one on recovery; the remote dashboard behind password + TOTP.
- **Rollback:** stop the checker first, or it alerts that snapshots stopped: `fly scale count 0 --app "$APP" --yes` (or `fly apps destroy "$APP"`). Then tell Claude to set `relay.enabled: false`, and `resonant secret rm relay/supabase_key`. Deleting the instance's row from `relay_private.ingest_tokens` (step 6) refuses its pushes at once. The local dashboard keeps working throughout.

## Done

`scripts/bootstrap.sh --check` exits 0 with every required step `PASS`, and you have texted Resonant and got a reply.
