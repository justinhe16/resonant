-- PER-373: cut the relay's disk IO. A full snapshot only when it changed, a light heartbeat
-- otherwise.
--
-- Each daemon pushed its full remote-tier snapshot every `relay.every_s` (60 s), and every
-- `relay_ingest` call rewrote `snapshot_latest.data` in full (~50-60 KB TOASTed) plus a history
-- row, though most pushes carried the same content as the one before. That was most of the
-- project's disk IO. The daemon now sends the full snapshot only when its content changed (a
-- hash that leaves out `taken_at` and `last_tick`) or every `relay.full_every_s` (600 s), and
-- calls `relay_heartbeat` on the ticks in between.
--
-- What changes:
--
--   public.snapshot_latest        + `last_tick timestamptz` (nullable; metadata only, no table
--                                 rewrite). Set by a heartbeat only: the daemon's loop tick at
--                                 the heartbeat's `taken_at`. It means something only while the
--                                 row's `taken_at` is newer than `data->>'taken_at'` (a heartbeat
--                                 came after the full snapshot); the page reads it then, so its
--                                 "loop stopped ticking" check keeps working between full pushes.
--   public.relay_heartbeat()      NEW. (p_token, p_taken_at, p_instance, p_last_tick). The token
--                                 is checked as relay_ingest does (relay_private.ingest_instance,
--                                 PT403). `p_taken_at` must be a time no more than 5 min in the
--                                 future (PT400), and `p_last_tick` null or the same (PT400). The
--                                 instance needs a `snapshot_latest` row already (PT409 without
--                                 one: the daemon then sends the full snapshot). Then it updates
--                                 that row's `taken_at`, `received_at` and `last_tick` only, when
--                                 `p_taken_at` is newer than the row's (a late heartbeat changes
--                                 nothing) and the row was not written in the last 10 s (the rate
--                                 limit: at most 6 writes a minute an instance, whatever a token
--                                 holder sends; a call inside the window changes nothing and
--                                 succeeds, so a retry whose first try landed is not an error).
--                                 No history row: nothing needs one a minute (below).
--   public.relay_status(token)    each instance's `taken_at` is the newer of its newest history
--                                 row's and its `snapshot_latest.taken_at` (which heartbeats move),
--                                 so the Fly checker's STALE_AFTER doesn't fire while heartbeats
--                                 arrive. Health and secrets still come from the newest history
--                                 row: a heartbeat means the content (health included) is what
--                                 the last full push said. The old top-level `taken_at` the same
--                                 way. Same token, errors and shape.
--
-- Why a heartbeat doesn't rewrite `data`: the UPDATE sets three fixed-size columns and leaves
-- `data` alone, so the new row version carries the same TOAST pointer and Postgres does not
-- copy the TOASTed value (heap_toast_insert_or_update keeps an unchanged external value); only
-- the ~100-byte main tuple is written. No indexed column changes (the only index is the primary
-- key, `instance`), so the update can be HOT. tests/test_supabase_sql.py checks the TOAST chunks
-- are untouched.
--
-- History (`public.snapshots`): a row per full push only, so about 6 an hour an instance instead
-- of 60. Its readers: relay_status (newest row's health and secrets, above) and the page's
-- fallback when `snapshot_latest` is empty (a whole schema-1 row only). Neither needs a row a
-- minute. relay_ingest is unchanged (its rate limit, retention and caps count history rows).
--
-- Deploy order: either. This file first is the usual way (docs/go-live.md step 15): an old
-- daemon keeps calling relay_ingest every minute and relay_status reads it as before. A new
-- daemon before this file gets 404 from the missing relay_heartbeat, sends the full snapshot in
-- the same tick and tries a heartbeat again after `full_every_s`. The page reads `last_tick`
-- only when the row has it.

-- --- the freshness column --------------------------------------------------------------------

alter table public.snapshot_latest add column last_tick timestamptz;

-- --- the daemon's light write path -----------------------------------------------------------

create function public.relay_heartbeat(
  p_token text,
  p_taken_at text,
  p_instance text default null,
  p_last_tick text default null
)
returns void
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  inst   text;
  t      timestamptz;
  lt     timestamptz;
  prev_t timestamptz;
  prev_r timestamptz;
begin
  inst := relay_private.ingest_instance(p_token, p_instance);

  begin
    t := p_taken_at::timestamptz;
  exception when others then
    t := null;
  end;
  if t is null or t > now() + interval '5 minutes' then
    raise exception 'relay: bad taken_at' using errcode = 'PT400';
  end if;

  if p_last_tick is not null then
    begin
      lt := p_last_tick::timestamptz;
    exception when others then
      lt := null;
    end;
    if lt is null or lt > now() + interval '5 minutes' then
      raise exception 'relay: bad last_tick' using errcode = 'PT400';
    end if;
  end if;

  select l.taken_at, l.received_at into prev_t, prev_r
    from public.snapshot_latest l
   where l.instance = inst;
  if not found then
    raise exception 'relay: no snapshot to refresh' using errcode = 'PT409';
  end if;

  -- A late heartbeat (an older or equal taken_at) or one inside the rate window: nothing to do.
  if prev_t >= t or prev_r > now() - interval '10 seconds' then
    return;
  end if;

  -- Three fixed-size columns; `data` (TOASTed) is not touched.
  update public.snapshot_latest l
     set taken_at = t, received_at = now(), last_tick = lt
   where l.instance = inst and l.taken_at < t;
end
$$;
revoke all on function public.relay_heartbeat(text, text, text, text)
  from public, anon, authenticated;
grant execute on function public.relay_heartbeat(text, text, text, text) to anon;

-- --- the Fly checker's read path -------------------------------------------------------------
-- The PER-315 function, but each `taken_at` is the newer of the history row's and the latest
-- row's (heartbeats move the latter).

create or replace function public.relay_status(token text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  want      bytea;
  instances jsonb;
  personal  jsonb;
begin
  select c.status_token_sha256 into want from relay_private.config c;
  if want is null or token is null or length(token) < 32
     or sha256(convert_to(token, 'UTF8')) <> want then
    raise exception 'relay: bad token' using errcode = '42501';
  end if;

  -- No snapshots at all: null, as before (the checker's "nothing pushed yet").
  if not exists (select 1 from public.snapshots) then
    return null;
  end if;

  -- Every instance with an ingest token, by name, with its newest history row (by taken_at,
  -- as the dashboard reads it); one that never pushed has taken_at null, no health and no
  -- secrets. PER-373: taken_at is the newer of that row's and the latest row's (a heartbeat).
  select coalesce(jsonb_agg(jsonb_build_object(
             'instance', k.instance,
             'taken_at', greatest(n.taken_at, l.taken_at),
             'health', coalesce(relay_private.status_health(n.data), '[]'::jsonb),
             'secrets', relay_private.status_secrets(n.data))
           order by k.instance), '[]'::jsonb)
    into instances
    from relay_private.ingest_tokens k
    left join lateral (
      select s.taken_at, s.data from public.snapshots s
       where s.instance = k.instance
       order by s.taken_at desc
       limit 1) n on true
    left join public.snapshot_latest l on l.instance = k.instance;

  -- The old top-level fields: `resonant`'s newest snapshot, for a checker from before.
  select jsonb_build_object('taken_at', greatest(s.taken_at,
                                                 (select l.taken_at from public.snapshot_latest l
                                                   where l.instance = 'resonant')),
                            'health', relay_private.status_health(s.data))
    into personal
    from public.snapshots s
   where s.instance = 'resonant'
   order by s.taken_at desc
   limit 1;

  -- No `resonant` row (a project where only another instance pushes): the old fields are
  -- still there, empty, so an old checker reads "nothing from personal", not a bad shape.
  return jsonb_build_object('instances', instances)
         || coalesce(personal, jsonb_build_object('taken_at', null, 'health', '[]'::jsonb));
end
$$;
revoke all on function public.relay_status(text) from public, anon, authenticated;
grant execute on function public.relay_status(text) to anon;
