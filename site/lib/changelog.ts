// Definition changes, newest first. Every change to a threshold in
// config/tape.yaml or a leg in config/universe.yaml gets a line here, so a
// series that moves for a definitional reason says so.

export const CHANGELOG: { date: string; change: string }[] = [
  {
    date: "2026-12-11",
    change:
      "Open interest is now counted on one side, as the definitions always said. Hyperliquid reports it on these " +
      "markets as longs plus shorts: once every holder was read, known longs and known shorts each came to 0.500 of " +
      "the reported figure in market after market. Every share of open interest published before this date (whale, " +
      "mid, small and bot net, fresh share, crowding, imbalance, liquidation share, coverage) was therefore half of " +
      "what its definition says, and open interest in USD was double. The stored series were rescaled by exactly " +
      "that factor, so nothing steps at this date; charts rendered earlier keep the old scale. Coverage could not " +
      "pass 50% before, which is why no daily chart was ever posted.",
  },
  {
    date: "2026-12-10",
    change:
      "The hourly snapshot now carries every known address. Since 8 November the hourly sweep had been running out of " +
      "request budget and covering about 14,000 of some 170,000 address-dex pairs, so coverage and every cohort " +
      "series from then to this date understate. The hourly series had also stopped at 7 December 19:00 UTC, and " +
      "the hours from 20:00 to 04:00 UTC had been missing since 13 November; the missing hours from 30 November on " +
      "were filled in afterwards from the same partial snapshots, and the earlier ones stay gaps. From this date " +
      "each hour re-reads the addresses that traded and carries the others forward, and the spare budget re-reads " +
      "everyone in turn. Coverage and the series step up at 22:00 UTC for that reason alone; the 24h change in whale " +
      "net is left empty and no whale events are raised from hourly snapshots for the day after it. Bots: holding time is " +
      "now matched within each UTC day and weighted by dollar size, and the rule reads finished UTC days. Stress " +
      "test: two listings of one name share a book, and the validation replay runs hour by hour and compares within " +
      "the market that fell; earlier replays no longer count toward the gate. Raw fills are kept 3 days and hourly " +
      "snapshots 8 days (the 15:00 ET snapshot of every day is kept).",
  },
  {
    date: "2026-11-05",
    change:
      "AI Leverage Map. New markets: xyz:KIOXIA and xyz:WDC join memory names; xyz:TSM, xyz:AVGO and xyz:MRVL join " +
      "silicon; new legs Optics (xyz:LITE, xyz:AAOI) and SpaceX / xAI (xyz:SPCX); xyz:MINIMAX and xyz:ZHIPU join labs. " +
      "Leg and complex series move from this hour for that reason alone. The sweep now stores account margin, and " +
      "order-book depth is collected every minute. New: the weekly stress test, the financing map, and the " +
      "one-asset regime, graph-against-market and deal-study series.",
  },
  {
    date: "2026-10-31",
    change:
      "Series start. Legs: neoclouds (xyz:CRWV, xyz:NBIS, xyz:IREN, io:NBIS), memory price (xyz:DRAM, io:DRAM), " +
      "memory names (xyz:MU, xyz:SKHX, xyz:SKHY, xyz:SMSN, xyz:SNDK, xyz:CXMT, io:SNDK), silicon (xyz:NVDA, xyz:AMD, " +
      "xyz:INTC, io:NVDA), compute ETFs (xyz:LYTE, xyz:NCLD), labs (xyz:ANT, io:OAI, io:ANTH). GPU-hour has no live " +
      "market. Starting thresholds: whales top 50, mid floor $25k, fresh under 30 days, bots over 200 fills a day " +
      "with a median hold under 10 minutes, posting coverage 98%.",
  },
];
