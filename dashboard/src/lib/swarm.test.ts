import { describe, expect, it, vi } from "vitest";
import { budgets, hours, percent, postSwarmAllowed, swarmState, switchStatus, tokens, untilText } from "@/lib/swarm";
import { local } from "@/test/fixtures";

const json = (status: number, body: unknown) =>
  vi.fn(async () => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }));

describe("postSwarmAllowed", () => {
  it("posts JSON and returns the daemon's answer", async () => {
    const f = json(200, { allowed: true, changed: false, swarms: [] });
    await expect(postSwarmAllowed(true, f)).resolves.toEqual({ allowed: true, changed: false });
  });
  it("turns a 403 and a 422 into a sentence with the daemon's reason", async () => {
    await expect(postSwarmAllowed(false, json(403, { detail: "not this daemon's host" }))).rejects.toThrow(
      "Resonant refused the change (HTTP 403: not this daemon's host)",
    );
    await expect(postSwarmAllowed(false, json(422, { detail: "bad" }))).rejects.toThrow("The change didn't go through (HTTP 422: bad)");
  });
  it("turns a network error into a sentence", async () => {
    const f = vi.fn(async () => {
      throw new TypeError("Load failed");
    });
    await expect(postSwarmAllowed(true, f)).rejects.toThrow("Couldn't reach Resonant: Load failed");
  });
  it("refuses an answer without `allowed`", async () => {
    await expect(postSwarmAllowed(true, json(200, { ok: true }))).rejects.toThrow("can't read");
  });
});

describe("swarm formatting", () => {
  it("formats tokens in three digits at most", () => {
    expect([950, 8_800, 1_843_200, 212_400_000, 400_000_000, 1_200_000_000].map(tokens)).toEqual([
      "950",
      "8.8k",
      "1.8M",
      "212M",
      "400M",
      "1.2B",
    ]);
  });
  it("caps a bar at 100%", () => {
    expect(percent(401, 400)).toBe(100);
    expect(percent(1, 0)).toBe(0);
    expect(percent(100, 400)).toBe(25);
  });
  it("makes one bar per set cap, in the order time, tokens, dollars", () => {
    const [g2, g3] = local.swarm!.swarms;
    expect(budgets(g2!).map((b) => b.key)).toEqual(["time", "tokens", "dollars"]);
    expect(budgets(g3!).map((b) => b.key)).toEqual(["tokens", "dollars"]);
    expect(budgets({ ...g3!, max_tokens: null, max_usd: null })).toEqual([]);
  });
  it("words time and the stop time", () => {
    expect([59, 2712.4, 3600, 5460].map(hours)).toEqual(["0 min", "45 min", "1 h", "1 h 31 min"]);
    expect(untilText("2026-10-17T08:00:00Z", "UTC")).toBe("until 08:00");
    expect(untilText(null)).toBeNull();
  });
  it("labels the states and the switch", () => {
    const g3 = local.swarm!.swarms[1]!;
    expect(swarmState({ ...g3, state: "paused", pause_reason: "switch_off" }).label).toBe("paused · switched off");
    expect(swarmState({ ...g3, state: "paused", pause_reason: "usage_reset" }).label).toBe("paused · usage limit");
    expect(swarmState({ ...g3, state: "concluding" }).label).toBe("concluding");
    expect(swarmState({ ...g3, state: "done" }).label).toBe("done");
    expect(switchStatus({ ...local.swarm!, enabled: false, allowed: true }).label).toBe("Disabled in config");
    expect(switchStatus({ ...local.swarm!, allowed: false }).label).toBe("Off");
  });
});
