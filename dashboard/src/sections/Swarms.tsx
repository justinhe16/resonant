import { ChevronDown, CircleAlert } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { Empty, OutsideBadge, Rows, StateBadge } from "@/components/bits";
import { Explainer } from "@/components/Explainer";
import { ListRow } from "@/components/ListRow";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader } from "@/components/ui/card";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Label } from "@/components/ui/label";
import { Progress } from "@/components/ui/progress";
import { Switch } from "@/components/ui/switch";
import {
  budgets,
  isActiveSwarm,
  switchStatus,
  swarmState,
  type SwarmWriter,
  tokens,
  untilText,
} from "@/lib/swarm";
import { absolute, short } from "@/lib/time";
import { runTone } from "@/lib/tone";
import { cn } from "@/lib/utils";
import type { SwarmBlock, SwarmItem, SwarmPost } from "@/types";

/** What the remote page (and another instance's page) says instead of a working switch. */
export const SWARM_READ_ONLY_HINT = "Change this by text (/swarm on|off) or on the Mini";

/**
 * PER-393: research swarms and the allow-swarm switch. `write` is set only on the local page of
 * the daemon serving it; without it the switch shows the state read-only with `readOnlyHint`.
 * A flip is shown ahead of the daemon only while its one request is in flight; after that the
 * daemon's answer holds until the next snapshot (asked for at once through `onChanged`).
 */
export function Swarms({
  block,
  now,
  takenAt,
  write,
  readOnlyHint = SWARM_READ_ONLY_HINT,
  onChanged,
}: {
  block: SwarmBlock;
  now: number;
  /** the snapshot's `taken_at`: a confirmed answer holds until a newer snapshot arrives */
  takenAt: string;
  write?: SwarmWriter;
  readOnlyHint?: string;
  onChanged?: () => void;
}) {
  const switchId = useId();
  const hintId = useId();
  const [pending, setPending] = useState<boolean | null>(null);
  // The newest snapshot's time when the answer arrives: a poll that landed mid-request must not
  // drop the hold early.
  const latest = useRef(takenAt);
  useEffect(() => {
    latest.current = takenAt;
  }, [takenAt]);
  const [confirmed, setConfirmed] = useState<{ value: boolean; at: string } | null>(null);
  const [error, setError] = useState<string | null>(null);

  const allowed = pending ?? (confirmed && confirmed.at === takenAt ? confirmed.value : block.allowed);
  const status = switchStatus({ ...block, allowed });
  const disabled = !block.enabled || !write;
  // Busy, not disabled, while the request is in flight: a disabled control loses keyboard focus.
  const busy = pending !== null;
  const swarms = [...block.swarms.filter(isActiveSwarm), ...block.swarms.filter((s) => !isActiveSwarm(s))];
  const active = block.swarms.filter(isActiveSwarm).length;

  const toggle = async (next: boolean) => {
    if (!write || busy) return;
    setError(null);
    setPending(next);
    try {
      const res = await write(next);
      setConfirmed({ value: res.allowed, at: latest.current });
      onChanged?.();
    } catch (e) {
      setConfirmed(null);
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setPending(null);
    }
  };

  const hint = !block.enabled
    ? "Swarms are off in the config (swarm.enabled)."
    : !write
      ? readOnlyHint
      : null;

  return (
    <Card className="[--card-spacing:--spacing(5)]" data-testid="section-swarms">
      <CardHeader className="gap-3">
        <div className="flex items-center gap-1.5">
          <h2 className="min-w-0 flex-1 truncate text-sm font-medium">
            Research swarms <span className="font-normal text-muted-foreground tabular-nums">({active} active)</span>
          </h2>
          <Badge variant={status.tone} data-testid="swarm-switch-status">
            {status.label}
          </Badge>
          <Explainer name="Research swarms" text="swarms" />
        </div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <Switch
            id={switchId}
            checked={allowed}
            disabled={disabled}
            aria-disabled={busy || undefined}
            aria-busy={busy || undefined}
            onCheckedChange={(v) => void toggle(v)}
            aria-describedby={hint || error ? hintId : undefined}
          />
          <Label htmlFor={switchId} className={cn("text-sm", disabled && "text-muted-foreground")}>
            Allow swarm research
          </Label>
          <span className="ml-auto text-xs text-muted-foreground tabular-nums" data-testid="swarm-slots">
            swarm slots {block.slots.used} / {block.slots.max}
          </span>
        </div>
        {(hint || error) && (
          <div id={hintId} className="space-y-1">
            {error && (
              <p role="alert" className="flex items-start gap-1.5 text-xs text-bad" data-testid="swarm-switch-error">
                <CircleAlert className="mt-px size-3.5 shrink-0" aria-hidden />
                <span className="break-words">{error}</span>
              </p>
            )}
            {hint && (
              <p className="text-xs text-muted-foreground" data-testid="swarm-switch-hint">
                {hint}
              </p>
            )}
          </div>
        )}
      </CardHeader>
      <CardContent>
        {swarms.length === 0 ? (
          <Empty>No swarms. Text /swarm &lt;goal&gt; to start one.</Empty>
        ) : (
          <ul className="space-y-3">
            {swarms.map((s) => (
              <SwarmCard key={s.code} swarm={s} now={now} />
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}

function SwarmCard({ swarm: s, now }: { swarm: SwarmItem; now: number }) {
  const state = swarmState(s);
  const bars = budgets(s);
  const until = untilText(s.stop_at);
  return (
    <li className="space-y-3 rounded-lg border p-3" data-testid="swarm-card" aria-label={`Swarm ${s.code}`}>
      <div className="flex flex-wrap items-center gap-1.5">
        <h3 className="font-mono text-xs font-semibold tabular-nums">{s.code}</h3>
        <Badge variant="neutral">{s.arch}</Badge>
        <span data-testid="swarm-state">
          <StateBadge tone={state.tone}>{state.label}</StateBadge>
        </span>
        {until && <span className="ml-auto text-xs text-muted-foreground tabular-nums">{until}</span>}
      </div>
      <p className="line-clamp-2 text-sm break-words" title={s.goal} data-testid="swarm-goal">
        {s.goal}
        {s.outside.includes("goal") && <OutsideBadge />}
      </p>
      {bars.length > 0 && (
        <div className="space-y-2" data-testid="swarm-budgets">
          {bars.map((b) => (
            <div key={b.key}>
              <div className="flex items-baseline justify-between gap-2 text-xs">
                <span className="text-muted-foreground">{b.label}</span>
                <span className="tabular-nums">{b.text}</span>
              </div>
              <Progress
                value={b.pct}
                aria-label={`${s.code} ${b.label.toLowerCase()} used`}
                getValueLabel={() => b.text}
                className="mt-1 h-1"
                indicatorClassName={cn(b.pct >= 100 ? "bg-warn" : "bg-info")}
              />
            </div>
          ))}
        </div>
      )}
      {s.members.length > 0 && (
        <Rows>
          {s.members.map((m) => (
            <ListRow
              key={m.code}
              to={{ kind: "run", code: m.code }}
              refText={m.code}
              title={[m.role ?? "member", m.model].filter(Boolean).join(" · ")}
              pill={{ tone: runTone(m.status), label: m.status.replace(/_/g, " ") }}
              extra={
                <span className="shrink-0 text-xs text-muted-foreground tabular-nums" title={`${m.tokens.toLocaleString("en-US")} tokens`}>
                  {tokens(m.tokens)}
                </span>
              }
              now={now}
              testId="swarm-member"
            />
          ))}
        </Rows>
      )}
      {s.last_posts.length > 0 && <Board code={s.code} posts={s.last_posts} outside={s.outside.includes("last_posts")} now={now} />}
    </li>
  );
}

/** The board's last posts, closed by default. One "outside" badge for them all, so a phone
 * still has room for the posts' words. */
function Board({ code, posts, outside, now }: { code: string; posts: SwarmPost[]; outside: boolean; now: number }) {
  const [open, setOpen] = useState(false);
  return (
    <Collapsible open={open} onOpenChange={setOpen}>
      <div className="flex items-center">
      <CollapsibleTrigger
        className="group/board -mx-1 flex items-center gap-1.5 rounded-md px-1 py-0.5 text-xs font-medium text-muted-foreground outline-none hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50"
        aria-label={`${code} board, last ${posts.length} posts`}
      >
        Board <span className="tabular-nums">({posts.length})</span>
        <ChevronDown className="size-3.5 transition-transform group-data-open/board:rotate-180" aria-hidden />
      </CollapsibleTrigger>
      {outside && <OutsideBadge />}
      </div>
      <CollapsibleContent>
        <ul className="mt-2 divide-y" data-testid="swarm-board">
          {posts.map((p, i) => (
            <li key={`${p.at}-${i}`} className="flex min-h-8 items-center gap-2 py-1.5 first:pt-0 last:pb-0">
              <Badge variant="neutral" className="shrink-0">
                {p.kind}
              </Badge>
              <span className="shrink-0 font-mono text-xs font-semibold">{p.author}</span>
              <span className="min-w-0 flex-1 truncate text-sm" title={p.body}>
                {p.body}
              </span>
              <time dateTime={p.at} title={absolute(p.at)} className="w-10 shrink-0 text-right text-xs text-muted-foreground tabular-nums">
                {short(p.at, now)}
              </time>
            </li>
          ))}
        </ul>
      </CollapsibleContent>
    </Collapsible>
  );
}
