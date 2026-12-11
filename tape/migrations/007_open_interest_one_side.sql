-- Every share on the tape is of open interest counted on one side, and coverage
-- is known longs over it. Hyperliquid's `openInterest` on these markets turned
-- out to be longs plus shorts: once every holder was read (10 December 2026),
-- known longs and known shorts each came to 0.500 of it in market after market,
-- and in 32,000 market-hours before that coverage had passed 0.52 five times.
-- So every share published so far is half of what its definition says, and
-- coverage could never reach the 98% the daily chart waits for.
--
-- From this migration on the metrics job divides the reported figure by two
-- (config: open_interest.sides). These statements put the rows already written
-- on the same footing, so no series steps at the change. market_hours.oi stays
-- as the API reported it.

update series set
  value = case
    when metric = 'oi_usd' then value / 2
    when metric in ('whale_net', 'whale_net_change', 'mid_net', 'small_net', 'bot_net', 'fresh_share',
                    'crowding', 'coverage', 'imbalance', 'liq_share') then value * 2
    else value end,
  coverage = coverage * 2
where coverage is not null;

update daily_series set
  value = case
    when metric = 'oi_usd' then value / 2
    when metric in ('whale_net', 'whale_net_change', 'mid_net', 'small_net', 'bot_net', 'fresh_share',
                    'crowding', 'coverage', 'imbalance', 'liq_share') then value * 2
    else value end,
  coverage = coverage * 2
where coverage is not null;
