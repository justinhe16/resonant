import { useCallback, useMemo, useState } from "react";
import { Dashboard } from "@/Dashboard";
import { Explainer } from "@/components/Explainer";
import { type Loader, usePeerSnapshots } from "@/lib/hooks";
import { type InstanceRef, pickInstance, readChoice, writeChoice } from "@/lib/instances";
import type { DayLoader } from "@/lib/panelDays";
import type { SwarmWriter } from "@/lib/swarm";
import { cn } from "@/lib/utils";

/**
 * PER-306: the dashboard of one instance at a time, with a header switcher ("Resonant · Team")
 * when there is more than one. The choice is kept for this browser session. Each instance
 * gets its own `Dashboard` (keyed by name), so polling, errors and the staleness banner are
 * per instance: a silent Team never touches personal Resonant's view.
 */
export function InstanceDashboard({
  instances,
  loaderFor,
  dayLoaderFor,
  swarmWriterFor,
  onSignOut,
}: {
  instances: InstanceRef[];
  /** the loader for an instance; null: the only one there is (no list) */
  loaderFor: (inst: InstanceRef | null) => Loader;
  dayLoaderFor?: (inst: InstanceRef | null) => DayLoader | undefined;
  /** PER-393: the allow-swarm switch's writer for an instance; none: the switch is read-only */
  swarmWriterFor?: (inst: InstanceRef | null) => SwarmWriter | undefined;
  onSignOut?: () => void;
}) {
  const [choice, setChoice] = useState<string | null>(readChoice);
  const current = pickInstance(instances, choice);
  const many = instances.length > 1;
  // Personal Resonant and the "no list yet" state share one key, so the list arriving
  // doesn't refetch the page that is already showing.
  const key = !current || current.self || !many ? "" : current.name;
  const load = useMemo(() => loaderFor(many ? current : (instances[0] ?? null)), [loaderFor, many, current, instances]);
  const loadDay = useMemo(
    () => dayLoaderFor?.(many ? current : (instances[0] ?? null)),
    [dayLoaderFor, many, current, instances],
  );
  const swarmWriter = useMemo(
    () => swarmWriterFor?.(many ? current : (instances[0] ?? null)),
    [swarmWriterFor, many, current, instances],
  );
  // PER-315: the other instances' newest snapshots, for the credentials card side by side.
  const others = useMemo(
    () => (many && current ? instances.filter((i) => i.name !== current.name).map((i) => ({ name: i.name, load: loaderFor(i) })) : []),
    [many, current, instances, loaderFor],
  );
  const peerSnaps = usePeerSnapshots(others);
  const peers = useMemo(
    () =>
      many && current
        ? instances.map((i) => ({ name: i.display_name, snap: i.name === current.name ? undefined : (peerSnaps[i.name] ?? null) }))
        : undefined,
    [many, current, instances, peerSnaps],
  );
  const pick = useCallback((name: string) => {
    setChoice(name);
    writeChoice(name);
  }, []);
  return (
    <Dashboard
      key={key}
      load={load}
      loadDay={loadDay}
      swarmWriter={swarmWriter}
      swarmHint={swarmWriterFor && !swarmWriter ? OTHER_INSTANCE_HINT : undefined}
      onSignOut={onSignOut}
      name={many && current ? current.display_name : undefined}
      peers={peers}
      switcher={many && current ? <InstanceSwitcher instances={instances} current={current.name} onPick={pick} /> : undefined}
    />
  );
}

/** PER-393: the local page's switch writes to the daemon serving it only. */
const OTHER_INSTANCE_HINT = "Change this by text (/swarm on|off) or on that instance's own page";

/** A segmented control in the header. Buttons with `aria-pressed`, so Tab and Enter/Space
 * work as everywhere else; it fits a phone's header next to the icons. */
export function InstanceSwitcher({
  instances,
  current,
  onPick,
}: {
  instances: InstanceRef[];
  current: string;
  onPick: (name: string) => void;
}) {
  return (
    <div className="flex shrink-0 items-center gap-0.5">
      <div role="group" aria-label="Instance" className="inline-flex shrink-0 rounded-lg border bg-card p-0.5" data-testid="instance-switcher">
        {instances.map((i) => (
          <button
            key={i.name}
            type="button"
            aria-pressed={i.name === current}
            onClick={() => onPick(i.name)}
            className={cn(
              "max-w-[7rem] truncate rounded-md px-2 py-1 text-sm font-semibold tracking-tight outline-none focus-visible:ring-3 focus-visible:ring-ring/50 sm:px-2.5",
              i.name === current ? "bg-muted text-foreground" : "font-medium text-muted-foreground hover:text-foreground",
            )}
          >
            {i.display_name}
          </button>
        ))}
      </div>
      <Explainer name="instances" text="instances" />
    </div>
  );
}
