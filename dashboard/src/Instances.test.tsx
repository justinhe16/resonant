import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "@/App";
import { SupabaseGate } from "@/SupabaseGate";
import { INSTANCE_KEY } from "@/lib/instances";
import type { RemoteClient } from "@/lib/supabase";
import { clone, team, FIXTURE_NOW, local, remote } from "@/test/fixtures";
import { openSections } from "@/test/sections";
import type { Snapshot } from "@/types";

type Route = () => Response;
const json =
  (body: unknown, status = 200): Route =>
  () =>
    new Response(JSON.stringify(body), { status });

function stubFetch(routes: Record<string, Route>) {
  const f = vi.fn(async (input: RequestInfo | URL) => {
    const hit = routes[String(input)];
    return hit ? hit() : new Response("not found", { status: 404 });
  });
  vi.stubGlobal("fetch", f);
  return f;
}

const BOTH = {
  instances: [
    { name: "resonant", display_name: "Resonant", self: true },
    { name: "team", display_name: "Team", self: false },
  ],
};
/** React's generated ids (`radix-_r_3_`) differ between two mounts; nothing else may. */
const withoutIds = (html: string) => html.replace(/_r_[0-9a-z]+_/g, "_r_");
const user = () => userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
const ready = () => screen.findByRole("heading", { name: "Something is degraded" });
const switcher = () => screen.findByRole("group", { name: "Instance" });

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(FIXTURE_NOW);
  window.sessionStorage.clear();
  openSections();
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  window.sessionStorage.clear();
});

describe("instances on the local page", () => {
  it("PER-393: the swarm switch works on this daemon's page and is read-only on another's", async () => {
    const u = user();
    const teamSnap = clone(local, { instance: { name: "team", display_name: "Team" } });
    stubFetch({
      "./config.json": json({ source: "local" }),
      "/api/instances": json(BOTH),
      "/api/dashboard": json(local),
      "/api/instances/team/dashboard": json(teamSnap),
    });
    render(<App />);
    await ready();
    const sw = () => screen.getByRole("switch", { name: "Allow swarm research" });
    await waitFor(() => expect(within(screen.getByTestId("instance-switcher")).getByRole("button", { name: "Team" })).toBeInTheDocument());
    expect(sw()).toBeEnabled();
    await u.click(within(await switcher()).getByRole("button", { name: "Team" }));
    await waitFor(() => expect(sw()).toBeDisabled());
    expect(sw()).toHaveAccessibleDescription("Change this by text (/swarm on|off) or on that instance's own page");
  });

  it("without other instances the page is what it was, with no switcher", async () => {
    // An older daemon (no /api/instances) and one that lists only itself render the same page.
    stubFetch({ "./config.json": json({ source: "local" }), "/api/dashboard": json(local) });
    const before = render(<App />);
    await ready();
    const html = withoutIds(before.container.innerHTML);
    before.unmount();

    const f = stubFetch({
      "./config.json": json({ source: "local" }),
      "/api/dashboard": json(local),
      "/api/instances": json({ instances: [BOTH.instances[0]] }),
    });
    const after = render(<App />);
    await ready();
    await waitFor(() => expect(f).toHaveBeenCalledWith("/api/instances", expect.anything()));
    expect(withoutIds(after.container.innerHTML)).toBe(html);
    expect(screen.queryByRole("group", { name: "Instance" })).not.toBeInTheDocument();
    expect(screen.queryByTestId("section-registered-jobs")).not.toBeInTheDocument();
    expect(screen.queryByTestId("section-slack")).not.toBeInTheDocument();
  });

  it("switches to Team through the proxy and remembers the choice for the session", async () => {
    const u = user();
    const f = stubFetch({
      "./config.json": json({ source: "local" }),
      "/api/dashboard": json(local),
      "/api/instances": json(BOTH),
      "/api/instances/team/dashboard": json(team),
    });
    render(<App />);
    await ready();
    const group = await switcher();
    expect(within(group).getByRole("button", { name: "Resonant" })).toHaveAttribute("aria-pressed", "true");
    await u.click(within(group).getByRole("button", { name: "Team" }));

    expect(await screen.findByTestId("section-registered-jobs")).toBeInTheDocument();
    expect(f).toHaveBeenCalledWith("/api/instances/team/dashboard", expect.objectContaining({ cache: "no-store" }));
    expect(within(await switcher()).getByRole("button", { name: "Team" })).toHaveAttribute("aria-pressed", "true");
    expect(window.sessionStorage.getItem(INSTANCE_KEY)).toBe("team");

    const jobs = screen.getAllByTestId("registered-job-row");
    expect(jobs.map((r) => within(r).getByText(/^J\d$/).textContent)).toEqual(["J1", "J2"]);
    expect(within(jobs[0]!).getByText("Flaky CI sweep")).toBeInTheDocument();
    expect(within(jobs[1]!).getByText("paused")).toBeInTheDocument();
    expect(within(jobs[1]!).getByText("outside")).toBeInTheDocument(); // a member's words
    const slack = screen.getByTestId("slack-row");
    expect(within(slack).getByText("connected")).toBeInTheDocument();
    expect(within(slack).getByText("3 followed threads")).toBeInTheDocument();

    // The job's last run opens with who asked for it.
    await u.click(within(jobs[0]!).getByRole("link"));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("slack:U07TEAM")).toBeInTheDocument();
  });

  it("opens on the remembered instance and switches back with the keyboard", async () => {
    window.sessionStorage.setItem(INSTANCE_KEY, "team");
    const u = user();
    stubFetch({
      "./config.json": json({ source: "local" }),
      "/api/dashboard": json(local),
      "/api/instances": json(BOTH),
      "/api/instances/team/dashboard": json(team),
    });
    render(<App />);
    expect(await screen.findByTestId("section-slack")).toBeInTheDocument();
    const resonant = within(await switcher()).getByRole("button", { name: "Resonant" });
    resonant.focus();
    await u.keyboard("{Enter}");
    await waitFor(() => expect(screen.queryByTestId("section-slack")).not.toBeInTheDocument());
    expect(await ready()).toBeInTheDocument();
    expect(window.sessionStorage.getItem(INSTANCE_KEY)).toBe("resonant");
  });

  it("says since when Team isn't answering and leaves personal Resonant alone", async () => {
    const u = user();
    stubFetch({
      "./config.json": json({ source: "local" }),
      "/api/dashboard": json(local),
      "/api/instances": json(BOTH),
      "/api/instances/team/dashboard": json({ detail: "team isn't answering", since: "2026-10-16T08:40:00Z" }, 502),
    });
    render(<App />);
    await ready();
    await u.click(within(await switcher()).getByRole("button", { name: "Team" }));
    const banner = await screen.findByTestId("error-banner");
    expect(within(banner).getByText("Can't reach Team")).toBeInTheDocument();
    expect(banner).toHaveTextContent(/Team isn't answering \(since .+\)/);
    expect(banner.textContent).toContain(new Date("2026-10-16T08:40:00Z").toLocaleString());

    await u.click(within(await switcher()).getByRole("button", { name: "Resonant" }));
    expect(await ready()).toBeInTheDocument();
    expect(screen.queryByTestId("error-banner")).not.toBeInTheDocument();
  });
});

const expiry = (ref: string, days: number, source: "owner" | "assumed" = "owner") => ({
  ref,
  expires_at: new Date(FIXTURE_NOW.getTime() + days * 86_400_000).toISOString(),
  days_left: days,
  source,
  probe: null,
});

describe("credentials on the local page (PER-315)", () => {
  it("shows both instances' expiries side by side", async () => {
    const mine = clone(local, { secrets: [expiry("runner/claude_token", 300)] });
    const theirs = clone(team, { secrets: [expiry("runner/claude_token", 364, "assumed")] });
    stubFetch({
      "./config.json": json({ source: "local" }),
      "/api/dashboard": json(mine),
      "/api/instances": json(BOTH),
      "/api/instances/team/dashboard": json(theirs),
    });
    render(<App />);
    await ready();
    const teamGroup = await screen.findByTestId("credentials-Team");
    expect(teamGroup).toHaveTextContent("runner/claude_token364d (assumed)");
    expect(screen.getByTestId("credentials-Resonant")).toHaveTextContent("runner/claude_token300d");
    const card = screen.getByTestId("credentials");
    expect([...card.querySelectorAll("h3")].map((h) => h.textContent)).toEqual(["Resonant", "Team"]);
  });

  it("an old Team (no secrets field) renders nothing for it; none anywhere means no card", async () => {
    stubFetch({
      "./config.json": json({ source: "local" }),
      "/api/dashboard": json(clone(local, { secrets: [expiry("github/token", 3)] })),
      "/api/instances": json(BOTH),
      "/api/instances/team/dashboard": json(team),
    });
    const first = render(<App />);
    await ready();
    expect(await screen.findByTestId("credentials-Resonant")).toHaveTextContent("github/token3d");
    expect(screen.queryByTestId("credentials-Team")).not.toBeInTheDocument();
    first.unmount();

    const f = stubFetch({
      "./config.json": json({ source: "local" }),
      "/api/dashboard": json(local),
      "/api/instances": json(BOTH),
      "/api/instances/team/dashboard": json(team),
    });
    render(<App />);
    await ready();
    await waitFor(() => expect(f).toHaveBeenCalledWith("/api/instances/team/dashboard", expect.anything()));
    expect(screen.queryByTestId("credentials")).not.toBeInTheDocument();
  });
});

describe("instances on the remote page", () => {
  function twoRows(rows: Record<string, Snapshot>) {
    const client: RemoteClient = {
      stage: vi.fn(async () => ({ kind: "ready" as const })),
      signIn: vi.fn(),
      verify: vi.fn(),
      signOut: vi.fn(async () => {}),
      instances: vi.fn(async () =>
        Object.keys(rows).map((name) => ({ name, display_name: name.charAt(0).toUpperCase() + name.slice(1) })),
      ),
      latest: vi.fn(async (instance?: string) => (instance ? (rows[instance] ?? null) : null)),
      panelDay: vi.fn(async () => null),
      onAuthChange: vi.fn(() => () => {}),
    };
    return client;
  }

  it("reads one instance's row at a time and switches between them", async () => {
    const u = user();
    const teamRemote = clone(remote, {
      instance: { name: "team", display_name: "Team" },
      jobs: team.jobs,
      channels: team.channels,
    });
    const client = twoRows({ resonant: remote, team: teamRemote });
    render(<SupabaseGate client={client} />);
    expect(await ready()).toBeInTheDocument();
    expect(client.latest).toHaveBeenCalledWith("resonant");
    expect(client.latest).not.toHaveBeenCalledWith(undefined);
    await u.click(within(await switcher()).getByRole("button", { name: "Team" }));
    expect(await screen.findByTestId("section-registered-jobs")).toBeInTheDocument();
    expect(screen.getByTestId("section-slack")).toBeInTheDocument();
    expect(client.latest).toHaveBeenCalledWith("team");
  });

  it("a stale Team row shows its own staleness banner, not personal Resonant's", async () => {
    const u = user();
    const old = clone(remote, {
      instance: { name: "team", display_name: "Team" },
      taken_at: "2026-10-16T08:30:00Z",
    });
    render(<SupabaseGate client={twoRows({ resonant: remote, team: old })} />);
    expect(await ready()).toBeInTheDocument();
    expect(screen.queryByTestId("stale-banner")).not.toBeInTheDocument();
    await u.click(within(await switcher()).getByRole("button", { name: "Team" }));
    expect(await screen.findByTestId("stale-banner")).toBeInTheDocument();
    await u.click(within(await switcher()).getByRole("button", { name: "Resonant" }));
    await waitFor(() => expect(screen.queryByTestId("stale-banner")).not.toBeInTheDocument());
  });

  it("shows both snapshot_latest rows' expiries side by side (PER-315)", async () => {
    const mine = clone(remote, { secrets: [expiry("relay/supabase_key", 6)] });
    const theirs = clone(remote, {
      instance: { name: "team", display_name: "Team" },
      secrets: [expiry("slack/bot_token", 90), expiry("runner/claude_token", 364, "assumed")],
    });
    const client = twoRows({ resonant: mine, team: theirs });
    render(<SupabaseGate client={client} />);
    expect(await ready()).toBeInTheDocument();
    expect(await screen.findByTestId("credentials-Team")).toHaveTextContent("slack/bot_token90d");
    expect(screen.getByTestId("credentials-Resonant")).toHaveTextContent("relay/supabase_key6d");
    expect(client.latest).toHaveBeenCalledWith("team");
  });

  it("one row means no switcher", async () => {
    const client = twoRows({ resonant: remote });
    render(<SupabaseGate client={client} />);
    expect(await ready()).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Instance" })).not.toBeInTheDocument();
    expect(client.latest).toHaveBeenCalledWith("resonant");
  });
});
