// Mirrors the snapshot contract (built by resonant/dashboard/snapshot.py, schema in
// docs/snapshot.schema.json), schema 2.
//
// Both tiers carry the same fields, with free text redacted and clipped. Three fields exist only
// in the `local` tier: `remote_url` (the Remote Control link), an approval's `code` (the
// second factor the owner types) and a panel's `local_url`. The UI just doesn't show them when they are absent.
//
// Text written by a worker, an extension or a web page is listed by field name in the
// `outside` array of the row that holds it; the UI renders it as plain text with a badge.
// Schema 1 (briefs, no texts on the remote tier) is in `lib/legacy.ts` and is mapped onto
// these types by `normalize`.

/** ISO 8601 timestamp, e.g. "2026-10-16T09:30:00+00:00". */
export type Timestamp = string;

export type Tier = "local" | "remote";

export type HealthState = "ok" | "degraded" | "failing" | "unknown";

export type Urgency = "urgent" | "normal" | "low";

/** Counts keyed by state, e.g. {running: 2, waiting: 1}. */
export type ByState = Record<string, number>;

/** What the pusher shrank to fit the relay: nothing, history, panels, lists, detail, or every item. */
export type Trimmed = "none" | "history" | "panels" | "lists" | "detail" | "items";

/** How many rows of each list a snapshot keeps (the UI quotes these). */
export interface Limits {
  runs: number;
  run_detail: number;
  tasks: number;
  task_detail: number;
  approvals_recent: number;
  approvals_pending: number;
  questions: number;
  pulse: number;
  brain_tools: number;
}

export interface HealthRow {
  name: string;
  state: HealthState;
  since: Timestamp | null;
  reason: string | null;
  outside: string[];
}

export interface Slots {
  used: number;
  max: number;
}

/** One audit event; run events have no `run.` prefix (start, side_effect, ready, merged, failed). */
export interface Event {
  at: Timestamp;
  event: string;
}

export type TaskStatus = "queued" | "running" | "waiting" | "done" | "failed" | "cancelled";

export interface TaskItem {
  id: string;
  kind: string;
  runner: string;
  extension: string | null;
  status: TaskStatus;
  wait_reason: string | null;
  wake_at: Timestamp | null;
  attempts: number;
  step_no: number;
  created_at: Timestamp;
  updated_at: Timestamp;
  label: string | null;
  /** PER-279: a short human title stored at creation ("Look up net worth"); `title` is in
   * `outside` when its words came from outside text. Absent from a daemon before it. */
  title?: string | null;
  error: string | null;
  run_code: string | null;
  /** only the first `limits.task_detail` tasks carry history */
  history: Event[];
  approval_ids: string[];
  outside: string[];
}

export interface Tasks {
  by_state: ByState;
  items: TaskItem[];
}

/** side effects a run's commands showed (push, merge, release, repo, deploy, publish, http, self, message, mcp, github) */
export type EffectKind = string;

export interface RunEffect {
  kind: EffectKind;
  what: string;
  /** a base push, a publish or a delete */
  high: boolean;
}

export interface RunItem {
  code: string;
  state: string;
  waiting_reason: string | null;
  started_at: Timestamp | null;
  ended_at: Timestamp | null;
  /** how many side effects were detected in its commands */
  detected: number;
  /** "" for a run with no repo (it works in a scratch folder) */
  repo: string;
  ask: string;
  branch: string | null;
  base_branch: string | null;
  head_sha: string | null;
  pr_url: string | null;
  pr_number: number | null;
  /** owner/name of the repo on GitHub; null for scratch runs */
  github_repo: string | null;
  created_at: Timestamp;
  /** local tier only: the running session's Remote Control link */
  remote_url?: string;
  task_id: string | null;
  /** where the run is: prepare, session, harvest, publish or reply */
  step: string;
  attempts: number;
  sessions: number;
  exit_code: number | null;
  cost_usd: number;
  tokens_in: number;
  tokens_out: number;
  session_seconds: number;
  wait_seconds: number;
  files_changed: number;
  flagged_paths: string[];
  summary: string | null;
  failure: string | null;
  last_note: string | null;
  /** what the worker said it did (newest last) */
  did: string[];
  effects: RunEffect[];
  merged: string[];
  merged_by: "resonant" | "run" | null;
  /** oldest first */
  history: Event[];
  approval_ids: string[];
  question_ids: number[];
  /** Linear ids found in the ask and branch, as plain text (no workspace is known) */
  linear_ids: string[];
  /** false for runs past `limits.run_detail`: their texts and history are left out */
  detail: boolean;
  outside: string[];
  /** PER-306: who asked when it isn't the owner (a member or approver on Team) */
  requested_by?: string | null;
}

export interface DetectedEffects {
  by_kind: Record<string, number>;
  high: number;
}

export interface Runs {
  by_state: ByState;
  detected: DetectedEffects;
  items: RunItem[];
}

export interface ApprovalChange {
  summary: string;
  level: string;
}

export type ApprovalStatus = "pending" | "approved" | "rejected" | "expired";

/** What one answer decides: a lone approval, or a batch as one row with its members. */
export interface ApprovalItem {
  /** the first member's approval id */
  id: string;
  member_ids: string[];
  /** local tier only: the code the owner types; never in the relay */
  code?: string;
  summary: string;
  level: string;
  effect: "read" | "write" | "pay";
  needs_code: boolean;
  tool: string;
  extension: string | null;
  status: ApprovalStatus;
  asked_at: Timestamp;
  expires_at: Timestamp | null;
  decided_at: Timestamp | null;
  decided_by: string | null;
  task_id: string | null;
  run_code: string | null;
  changes: ApprovalChange[] | null;
  outside: string[];
  /** PER-306: whose task asked when it isn't the owner (`decided_by` resolved it) */
  requested_by?: string | null;
}

export interface Approvals {
  open: number;
  /** pending */
  items: ApprovalItem[];
  /** decided in the last 7 days, newest first */
  recent: ApprovalItem[];
}

export interface QuestionItem {
  id: number;
  run_code: string;
  kind: string;
  text: string;
  options: string[];
  urgent: boolean;
  asked_at: Timestamp;
  outside: string[];
}

export interface Questions {
  open: number;
  items: QuestionItem[];
}

export interface PulseItem {
  /** "core" or the extension that reported it; (source, key) is unique */
  source: string;
  key: string;
  title: string;
  urgency: Urgency;
  /** new: the owner hasn't heard this version yet */
  state: "new" | "told";
  updated_at: Timestamp;
  expires_at: Timestamp;
  told_at: Timestamp | null;
  run_code: string | null;
  outside: string[];
}

export interface Pulse {
  open: number;
  /** items whose latest version the owner hasn't heard (muted sources included) */
  untold: number;
  items: PulseItem[];
}

export interface Job {
  id: string;
  schedule: string | null;
  tz: string | null;
  effect: string | null;
  level: string | null;
  next_due: Timestamp | null;
  last_run_at: Timestamp | null;
  last_outcome: string | null;
  fail_streak: number;
}

export interface ExtTool {
  name: string;
  via: "cli" | "mcp";
  server: string | null;
  effect: string;
  level: string;
  description: string | null;
}

export interface McpServer {
  id: string;
  transport: "stdio" | "http";
  /** the URL's host only */
  host: string | null;
}

// --- extension panels (PER-280) ---------------------------------------------------------------
// An extension prints a declarative panel; core validates and normalizes it and the page draws
// it. Times in series `x` and table `time` cells are unix seconds.

export type PanelTone = "ok" | "warn" | "bad";
export type PillTone = PanelTone | "neutral";
export type PanelFormat = "number" | "integer" | "money" | "percent" | "duration" | "bytes";

interface WidgetBase {
  id?: string | null;
  title?: string | null;
  /** table, status, kv and text: a section the reader can fold, starting open or closed */
  fold?: "open" | "closed" | null;
}

export interface StatWidget extends WidgetBase {
  type: "stat";
  label: string;
  value: number | string | null;
  unit?: string | null;
  format: PanelFormat;
  currency?: string | null;
  delta?: number | null;
  delta_format?: PanelFormat | null;
  health?: PanelTone | null;
  hint?: string | null;
}

export interface SeriesLine {
  name: string;
  values: (number | null)[];
}

export interface SeriesWidget extends WidgetBase {
  type: "series";
  kind: "line" | "area" | "bar";
  x_type: "time" | "category";
  x: (number | string)[];
  series: SeriesLine[];
  unit?: string | null;
  format: PanelFormat;
  currency?: string | null;
  stacked: boolean;
  downsampled_from?: number | null;
}

export interface TableColumn {
  key: string;
  label: string;
  type: "text" | "number" | "money" | "time" | "pill" | "link";
  align?: "left" | "right" | null;
  currency?: string | null;
  /** a dropdown over the table that keeps only the rows with one value of this column */
  filter?: boolean;
}

export interface PillCell {
  label: string;
  tone: PillTone;
}

export interface LinkCell {
  label: string;
  tool: string;
}

export type Cell = PillCell | LinkCell | string | number | null;

export interface TableWidget extends WidgetBase {
  type: "table";
  columns: TableColumn[];
  /** aligned to `columns` */
  rows: Cell[][];
  truncated: boolean;
  total_rows?: number | null;
}

export interface StatusItem {
  name: string;
  state: "up" | "down" | "warn" | "unknown";
  detail?: string | null;
  since?: Timestamp | null;
}

export interface StatusWidget extends WidgetBase {
  type: "status";
  items: StatusItem[];
  truncated: boolean;
}

export interface KvItem {
  key: string;
  value: string | number | boolean | null;
  format?: PanelFormat | null;
  unit?: string | null;
}

export interface KvWidget extends WidgetBase {
  type: "kv";
  items: KvItem[];
  truncated: boolean;
}

export interface TextWidget extends WidgetBase {
  type: "text";
  text: string;
}

/** One line of a flattened JSON value: `key` is "[3]" for array items, "" for the root. */
export interface DetailRow {
  depth: number;
  key: string;
  kind: "object" | "array" | "string" | "number" | "bool" | "null";
  value?: string | null;
}

export interface DetailsWidget extends WidgetBase {
  type: "details";
  rows: DetailRow[];
  collapsed: boolean;
  truncated: boolean;
}

export interface PriceTrade {
  side: "long" | "short";
  /** unix seconds */
  entry_t: number;
  entry_px: number;
  /** null with `exit_px` while the trade is open */
  exit_t?: number | null;
  exit_px?: number | null;
  pnl?: number | null;
  currency?: string | null;
  label?: string | null;
  why?: string | null;
}

export interface PriceMarker {
  /** unix seconds */
  t: number;
  price: number;
  kind: "up" | "down" | "dot";
  tone: PillTone;
  label?: string | null;
}

/** A price chart (PER-282), columnar and delta-coded (decode with `decodePrice`): candle `i`
 * opens at `t0 + dt[0..i]`; prices are integers in units of `q * 10^-dp`. Candles: `o` is the
 * open minus the previous close, `h` high minus open, `l` open minus low, `c` close minus open.
 * Line: only `c`, each close minus the previous. A null is a gap. */
export interface PriceWidget extends WidgetBase {
  type: "price";
  mode: "candles" | "line";
  t0: number;
  dt: number[];
  dp: number;
  q?: number;
  o?: (number | null)[] | null;
  h?: (number | null)[] | null;
  l?: (number | null)[] | null;
  c: (number | null)[];
  unit?: string | null;
  format: PanelFormat;
  currency?: string | null;
  trades: PriceTrade[];
  markers: PriceMarker[];
  aggregated_from?: number | null;
}

export type PanelWidget = StatWidget | SeriesWidget | TableWidget | StatusWidget | KvWidget | TextWidget | DetailsWidget | PriceWidget;

export interface PanelView {
  id: string;
  title: string;
  widgets: PanelWidget[];
}

export interface Panel {
  id: string;
  title: string;
  description?: string | null;
  /** the idle cron */
  schedule: string;
  active?: string | null;
  tz?: string | null;
  /** data time of the last good copy */
  updated_at: Timestamp | null;
  /** null: never run */
  last_run_at: Timestamp | null;
  ok: boolean;
  stale: boolean;
  /** the last run's error (kept while a good copy shows) */
  error?: string | null;
  fail_streak: number;
  health?: PanelTone | null;
  /** core cut something, or the views were dropped for size */
  truncated: boolean;
  bytes: number;
  /** local tier only */
  local_url?: string;
  views: PanelView[];
  outside: string[];
  /** PER-286: a panel with `history` lists its archived days (newest first) */
  history?: PanelHistory | null;
}

export interface PanelHistory {
  /** YYYY-MM-DD, newest first: the days with an archived copy */
  days: string[];
  /** local tier only: days with a copy the relay doesn't have yet */
  pending?: string[] | null;
  /** days that failed 3 times (shown on the panel; they don't degrade the extension) */
  failed?: string[];
}

/** PER-286: one archived day of a panel, as the local API or the `panel_days` row holds it. */
export interface PanelDay {
  views: PanelView[];
  health?: PanelTone | null;
  truncated?: boolean;
}

export interface Extension {
  name: string;
  status: "enabled" | "disabled" | "disabled_tampered";
  health: HealthState | string;
  muted_until: Timestamp | null;
  jobs: Job[];
  description: string | null;
  source_kind: "repo" | "path" | "other";
  commit: string | null;
  installed_at: Timestamp;
  tools: ExtTool[];
  mcp_servers: McpServer[];
  /** names only */
  secrets: string[];
  report_max: Urgency | null;
  repos: string[];
  /** PER-280, in manifest order; `normalize` makes it [] for a daemon before it */
  panels: Panel[];
}

export interface Runner {
  set_up: boolean;
  missing: string[];
  gaps: number;
}

/** One of the Claude brain's tool calls. */
export interface BrainTool {
  at: Timestamp;
  tool: string;
  /** allowed (the read list), read, gate, granted, asked, refused, denied, resonant, other */
  decision: string;
  command: string;
  cwd: string;
  status: "ok" | "error";
  write: boolean;
  outside: string[];
}

export interface ClaudeBrain {
  /** idle: no turn is running, the session is ready (the brain runs per turn); older daemons
   * said "down" for it */
  state: "up" | "idle" | "down";
  turns: number;
  /** local tier only; while Remote Control is on */
  remote_url?: string;
  /** newest first */
  tools: BrainTool[];
}

export interface BrainActivity {
  calls_today: number;
  writes_today: number;
  /** null before its first start */
  state: "up" | "idle" | "down" | null;
  turns: number;
}

export interface TrustRule {
  n: number;
  text: string;
}

export interface Repo {
  name: string;
  slug: string;
  mode: string;
  base: string;
  /** CI seen on the repo; null when not checked yet */
  ci: boolean | null;
}

/** One box of the architecture diagram (PER-277). */
export type DiagramKind = "core" | "process" | "extension" | "server" | "tool" | "job" | "repo" | "panel";

export interface DiagramNode {
  /** `core:gate`, `proc:com.resonant.daemon`, `ext:linear`, `tool:linear/linear/save_issue`, … */
  id: string;
  kind: DiagramKind;
  label: string;
  /** the node it belongs to (an extension's child, a core job's scheduler) */
  parent?: string | null;
  /** one sentence on its job */
  text: string;
  tags?: string[];
  health?: HealthState | null;
  /** its health row, for `#/health/<check>` */
  check?: string | null;
  /** a process's launchd state, an extension's status */
  state?: string | null;
  /** a core component's place in the repo */
  module?: string | null;
  last_run_at?: Timestamp | null;
  last_outcome?: string | null;
  /** the extension (`core` for a core job) whose PER-276 view it opens */
  ext?: string | null;
  job?: string | null;
  /** a panel node's panel id (PER-280) */
  panel?: string | null;
  /** its top-level box (`Diagram.groups`), on nodes without a parent; absent before PER-278 */
  group?: string | null;
}

/** One of the high-level boxes the Diagram tab starts from (PER-278). */
export interface DiagramGroup {
  id: string;
  label: string;
  text: string;
}

export interface DiagramEdge {
  source: string;
  target: string;
  label?: string | null;
}

export interface Diagram {
  nodes: DiagramNode[];
  edges: DiagramEdge[];
  /** the top-level boxes, in flow order; absent before PER-278 (the page has its own copy) */
  groups?: DiagramGroup[];
  /** false: the daemon couldn't read launchd, so process states are unknown */
  processes_scanned?: boolean;
  /** true: over the daemon's caps; some boxes were left out */
  truncated?: boolean;
}

export interface Snapshot {
  schema: 2;
  tier: Tier;
  taken_at: Timestamp;
  /** git sha, 8 chars */
  version: string;
  /** PER-297: which instance took it; absent from a daemon before it */
  instance?: Instance | null;
  started_at: Timestamp;
  last_tick: Timestamp | null;
  autonomy: "on" | "off";
  paused: boolean;
  dry_run: boolean;
  trimmed: Trimmed;
  limits: Limits;
  health: HealthRow[];
  tasks: Tasks;
  slots: Slots;
  runs: Runs;
  approvals: Approvals;
  questions: Questions;
  pulse: Pulse;
  extensions: Extension[];
  core_jobs: Job[];
  runner: Runner;
  trust_rules: TrustRule[];
  repos: Repo[];
  /** absent before the Claude brain first starts */
  claude_brain?: ClaudeBrain | null;
  brain_activity: BrainActivity;
  trust_rule_count: number;
  repo_count: number;
  /** PER-277; absent from a daemon before it */
  diagram?: Diagram | null;
  /** PER-306: registered jobs; absent when there are none */
  jobs?: RegisteredJob[];
  /** PER-306: live channel adapters beyond iMessage; absent without one */
  channels?: Channels | null;
  /** PER-315: credential expiries, soonest first (at most 16); absent when none is known */
  secrets?: SecretExpiry[];
  /** PER-391: research swarms and the allow-swarm switch; absent from a daemon before it */
  swarm?: SwarmBlock | null;
}

/** PER-391: one run of a research swarm. */
export interface SwarmMember {
  code: string;
  role: "explorer" | "lead" | "sublead" | "verifier" | "synthesis" | null;
  model: string | null;
  status: string;
  tokens: number;
}

/** PER-391: one post on a swarm's board (a member's words: outside text). */
export interface SwarmPost {
  kind: "exploring" | "building" | "result" | "critique" | "proposal" | "assumption" | "spend";
  author: string;
  body: string;
  at: string;
}

/** PER-391: one research swarm, its caps and what it has used. */
export interface SwarmItem {
  code: string;
  goal: string;
  arch: "lead" | "board" | "independent" | "tournament";
  state: "pending" | "running" | "paused" | "concluding" | "done" | "cancelled" | "failed";
  pause_reason: "switch_off" | "usage_reset" | null;
  stop_reason: string | null;
  tokens_used: number;
  max_tokens: number | null;
  usd_used: number;
  max_usd: number | null;
  active_seconds: number;
  max_seconds: number | null;
  stop_at: string | null;
  members: SwarmMember[];
  last_posts: SwarmPost[];
  outside: string[];
}

/** PER-391: the config switch, the owner's allow-swarm switch, the member slots, the swarms. */
export interface SwarmBlock {
  enabled: boolean;
  allowed: boolean;
  slots: Slots;
  swarms: SwarmItem[];
}

/** PER-315: one Keychain ref's expiry. The ref name and dates only, never a value. */
export interface SecretExpiry {
  /** `runner/claude_token` */
  ref: string;
  expires_at: Timestamp;
  /** calendar days left at `taken_at`, in the daemon's time zone; negative once past */
  days_left: number;
  /** who said so: the owner (`--expires`), a default lifetime (`assumed`) or a probe */
  source: "owner" | "assumed" | "probe";
  /** PER-314's last check of the credential, when there is one */
  probe: "ok" | "rejected" | "unknown" | null;
}

/** PER-298's registered job: cron plus a prompt, one worker run per firing (PER-306). */
export interface RegisteredJob {
  /** J3 */
  id: string;
  name: string;
  /** schedule (PER-298) or watch (PER-299) */
  kind: string;
  state: "active" | "paused";
  /** five-field cron */
  schedule: string;
  tz: string;
  /** null while paused */
  next_due: Timestamp | null;
  last_run_code: string | null;
  last_run_status: string | null;
  last_run_at: Timestamp | null;
  /** why the last firing didn't start */
  last_error: string | null;
  created_by: string;
  /** thread, dm or room:<key> */
  output: string;
  outside: string[];
}

export interface SlackStatus {
  connected: boolean;
  last_event_at: Timestamp | null;
  followed_threads: number;
}

export interface Channels {
  slack?: SlackStatus | null;
}

/** Which instance took the snapshot (PER-297). */
export interface Instance {
  name: string;
  display_name: string;
}

/** A normalized snapshot; `legacy` is set when it came from a schema 1 push (no detail). */
export type Normalized = Snapshot & { legacy?: true };

/** Runtime config read from config.json next to index.html. */
export type DashboardConfig =
  | { source: "local" }
  | { source: "supabase"; url: string; anon_key: string };
