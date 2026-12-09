# Resonant

Resonant is an always-on agent harness that runs as a daemon on a Mac you leave on. You talk to it where you already talk (iMessage, Slack), and it answers, does small jobs itself and hands real work to Claude Code workers. A local model routes simple requests; hard reasoning and coding go to Claude. Every side effect of Resonant's own tools passes an approval gate, and Claude workers act on standing trust and ask first for anything net new. Product-specific behaviour lives in **extensions**: separate repos that plug in through a `resonant.yaml` manifest.

## Instances and channels

A Mac runs one or more **instances** of Resonant. Each instance is its own daemon with its own:

- **channels**: where events come in and replies go out: iMessage, Slack, webhooks and schedules;
- **principals**: who may talk to it and who may approve what (`principals.yaml`);
- **extensions, jobs and Claude workers**: the tools it has and the work it runs;
- **home, Keychain service and port**: `~/.resonant` for the default instance, `~/.resonant-<name>` for the others;
- **relay identity**: its own row in the remote dashboard.

All instances share one checkout and one core; they differ only by config and extensions. See [Instances](docs/interfaces.md#instances-resonantinstance-per-297) and [Channel](docs/interfaces.md#channel-resonantgatewaychannel) in the interface contracts.

## What it does

- **Channels**: iMessage and Slack (threads, rooms, channel watchers), plus webhooks and scheduled jobs. [Architecture](docs/architecture.md)
- **Approval gate**: every tool has an effect tier (`read | write | pay`) from its registration; writes ask with a code you reply to, trust rules you teach over chat, and a kill switch. [Interfaces: Gate](docs/interfaces.md#gate-resonantgate)
- **Claude workers**: "spawn a claude to fix the flaky login test in acme" starts a Claude Code worker in a git worktree of your real checkout; its questions and PRs come back to the chat. [Employee mode](docs/employee-plan.md)
- **Extensions**: tools, jobs, panels, events and MCP servers from a `resonant.yaml` manifest, installed with `resonant ext add`. [Writing an extension](docs/extensions.md)
- **Jobs and the briefing**: cron jobs, a daily briefing, backups and pruning. [Interfaces: Scheduler](docs/interfaces.md#scheduler-and-job-runner-resonantextensionsscheduler-resonantrunnersjob)
- **Pulse**: extensions report items; urgent ones arrive at once, the rest in an hourly digest and the morning briefing, each told once. [Pulse](docs/pulse-plan.md)
- **Dashboard and relay**: a read-only dashboard on the Mac at `http://127.0.0.1:7777/`, and a status-only remote copy through a push-only relay (Supabase and a small Fly app) with a dead-man switch. [Dashboard](dashboard/README.md), [relay](relay/README.md), [Supabase](supabase/README.md)

What it can't do yet is in [`docs/limits.md`](docs/limits.md).

**Architecture:** open [`docs/architecture.html`](docs/architecture.html) for an interactive diagram, or read [`docs/architecture.md`](docs/architecture.md). The frozen contracts are in [`docs/interfaces.md`](docs/interfaces.md).

## Quick start (fresh Mac)
```sh
git clone https://github.com/justinhe16/resonant && cd resonant
scripts/bootstrap.sh          # deps, venv, ~/.resonant, LaunchAgents, local model, then manual steps
resonant status               # or: .venv/bin/resonant status
```

Then work through the **[go-live checklist](docs/go-live.md)** to get from a running daemon to texting Resonant over iMessage. `scripts/bootstrap.sh --check` verifies it without changing anything.

## Running more than one instance

Two example setups, which can run side by side on the same Mac:

- **A personal assistant over iMessage.** The default instance (`resonant`, home `~/.resonant`, API port 7777). Start from [`config/resonant.example.yaml`](config/resonant.example.yaml) and [`config/principals.example.yaml`](config/principals.example.yaml), then follow the [go-live checklist](docs/go-live.md). It owns the shared pieces: the local model, keep-awake and code updates.
- **A team coworker in Slack.** A second instance, here named `team` (home `~/.resonant-team`, Keychain service `resonant-team`, API port 7778, workers in `~/team/code`). Start from [`config/team.example.yaml`](config/team.example.yaml) and its worker and brain rules in [`config/team/`](config/team/), set the Slack tokens with `resonant --instance team secret set slack/bot_token` (and `slack/app_token`), install its daemon with `resonant --instance team daemon install`, and add its relay token as in [`supabase/README.md`](supabase/README.md). The go-live checklist's [Add a second instance](docs/go-live.md#add-a-second-instance) section has every step.

Any command takes `--instance <name>` (or `RESONANT_INSTANCE=<name>`); without it, it targets the default instance.

## Principles
- The model never sees secrets. The executor injects them from the macOS Keychain at runtime. Claude workers get their keys from the repo's `.env`, like you would; from Resonant they get only a per-run GitHub App token and the Claude token, never its Keychain.
- A tool's effect tier (`read | write | pay`) comes from its registration, never from the model.
- Code computes numbers. The LLM narrates.
- All state is persisted in SQLite. Tasks are idempotent and resume after a crash.
- Every action is in the audit log.
- There are no public ports. The dashboard and API are loopback only. Remote status goes through a push-only, read-only status relay (the Mac pushes to Supabase; nothing connects in), never by exposing the API.
- Core stays generic. Anything only one use case needs belongs in that extension; instances differ only by config.

## Layout
| Path | What |
|---|---|
| `packages/resonant` | Daemon, CLI, store, gate, and the rest of core |
| `packages/resonant-sdk` | The only package extensions depend on: manifest schema, tools, events |
| `extensions/example` | A minimal example extension (`resonant.yaml`) |
| `extensions/github` | GitHub PRs and CI: read tools, a CI watch, the morning summary, two approved writes |
| `extensions/linear` | Linear through its hosted MCP server |
| `dashboard/` | The read-only dashboard (Vite + React); the committed build in `dashboard/dist` is what the daemon serves |
| `relay/` | The Fly app: the remote dashboard and the dead-man checker |
| `supabase/` | The status relay's database migrations and the owner's TOTP enrollment script |
| `config/*.example.yaml` | Example config: the personal instance, principals, and a team instance. Copy to `~/.resonant/` (or `~/.resonant-<name>/`) |
| `scripts/bootstrap.sh` | Takes a fresh Mac to a running daemon |
| `evals/*.example.jsonl` | Synthetic eval sets. Real sets live in `~/.resonant/evals/` |
| `docs/` | Architecture, interface contracts, the [go-live checklist](docs/go-live.md), and historical design docs (`*-plan.md`) |

## Development
```sh
uv sync
uv run pre-commit install
uv run pytest -n auto && uv run ruff check && uv run pyright   # -n auto: in parallel (pytest-xdist)
```

## License
Apache-2.0
