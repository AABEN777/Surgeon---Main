-- 001_watch_events_signal_id.sql
--
-- watch_events was unique on (ca, event), so events belonged to a TOKEN.
-- A later signal on the same token inherited the earlier signal's TP, trail
-- and stop events, and those notifications and exits were skipped for it.
-- In the 24 Dec export, 1,762 of 1,818 repeat signals were on a token that
-- already had watch events.
--
-- This adds signal_id so events belong to one signal row. The code detects
-- whether the column exists and keeps the old behaviour until it does, so
-- the order of deploying code and running this migration does not matter.
--
-- NOT RUN. Apply it by hand in the Supabase SQL editor.

alter table watch_events
  add column if not exists signal_id bigint references signals (id);

drop index if exists watch_unique_idx;

-- One event per signal.
create unique index if not exists watch_unique_signal_idx
  on watch_events (signal_id, event)
  where signal_id is not null;

-- Rows written before the migration keep the old per-token uniqueness.
create unique index if not exists watch_unique_legacy_idx
  on watch_events (ca, event)
  where signal_id is null;

create index if not exists watch_signal_idx on watch_events (signal_id);

-- Refresh the PostgREST schema cache so the new column is visible.
notify pgrst, 'reload schema';
