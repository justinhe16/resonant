import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vitest/config";

interface FixtureSnap {
  taken_at: string;
  swarm?: { allowed: boolean; swarms: { state: string; pause_reason: string | null }[] } | null;
}

// Dev only: `DASHBOARD_FIXTURE=local npm run dev` serves a fixture at /api/dashboard instead
// of proxying to the daemon, so the UI can be worked on without a running Resonant.
function fixtureApi(name: string): Plugin {
  return {
    name: "resonant-fixture-api",
    apply: "serve",
    configureServer(server) {
      // PER-393: the allow-swarm switch, kept in memory. DASHBOARD_FIXTURE_SWARM=refuse answers
      // 403 the way the daemon refuses a cross-origin page.
      let allowed: boolean | null = null;
      const swarmsOf = (snap: FixtureSnap) => {
        const block = snap.swarm;
        if (!block || allowed === null) return;
        block.allowed = allowed;
        for (const s of block.swarms) {
          if (!allowed && s.state === "running") Object.assign(s, { state: "paused", pause_reason: "switch_off" });
          else if (allowed && s.state === "paused" && s.pause_reason === "switch_off")
            Object.assign(s, { state: "running", pause_reason: null });
        }
      };
      server.middlewares.use("/api/swarm/allowed", (req, res) => {
        const answer = (status: number, body: unknown) => {
          res.statusCode = status;
          res.setHeader("content-type", "application/json");
          res.end(JSON.stringify(body));
        };
        if (req.method !== "POST") return answer(405, { detail: "POST only" });
        if (process.env.DASHBOARD_FIXTURE_SWARM === "refuse") return answer(403, { detail: "cross-origin" });
        let raw = "";
        req.on("data", (c: Buffer) => (raw += c.toString()));
        req.on("end", () => {
          let next: unknown;
          try {
            next = (JSON.parse(raw) as { allowed?: unknown }).allowed;
          } catch {
            return answer(422, { detail: "the body isn't JSON" });
          }
          if (typeof next !== "boolean") return answer(422, { detail: 'the body is {"allowed": true|false}' });
          const snap = JSON.parse(readFileSync(resolve(root, `src/test/fixtures/${name}.json`), "utf8")) as FixtureSnap;
          const before = allowed ?? snap.swarm?.allowed ?? false;
          allowed = next;
          swarmsOf(snap);
          answer(200, { allowed: next, changed: before !== next, swarms: snap.swarm?.swarms ?? [] });
        });
      });
      server.middlewares.use("/api/dashboard", (_req, res) => {
        const snap = JSON.parse(readFileSync(resolve(root, `src/test/fixtures/${name}.json`), "utf8")) as FixtureSnap;
        swarmsOf(snap);
        const raw = JSON.stringify(snap);
        // Shift every timestamp so the fixture looks as if it was taken just now.
        const takenAt = Date.parse((JSON.parse(raw) as { taken_at: string }).taken_at);
        const shift = Date.now() - takenAt;
        const body = raw.replace(/"(\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:\d\d))"/g, (_m, iso: string) =>
          JSON.stringify(new Date(Date.parse(iso) + shift).toISOString()),
        );
        res.setHeader("content-type", "application/json");
        res.end(body);
      });
    },
  };
}

const root = fileURLToPath(new URL(".", import.meta.url));
const fixture = process.env.DASHBOARD_FIXTURE;

export default defineConfig({
  // Relative asset paths: the same build is served at / by the daemon and by the Fly relay.
  base: "./",
  plugins: [react(), tailwindcss(), ...(fixture ? [fixtureApi(fixture)] : [])],
  resolve: { alias: { "@": resolve(root, "src") } },
  server: fixture ? {} : { proxy: { "/api": "http://127.0.0.1:7777" } },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    sourcemap: false,
    // Deterministic output: content hashes only, no build time or absolute paths.
    reportCompressedSize: false,
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
  },
});
