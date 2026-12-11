-- On 10 December 2026, between 23:11 and 23:30 UTC, the metrics job worked back
-- through 156 hours of 13 to 29 November that had never been computed. The
-- retention pass had just removed their snapshots, so 140 of them were written
-- as rows of zeros and the 16 that still had a snapshot were split by a cohort
-- list computed from an empty one. This puts those hours back to what they
-- were before: not computed. (The job no longer goes back past 72 hours, and
-- never computes an hour whose snapshot is gone: tape/metrics.py.)
--
-- Every statement is keyed on that run and is a no-op on any other database.

create temp table repair_hours on commit drop as
select (replace(replace(key, 'T', ' '), 'Z', ':00+00'))::timestamptz as hour, key
from runs
where job = 'metrics' and key < '2026-11-30'
  and started_at >= '2026-12-10 23:00:00+00' and started_at < '2026-12-10 23:45:00+00';

-- The standing series written at 00:00 UTC (coverage null) come from daily closes and are right; they stay.
delete from series s using repair_hours r where s.hour = r.hour and s.coverage is not null;
delete from top_positions t using repair_hours r where t.hour = r.hour;
delete from events
where kind in ('whale_flip', 'whale_entry', 'whale_net_move', 'funding', 'premium', 'liquidations')
  and time < '2026-11-30 00:00:00+00'
  and created_at >= '2026-12-10 23:00:00+00' and created_at < '2026-12-10 23:45:00+00';
delete from runs where job = 'metrics' and key in (select key from repair_hours);
delete from runs
where job = 'cohorts' and key < '2026-11-30'
  and finished_at >= '2026-12-10 23:00:00+00' and finished_at < '2026-12-10 23:45:00+00'
  and (meta ->> 'coverage')::double precision = 0;

-- The snapshot went from about 14,000 pairs to every known pair at 22:00 UTC on
-- 10 December. For a day after that, a position "appearing" between two hourly
-- snapshots and a 24h change in whale net measured the change of method
-- (config: events.rebase_at). Real-time events from the trade feed are not on
-- the hour and stay.
delete from events
where kind in ('whale_flip', 'whale_entry', 'whale_net_move')
  and time >= '2026-12-10 22:00:00+00' and time < '2026-12-11 22:00:00+00'
  and time = date_trunc('hour', time);
update series set value = null
where metric = 'whale_net_change' and hour >= '2026-12-10 22:00:00+00' and hour < '2026-12-11 22:00:00+00';

-- position_since (when each current position took its side) was emptied by the
-- same run. Rebuild it from the hourly snapshots still stored: the start of the
-- unbroken run of same-side snapshots that reaches the latest computed hour.
with latest as (select max(hour) as h from series where coverage is not null),
hrs as (
  select w.hour, row_number() over (order by w.hour) as rn
  from sweeps w, latest
  where w.finished_at is not null and not w.pruned
    and w.hour <= latest.h and w.hour > latest.h - interval '8 days'
),
cur as (
  select sn.address, sn.coin, sign(sn.size)::smallint as sg
  from snapshots sn, latest where sn.hour = latest.h
),
held as (
  select sn.address, sn.coin, h.rn
  from snapshots sn
  join hrs h on h.hour = sn.hour
  join cur c on c.address = sn.address and c.coin = sn.coin and c.sg = sign(sn.size)::smallint
),
islands as (
  select address, coin, rn, rn - row_number() over (partition by address, coin order by rn) as grp from held
),
spans as (select address, coin, min(rn) as r0, max(rn) as r1 from islands group by address, coin, grp),
last_span as (
  select sp.address, sp.coin, h.hour as since
  from spans sp join hrs h on h.rn = sp.r0
  where sp.r1 = (select max(rn) from hrs)
)
update position_since ps set since_hour = l.since
from last_span l
where ps.address = l.address and ps.coin = l.coin and l.since < ps.since_hour;
