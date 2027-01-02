import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Dashboard } from "@/Dashboard";
import { postSwarmAllowed, type SwarmWriter } from "@/lib/swarm";
import { Swarms, SWARM_READ_ONLY_HINT } from "@/sections/Swarms";
import { clone, empty, FIXTURE_NOW, local, olderDaemon, remote } from "@/test/fixtures";
import type { Snapshot, SwarmBlock } from "@/types";

const NOW = FIXTURE_NOW.getTime();

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(FIXTURE_NOW);
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});
const user = () => userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
const stateOf = (code: string) => within(card(code)).getByTestId("swarm-state");

function mount(block: SwarmBlock, opts: { write?: SwarmWriter; onChanged?: () => void; takenAt?: string } = {}) {
  return render(<Swarms block={block} now={NOW} takenAt={opts.takenAt ?? local.taken_at} write={opts.write} onChanged={opts.onChanged} />);
}

const theSwitch = () => screen.getByRole("switch", { name: "Allow swarm research" });
const card = (code: string) => screen.getByRole("listitem", { name: `Swarm ${code}` });

/** A fetch that answers once with `status` and `body`. */
function answering(status: number, body: unknown) {
  return vi.fn(async () => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }));
}

/** A writer whose request stays open until `settle` is called. */
function held() {
  let settle!: (v: { allowed: boolean; changed: boolean } | Error) => void;
  const write = vi.fn(
    (allowed: boolean) =>
      new Promise<{ allowed: boolean; changed: boolean }>((ok, fail) => {
        settle = (v) => (v instanceof Error ? fail(v) : ok(v));
        void allowed;
      }),
  );
  return { write, settle: (v: { allowed: boolean; changed: boolean } | Error) => settle(v) };
}

describe("Research swarms, local fixture", () => {
  it("shows a running and a paused swarm, active first, with budgets, members and a closed board", () => {
    mount(local.swarm!, { write: vi.fn() });
    expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent("Research swarms (2 active)");
    expect(screen.getByTestId("swarm-switch-status")).toHaveTextContent("On");
    expect(screen.getByTestId("swarm-slots")).toHaveTextContent("swarm slots 3 / 4");
    const order = screen.getAllByTestId("swarm-card").map((c) => within(c).getByRole("heading", { level: 3 }).textContent);
    expect(order).toEqual(["G2", "G3", "G1"]);

    const g3 = card("G3");
    expect(within(g3).getByText("board")).toBeInTheDocument();
    expect(stateOf("G3")).toHaveTextContent("running");
    expect(within(g3).getByText("212M / 400M tokens")).toBeInTheDocument();
    expect(within(g3).getByText("$3.48 / $10.00")).toBeInTheDocument();
    expect(within(g3).queryByText("Time")).not.toBeInTheDocument(); // no time cap: no bar
    expect(within(g3).getByText(/^until \d\d:\d\d$/)).toBeInTheDocument();
    expect(within(g3).getByTestId("swarm-goal")).toHaveClass("line-clamp-2");
    const members = within(g3).getAllByTestId("swarm-member");
    expect(members).toHaveLength(4);
    expect(within(members[0]!).getByText("R44")).toBeInTheDocument();
    expect(within(members[0]!).getByText("lead · opus")).toBeInTheDocument();
    expect(within(members[0]!).getByText("98M")).toBeInTheDocument();
    expect(within(members[0]!).getByText("running")).toBeInTheDocument();
    // A member row opens the existing run detail view.
    expect(within(members[0]!).getByRole("link")).toHaveAttribute("href", "#/runs/R44");
    // The board is collapsed by default.
    expect(within(g3).queryByTestId("swarm-board")).not.toBeInTheDocument();

    const g2 = card("G2");
    expect(stateOf("G2")).toHaveTextContent("paused · usage limit");
    expect(within(g2).getByText("45 min / 4 h")).toBeInTheDocument();
    expect(within(g2).getByText("1.8M / 400M tokens")).toBeInTheDocument();
    expect(stateOf("G1")).toHaveTextContent("done");
  });

  it("opens the board's last five posts from the keyboard, as text only", async () => {
    const u = user();
    mount(local.swarm!, { write: vi.fn() });
    const g3 = card("G3");
    const trigger = within(g3).getByRole("button", { name: "G3 board, last 5 posts" });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    trigger.focus();
    await u.keyboard("{Enter}");
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    const board = within(g3).getByTestId("swarm-board");
    expect(within(board).getAllByRole("listitem")).toHaveLength(5);
    expect(within(board).getByText("critique")).toBeInTheDocument();
    // A post's markup is shown as typed, never parsed as HTML; posts are outside text.
    expect(within(board).getByText(/<b>LTO<\/b> was turned on/)).toBeInTheDocument();
    expect(board.querySelector("b")).toBeNull();
    expect(within(g3).getAllByRole("button", { name: /Outside text/ })).toHaveLength(1);
    await u.keyboard(" ");
    expect(trigger).toHaveAttribute("aria-expanded", "false");
  });

  it("caps a bar at 100% when usage overshoots its cap", () => {
    const over = structuredClone(local.swarm!);
    over.swarms[1]!.tokens_used = 401_000_000;
    mount(over, { write: vi.fn() });
    const bar = within(card("G3")).getByRole("progressbar", { name: "G3 tokens used" });
    expect(bar).toHaveAttribute("aria-valuenow", "100");
  });

  it("shows paused by the switch, and the switch off", () => {
    const off = structuredClone(local.swarm!);
    off.allowed = false;
    off.swarms[1]!.state = "paused";
    off.swarms[1]!.pause_reason = "switch_off";
    mount(off, { write: vi.fn() });
    expect(stateOf("G3")).toHaveTextContent("paused · switched off");
    expect(theSwitch()).toHaveAttribute("aria-checked", "false");
    expect(screen.getByTestId("swarm-switch-status")).toHaveTextContent("Off");
  });

  it("disables the switch when swarms are off in the config", () => {
    mount({ ...local.swarm!, enabled: false }, { write: vi.fn() });
    expect(theSwitch()).toBeDisabled();
    expect(screen.getByTestId("swarm-switch-status")).toHaveTextContent("Disabled in config");
    expect(theSwitch()).toHaveAccessibleDescription(/swarm\.enabled/);
  });
});

describe("Research swarms, the other fixtures", () => {
  it("remote: shows the same swarms with the switch read-only and how to change it", () => {
    mount(remote.swarm!);
    expect(screen.getAllByTestId("swarm-card")).toHaveLength(3);
    expect(theSwitch()).toBeDisabled();
    expect(theSwitch()).toHaveAttribute("aria-checked", "true");
    expect(theSwitch()).toHaveAccessibleDescription(SWARM_READ_ONLY_HINT);
    expect(screen.getByText("Change this by text (/swarm on|off) or on the Mini")).toBeInTheDocument();
    // PER-398: a swarm asked for after outside text shows its goal as outside text
    expect(within(within(card("G1")).getByTestId("swarm-goal")).getByRole("button", { name: /Outside text/ })).toBeInTheDocument();
    expect(within(within(card("G2")).getByTestId("swarm-goal")).queryByRole("button", { name: /Outside text/ })).toBeNull();
  });

  it("empty: says how to start one", () => {
    mount(empty.swarm!, { write: vi.fn() });
    expect(screen.getByText("No swarms. Text /swarm <goal> to start one.")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent("Research swarms (0 active)");
    expect(theSwitch()).toBeEnabled();
  });

  it("an older daemon (no swarm block): the page has no swarm section and is otherwise unchanged", async () => {
    const a = render(<Dashboard load={async () => olderDaemon} />);
    await screen.findByRole("heading", { name: "Something is degraded" });
    expect(screen.queryByTestId("section-swarms")).not.toBeInTheDocument();
    const heads = (id: string) => within(screen.getByTestId(id)).getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
    const before = [heads("column-left"), heads("column-right")];
    expect(before[0]).toEqual(["Slots", "Active runs (2 of 2)", "Active tasks"]);
    a.unmount();
    // The same page with the block, minus the section, is what an older daemon shows.
    render(<Dashboard load={async () => local} />);
    await screen.findByRole("heading", { name: "Something is degraded" });
    expect([heads("column-left").filter((h) => !h?.startsWith("Research swarms")), heads("column-right")]).toEqual(before);
  });
});

describe("the allow-swarm switch", () => {
  it("success: flips for the one request, holds the daemon's answer and asks for a fresh snapshot", async () => {
    const u = user();
    const fetchImpl = answering(200, { allowed: false, changed: true, swarms: [] });
    const onChanged = vi.fn();
    mount(local.swarm!, { write: (a) => postSwarmAllowed(a, fetchImpl), onChanged });
    expect(theSwitch()).toHaveAttribute("aria-checked", "true");
    await u.click(theSwitch());
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(fetchImpl).toHaveBeenCalledWith(
      "/api/swarm/allowed",
      expect.objectContaining({ method: "POST", body: JSON.stringify({ allowed: false }) }),
    );
    const init = (fetchImpl.mock.calls[0] as unknown as [string, RequestInit])[1];
    expect(new Headers(init.headers).get("content-type")).toBe("application/json");
    expect(theSwitch()).toHaveAttribute("aria-checked", "false");
    expect(screen.getByTestId("swarm-switch-status")).toHaveTextContent("Off");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("is flipped and busy only while the request is in flight, keeping keyboard focus", async () => {
    const u = user();
    const { write, settle } = held();
    mount(local.swarm!, { write });
    theSwitch().focus();
    await u.keyboard(" ");
    expect(write).toHaveBeenCalledWith(false);
    expect(theSwitch()).toHaveAttribute("aria-checked", "false");
    expect(theSwitch()).toHaveAttribute("aria-disabled", "true");
    expect(theSwitch()).toHaveFocus();
    await u.keyboard(" "); // ignored while busy: one request at a time
    expect(write).toHaveBeenCalledTimes(1);
    settle(new Error("boom"));
    await waitFor(() => expect(theSwitch()).not.toHaveAttribute("aria-disabled"));
    expect(theSwitch()).toHaveAttribute("aria-checked", "true");
    expect(theSwitch()).toHaveFocus();
  });

  it("keeps the daemon's answer when a poll lands mid-request with the old state", async () => {
    const u = user();
    const { write, settle } = held();
    const view = mount(local.swarm!, { write });
    await u.click(theSwitch());
    // A poll from before the write lands while the request is open.
    view.rerender(<Swarms block={local.swarm!} now={NOW} takenAt="2026-10-16T09:00:10Z" write={write} />);
    settle({ allowed: false, changed: true });
    await waitFor(() => expect(theSwitch()).not.toHaveAttribute("aria-disabled"));
    expect(theSwitch()).toHaveAttribute("aria-checked", "false");
    // The next snapshot rules again.
    view.rerender(<Swarms block={{ ...local.swarm!, allowed: false }} now={NOW} takenAt="2026-10-16T09:00:20Z" write={write} />);
    expect(theSwitch()).toHaveAttribute("aria-checked", "false");
  });

  it("403: returns to its previous position and says why", async () => {
    const u = user();
    const onChanged = vi.fn();
    const fetchImpl = answering(403, { detail: "cross-origin" });
    mount(local.swarm!, { write: (a) => postSwarmAllowed(a, fetchImpl), onChanged });
    await u.click(theSwitch());
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Resonant refused the change (HTTP 403: cross-origin)");
    expect(theSwitch()).toHaveAttribute("aria-checked", "true");
    expect(theSwitch()).toBeEnabled();
    expect(theSwitch()).toHaveAccessibleDescription(/HTTP 403/);
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("network error: returns to its previous position and says why", async () => {
    const u = user();
    const fetchImpl = vi.fn(async () => {
      throw new TypeError("Failed to fetch");
    });
    const off = { ...local.swarm!, allowed: false };
    mount(off, { write: (a) => postSwarmAllowed(a, fetchImpl) });
    await u.click(theSwitch());
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't reach Resonant: Failed to fetch");
    expect(theSwitch()).toHaveAttribute("aria-checked", "false");
  });

  it("is keyboard operable", async () => {
    const u = user();
    const write = vi.fn(async (allowed: boolean) => ({ allowed, changed: true }));
    mount(local.swarm!, { write });
    await u.tab(); // the (i) button, then the switch
    await u.tab();
    expect(theSwitch()).toHaveFocus();
    await u.keyboard(" ");
    await waitFor(() => expect(write).toHaveBeenCalledWith(false));
  });

  it("on the page: a toggle refetches the snapshot and the page shows the new state", async () => {
    const u = user();
    let snap: Snapshot = local;
    const load = vi.fn(async () => snap);
    const swarmWriter: SwarmWriter = async (allowed) => {
      const next = structuredClone(local);
      next.taken_at = "2026-10-16T09:00:10Z";
      next.swarm!.allowed = allowed;
      next.swarm!.swarms[1]!.state = "paused";
      next.swarm!.swarms[1]!.pause_reason = "switch_off";
      snap = next;
      return { allowed, changed: true };
    };
    render(<Dashboard load={load} swarmWriter={swarmWriter} />);
    await screen.findByRole("heading", { name: "Something is degraded" });
    expect(load).toHaveBeenCalledTimes(1);
    await u.click(theSwitch());
    await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(stateOf("G3")).toHaveTextContent("paused · switched off"));
    expect(theSwitch()).toHaveAttribute("aria-checked", "false");
  });

  it("on the page without a writer (the remote page): read-only", async () => {
    render(<Dashboard load={async () => clone(remote)} />);
    await screen.findByRole("heading", { name: "Something is degraded" });
    expect(theSwitch()).toBeDisabled();
    expect(screen.getByText(SWARM_READ_ONLY_HINT)).toBeInTheDocument();
  });
});
