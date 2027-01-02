import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "@/App";
import type { RemoteClient } from "@/lib/supabase";
import { local } from "@/test/fixtures";

function stubFetch(routes: Record<string, () => Response>) {
  const f = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    const hit = routes[url];
    return hit ? hit() : new Response("not found", { status: 404 });
  });
  vi.stubGlobal("fetch", f);
  return f;
}

const json = (body: unknown) => () => new Response(JSON.stringify(body), { status: 200 });

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("App", () => {
  it("reads /api/dashboard in local mode", async () => {
    const f = stubFetch({ "./config.json": json({ source: "local" }), "/api/dashboard": json(local) });
    const makeRemote = vi.fn();
    render(<App makeRemote={makeRemote} />);
    expect(await screen.findByRole("heading", { name: /something is degraded/i })).toBeInTheDocument();
    expect(f).toHaveBeenCalledWith("/api/dashboard", expect.objectContaining({ cache: "no-store" }));
    expect(makeRemote).not.toHaveBeenCalled();
  });

  it("PER-393: toggles the allow-swarm switch on the daemon serving the page, then rereads it", async () => {
    let allowed = true;
    const f = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "./config.json") return new Response(JSON.stringify({ source: "local" }));
      if (url === "/api/dashboard") {
        const snap = structuredClone(local);
        snap.swarm!.allowed = allowed;
        return new Response(JSON.stringify(snap));
      }
      if (url === "/api/swarm/allowed" && init?.method === "POST") {
        allowed = (JSON.parse(String(init.body)) as { allowed: boolean }).allowed;
        return new Response(JSON.stringify({ allowed, changed: true, swarms: [] }));
      }
      return new Response("not found", { status: 404 });
    });
    vi.stubGlobal("fetch", f);
    render(<App />);
    const sw = await screen.findByRole("switch", { name: "Allow swarm research" });
    expect(sw).toBeEnabled();
    const reads = () => f.mock.calls.filter(([u]) => String(u) === "/api/dashboard").length;
    const before = reads();
    await userEvent.click(sw);
    await waitFor(() => expect(reads()).toBe(before + 1)); // reread at once, not at the next poll
    expect(allowed).toBe(false);
    expect(within(screen.getByTestId("section-swarms")).getByTestId("swarm-switch-status")).toHaveTextContent("Off");
  });

  it("uses Supabase behind a login in supabase mode", async () => {
    const f = stubFetch({
      "./config.json": json({ source: "supabase", url: "https://p.supabase.co", anon_key: "anon" }),
    });
    const client: RemoteClient = {
      stage: vi.fn(async () => ({ kind: "signed_out" as const })),
      signIn: vi.fn(),
      verify: vi.fn(),
      signOut: vi.fn(),
      instances: vi.fn(async () => []),
      latest: vi.fn(),
      panelDay: vi.fn(async () => null),
      onAuthChange: vi.fn(() => () => {}),
    };
    const makeRemote = vi.fn(async () => client);
    render(<App makeRemote={makeRemote} />);
    expect(await screen.findByLabelText("Email")).toBeInTheDocument();
    expect(makeRemote).toHaveBeenCalledWith("https://p.supabase.co", "anon");
    expect(f).not.toHaveBeenCalledWith("/api/dashboard", expect.anything());
  });

  it("explains a broken config", async () => {
    stubFetch({ "./config.json": json({ source: "ftp" }) });
    render(<App />);
    expect(await screen.findByText("The dashboard couldn't start")).toBeInTheDocument();
  });

  it("doesn't fall back to local when config.json can't be fetched", async () => {
    const f = vi.fn(async () => {
      throw new TypeError("Failed to fetch");
    });
    vi.stubGlobal("fetch", f);
    render(<App />);
    expect(await screen.findByText("The dashboard couldn't start")).toBeInTheDocument();
    expect(f).not.toHaveBeenCalledWith("/api/dashboard", expect.anything());
  });

  it("explains a daemon without the dashboard API", async () => {
    stubFetch({ "./config.json": json({ source: "local" }) });
    render(<App />);
    expect(await screen.findByTestId("error-banner")).toHaveTextContent("HTTP 404");
  });
});
