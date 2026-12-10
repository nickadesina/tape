-- The sweep stops re-reading every address every hour (Hyperliquid's rate limit
-- allows about 14,000 clearinghouseState calls an hour next to the rest of the
-- pipeline; the address set passed that in the first week).
--
-- A position changes size only when its holder trades, and the tape sees every
-- trade. So the tape keeps the latest state it read for every address, re-reads
-- an address when it has traded since, and rotates through the rest with the
-- budget left over. The hourly snapshot is a copy of that current state.

-- Table locks first, in the order the writers take them (fills, then snapshots,
-- accounts, address_dexes, sweeps), so this cannot deadlock with a running
-- shift or sweep; the seeding below then holds them for some seconds.

-- Nothing reads fills by address any more, and these two indexes were half the table's size.
drop index if exists fills_buyer_time;
drop index if exists fills_seller_time;

-- Each snapshot row says when it was read; a row older than its hour was carried forward.
alter table snapshots add column as_of timestamptz;
alter table accounts add column as_of timestamptz;

alter table address_dexes
  add column swept_at timestamptz,                       -- when this pair's state was last read
  add column notional double precision not null default 0;  -- its gross complex notional at that read

-- Pairs known at the snapshot (read at some point); `addresses` stays the number read for the hour.
alter table sweeps add column known int;
-- Set when retention has removed the hour's snapshot rows (tape/prune.py).
alter table sweeps add column pruned boolean not null default false;

create table positions (
  address text not null,
  coin text not null,
  dex text not null,
  size double precision not null,             -- signed, coin units, nonzero
  entry_px double precision,
  leverage double precision,
  liq_px double precision,
  margin_type text,
  margin_used double precision,
  position_value double precision,
  as_of timestamptz not null,                 -- when clearinghouseState was read
  primary key (address, coin)
);

create table account_state (
  address text not null,
  dex text not null,
  account_value double precision not null,
  cross_value double precision,
  margin_used double precision,
  cross_maintenance double precision,
  ntl_pos double precision,
  withdrawable double precision,
  margin_mode text not null,
  as_of timestamptz not null,
  primary key (address, dex)
);

-- Seed the current state from the last hour each pair was swept.
insert into positions (address, coin, dex, size, entry_px, leverage, liq_px, margin_type, margin_used, position_value, as_of)
select s.address, s.coin, d.dex, s.size, s.entry_px, s.leverage, s.liq_px, s.margin_type, s.margin_used,
       s.position_value, d.swept_hour
from address_dexes d
join snapshots s on s.hour = d.swept_hour and s.address = d.address and split_part(s.coin, ':', 1) = d.dex
where d.swept_hour is not null
on conflict do nothing;

insert into account_state (address, dex, account_value, cross_value, margin_used, cross_maintenance, ntl_pos,
                           withdrawable, margin_mode, as_of)
select a.address, a.dex, a.account_value, a.cross_value, a.margin_used, a.cross_maintenance, a.ntl_pos,
       a.withdrawable, a.margin_mode, d.swept_hour
from address_dexes d
join accounts a on a.hour = d.swept_hour and a.address = d.address and a.dex = d.dex
where d.swept_hour is not null
on conflict do nothing;

update address_dexes d set swept_at = d.swept_hour where d.swept_hour is not null;
update address_dexes d set notional = p.n
from (select address, dex, sum(abs(coalesce(position_value, 0))) as n from positions group by 1, 2) p
where p.address = d.address and p.dex = d.dex;

-- Rollups that let raw fills be pruned after a few days.
-- One row per address per UTC day (addresses with a handful of fills are left
-- out): how often it traded, and its round trips by holding time. hold_hist is
-- USD notional opened and closed inside the day, FIFO per market, bucketed by
-- seconds held (cohorts.HOLD_EDGES). Histograms add across days, so the
-- 7-day bot rule needs no raw fills.
create table address_fill_days (
  day date not null,
  address text not null,
  fills int not null,
  hold_hist double precision[] not null,
  primary key (day, address)
);

-- One row per market per hour: the traded range (the stress replay's lows).
create table fill_hours (
  coin text not null,
  hour timestamptz not null,
  low double precision not null,
  high double precision not null,
  fills int not null,
  volume_usd double precision not null,
  primary key (coin, hour)
);

-- The seeding above was the last query by address and hour.
drop index if exists snapshots_address_hour;
drop index if exists accounts_address_hour;

-- Replays made before the hour-by-hour method compared a 24-hour static
-- forecast with liquidations recorded for a fraction of holders.
alter table stress_replays add column method text not null default 'v1';
alter table stress_replays alter column method set default 'v2';

-- A metrics hour that keeps failing is skipped after a few attempts rather than blocking the queue.
alter table runs add column attempts int not null default 0;
