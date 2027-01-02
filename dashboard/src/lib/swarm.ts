import type { BadgeTone } from "@/components/ui/badge";
import { money } from "@/lib/format";
import type { SwarmBlock, SwarmItem } from "@/types";

/** PER-393: turns swarm research on or off; resolves with the daemon's answer, throws with a
 * sentence the page can show. Only the local page of the daemon serving it has one. */
export type SwarmWriter = (allowed: boolean) => Promise<{ allowed: boolean; changed: boolean }>;

export const SWARM_ACTIVE: SwarmItem["state"][] = ["pending", "running", "paused", "concluding"];
export const isActiveSwarm = (s: SwarmItem) => SWARM_ACTIVE.includes(s.state);

/** `POST /api/swarm/allowed` on the daemon serving this page (PER-391). The daemon checks the
 * JSON body type, its own host and port and the page's origin; anything else is a 403. */
export async function postSwarmAllowed(allowed: boolean, fetchImpl: typeof fetch = fetch) {
  let res: Response;
  try {
    res = await fetchImpl("/api/swarm/allowed", {
      method: "POST",
      cache: "no-store",
      headers: { "content-type": "application/json", accept: "application/json" },
      body: JSON.stringify({ allowed }),
    });
  } catch (e) {
    throw new Error(`Couldn't reach Resonant: ${e instanceof Error ? e.message : String(e)}`, { cause: e });
  }
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    /* no JSON body */
  }
  const b = (body ?? {}) as Record<string, unknown>;
  if (!res.ok) {
    const detail = typeof b.detail === "string" ? `: ${b.detail.slice(0, 200)}` : "";
    const what = res.status === 403 ? "Resonant refused the change" : "The change didn't go through";
    throw new Error(`${what} (HTTP ${res.status}${detail})`);
  }
  if (typeof b.allowed !== "boolean") throw new Error("Resonant sent an answer this page can't read");
  return { allowed: b.allowed, changed: b.changed === true };
}

/** The header chip: the config switch wins, then the owner's switch. */
export function switchStatus(block: SwarmBlock): { label: string; tone: BadgeTone } {
  if (!block.enabled) return { label: "Disabled in config", tone: "neutral" };
  return block.allowed ? { label: "On", tone: "ok" } : { label: "Off", tone: "warn" };
}

/**
 * A swarm's state chip. Paused for both reasons, the store keeps one reason and the switch
 * wins it (PER-391), so it reads "switched off" until the switch is on again, then "usage
 * limit" while the usage reset is still ahead.
 */
export function swarmState(s: SwarmItem): { label: string; tone: BadgeTone } {
  switch (s.state) {
    case "running":
      return { label: "running", tone: "info" };
    case "concluding":
      return { label: "concluding", tone: "info" };
    case "paused":
      return {
        label:
          s.pause_reason === "switch_off"
            ? "paused · switched off"
            : s.pause_reason === "usage_reset"
              ? "paused · usage limit"
              : "paused",
        tone: "warn",
      };
    case "done":
      return { label: "done", tone: "ok" };
    case "failed":
      return { label: "failed", tone: "bad" };
    default:
      return { label: s.state, tone: "neutral" };
  }
}

/** 0..100, capped: usage can overshoot a cap by one step. */
export function percent(used: number, max: number): number {
  if (!(max > 0)) return 0;
  return Math.max(0, Math.min(100, Math.round((used / max) * 100)));
}

/** "950", "8.8k", "1.8M", "212M", "1.2B": a token count, three digits at most. */
export function tokens(n: number): string {
  const unit = (v: number, u: string) => `${v < 10 ? Math.floor(v * 10) / 10 : Math.floor(v)}${u}`;
  const a = Math.max(0, n);
  if (a >= 1e9) return unit(a / 1e9, "B");
  if (a >= 1e6) return unit(a / 1e6, "M");
  if (a >= 1e3) return unit(a / 1e3, "k");
  return String(Math.round(a));
}

/** "45 min", "1 h 31 min", "4 h": a swarm's active time. */
export function hours(seconds: number): string {
  const m = Math.floor(Math.max(0, seconds) / 60);
  if (m < 60) return `${m} min`;
  const h = Math.floor(m / 60);
  const r = m % 60;
  return r ? `${h} h ${r} min` : `${h} h`;
}

export interface Budget {
  key: "time" | "tokens" | "dollars";
  label: string;
  /** "212M / 400M tokens" */
  text: string;
  pct: number;
}

/** One bar per cap that is set, in the order time, tokens, dollars. */
export function budgets(s: SwarmItem): Budget[] {
  const out: Budget[] = [];
  if (s.max_seconds != null)
    out.push({
      key: "time",
      label: "Time",
      text: `${hours(s.active_seconds)} / ${hours(s.max_seconds)}`,
      pct: percent(s.active_seconds, s.max_seconds),
    });
  if (s.max_tokens != null)
    out.push({
      key: "tokens",
      label: "Tokens",
      text: `${tokens(s.tokens_used)} / ${tokens(s.max_tokens)} tokens`,
      pct: percent(s.tokens_used, s.max_tokens),
    });
  if (s.max_usd != null)
    out.push({
      key: "dollars",
      label: "Dollars",
      text: `${money(s.usd_used)} / ${money(s.max_usd)}`,
      pct: percent(s.usd_used, s.max_usd),
    });
  return out;
}

/** "until 08:00": the browser's wall clock, 24-hour. */
export function untilText(iso: string | null, timeZone?: string): string | null {
  if (!iso) return null;
  const t = new Date(iso);
  if (Number.isNaN(t.getTime())) return null;
  const hm = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone }).format(t);
  return `until ${hm}`;
}
