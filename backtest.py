"""
Backtest engine for the NSE calendar-entry momentum strategy.

Design goals:
  * Reuses the EXACT production logic (indicators.compute_snapshot,
    screener.apply_gates, screener.score) — the backtest and the live
    screener cannot drift apart.
  * Point-in-time: on each rebalance date, every indicator is computed only
    from candles up to that date. No lookahead.
  * Realistic frictions: per-side costs (STT + charges + slippage) and stop
    fills at the stop price, not the close.

Known limitations (be honest with yourself about these):
  * Fundamental gate is OFF by default and OPT-IN when enabled. Point-in-time
    scoring is real (not lookahead) -- run_backtest(fundamentals_history=...)
    uses xbrl_parser's known_as_of tagging (fundamentals_agent.build_
    fundamentals_history / score_asof) to only ever use filings that were
    actually public as of each rebalance date. Caveats that remain even with
    it on: PEG is unavailable (needs a live market price, which doesn't exist
    for a historical date); years reconstructed from summed quarters (see
    xbrl_parser.quarterly_summed_annual, needed once a symbol's history
    exceeds NSE's ~2-year primary-endpoint retention) can be missing some
    balance-sheet ratios, a pre-existing, documented limitation of that
    reconstruction, not something this feature introduces; and a same-day
    filing counts as "known" that day (~1 trading day of fuzziness, since
    filings land after market close).
  * The universe itself is today's list — stocks that crashed out of the
    index are missing (survivorship bias). Treat absolute returns as
    optimistic; RELATIVE comparisons (parameter sensitivity) are what this
    tool is for.

Usage:
    python backtest.py --synthetic  # verify mechanics, no Kite
    python backtest.py --years 3    # real data via Kite (cached)
    python backtest.py --years 5    # deep history (chunked Kite fetch)
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import os

import numpy as np
import pandas as pd

import config
import indicators
import mad_trail_strategy
import resistance_zones
import screener
import sector_universe

CACHE_DIR = "cache"
LONG_CACHE_DIR = os.path.join(CACHE_DIR, "long")

# ---------------------------------------------------------------------------
# MTF (Margin Trading Facility) -- opt-in leverage mode for run_backtest()
# (mtf_enabled/fixed_risk_amount/mtf_leverage_map params). OFF by default;
# every existing call/result is byte-identical unless explicitly turned on.
# Costs per Zerodha's published MTF fee schedule (2026); pledge/unpledge
# fees deliberately NOT modeled yet (would need per-buy-day lot tracking --
# this engine averages cost basis on top-ups, not per-lot -- skipped for
# now rather than approximated wrong).
# ---------------------------------------------------------------------------
MTF_DAILY_INTEREST_RATE = 0.0004    # 0.04%/day (Rs.40/lakh) on the FUNDED (borrowed) amount, from T+1
MTF_BROKERAGE_PCT = 0.003           # 0.3% per order...
MTF_BROKERAGE_CAP = 20.0            # ...or Rs.20, whichever is LOWER
MTF_SQUAREOFF_CHARGE = 50.0 * 1.18  # Rs.50 + 18% GST, per exit order
MTF_LEVERAGE_CSV = os.path.join("assets", "Zerodha - Approved Securities for MTF.csv")


def load_mtf_leverage_map(path: str = MTF_LEVERAGE_CSV) -> dict[str, dict]:
    """symbol -> {"margin_pct": ..., "leverage": ...} from Zerodha's own
    per-symbol MTF-eligible list (varies 2x-5x by stock, NOT a flat
    multiplier) -- covers the full F&O universe as of when this CSV was
    last refreshed. A symbol missing from this map (e.g. added to F&O
    after the CSV's snapshot) falls back to margin_pct=100 (no leverage,
    i.e. treated as a plain cash trade) in try_enter() below, rather than
    silently guessing a multiplier or erroring the whole run."""
    df = pd.read_csv(path)
    return {row["tradingsymbol"]: {"margin_pct": float(row["margin"]),
                                   "leverage": float(row["leverage"])}
           for _, row in df.iterrows()}


def _tz_naive(frame: pd.DataFrame) -> pd.DataFrame:
    """Kite's timestamps are tz-aware (IST); everything this module compares
    them against (cutoff dates, other cached frames) is tz-naive, so every
    fetch path needs this same normalization -- shared here rather than
    reimplemented per-function (load_candles_cached and
    load_long_history_cached both need it)."""
    if not frame.empty and frame.index.tz is not None:
        frame = frame.copy()
        frame.index = frame.index.tz_localize(None)
    return frame


# ---------------------------------------------------------------------------
# Data loading (Kite with on-disk daily cache, or synthetic)
# ---------------------------------------------------------------------------

def universe_for_backtest(start: dt.date, end: dt.date | None = None) -> list[str]:
    """config.UNIVERSE (today's F&O list minus the skip list) plus every
    stock that was in F&O at some point in [start, end] -- so a backtest
    has candles for past members too (run_backtest filters each day to
    that day's members). Just config.UNIVERSE if no history is built."""
    import fno_universe
    import state_db
    try:
        skipped = set(state_db.get_skipped_symbols())
    except Exception:
        skipped = set()
    return fno_universe.backtest_symbols(config.UNIVERSE, start, end or dt.date.today(),
                                         exclude=skipped)


def load_candles_cached(symbols: list[str], days: int,
                        end_date: dt.date | None = None,
                        progress_cb=None,
                        offline: bool = False) -> tuple[dict, pd.DataFrame]:
    """Fetch from Kite, caching each symbol as CSV (refreshed once per day).

    progress_cb(stage: str, frac: float), if given, is called once per
    symbol -- lets a caller (e.g. dashboard.py's background-job wrapper)
    show real progress through this step instead of an indeterminate
    spinner. Reserves the last 0-5% of frac for the benchmark fetch below.

    offline: when True, skips the live Kite fetch (and its 3-attempt
    retry/sleep dance) entirely and uses whatever's on disk regardless of
    whether it was written today, for symbols that have any cache at all --
    for local testing/analysis away from wherever the real Kite session
    lives (e.g. the VPS's daily login flow), where every single symbol
    would otherwise fail the live fetch and pay the full retry cost (a
    real 202-symbol x ~3 attempts x 2s sleep, ~20+ minutes, measured
    2026-08-09). Symbols with no cache at all still come back empty, same
    as the existing stale-cache-fallback path. False (default) reproduces
    the original online behavior exactly -- untouched for the real app.

    The cache-hit check only verifies the file was written today — it says
    nothing about whether the cached data's date range actually covers what
    THIS call asked for. A larger 'days' than what's cached needs a re-fetch;
    a smaller 'days' than what's cached (e.g. the user reruns the same day
    with a shorter lookback) needs the cached data trimmed down — otherwise
    a prior 3-year run's cache silently gets reused in full for a 1-year
    request. Both are handled by trimming to the requested window every time,
    regardless of whether the row above it was a cache hit or a fresh fetch.

    end_date: if given (and before today), simulate a specific historical
    window instead of always running up to today. Kite is still fetched/
    cached up to real today as usual (so the on-disk cache is reusable
    across different end_date choices) -- this just trims the top off
    afterwards, same as the existing bottom trim by `days`.
    """
    import kite_client
    os.makedirs(CACHE_DIR, exist_ok=True)
    today = dt.date.today().isoformat()
    cutoff = pd.Timestamp(dt.date.today() - dt.timedelta(days=days))
    end_ts = pd.Timestamp(end_date) if end_date else None
    _naive = _tz_naive

    out = {}
    n = len(symbols)
    for i, sym in enumerate(symbols):
        if progress_cb:
            progress_cb(f"Fetching {sym} ({i + 1}/{n})...", (i + 1) / n * 0.95)
        path = os.path.join(CACHE_DIR, f"{sym}.csv")
        df = None
        cached = None
        if os.path.exists(path):
            cached = _naive(pd.read_csv(path, index_col=0, parse_dates=True))
            is_fresh = cached.attrs.get("stamp") == today or _stamp(path) == today
            covers_range = not cached.empty and cached.index.min() <= cutoff
            if (is_fresh or offline) and covers_range:
                df = cached
        if df is None and offline:
            df = cached if cached is not None else pd.DataFrame()
        if df is None:
            import time
            fetched_fresh = False
            for attempt in range(3):
                try:
                    df = _naive(kite_client.fetch_daily_candles(sym, days))
                    fetched_fresh = True
                    break
                except Exception as e:
                    if attempt == 2:
                        # One flaky symbol shouldn't kill the whole batch --
                        # fall back to whatever's cached (even if stale/short)
                        # rather than crashing the entire multi-hour backtest
                        # data load over a single transient network blip.
                        print(f"[warn] {sym}: fetch failed after 3 attempts "
                             f"({e}); using stale cache if any, else empty")
                        df = cached if os.path.exists(path) else pd.DataFrame()
                    else:
                        time.sleep(2)
            if fetched_fresh and not df.empty:
                df.to_csv(path)
            time.sleep(0.35)
        sym_df = df[df.index >= cutoff] if not df.empty else df
        if end_ts is not None and not sym_df.empty:
            sym_df = sym_df[sym_df.index <= end_ts]
        out[sym] = sym_df
    if progress_cb:
        progress_cb("Fetching NIFTY benchmark...", 0.97)
    bpath = os.path.join(CACHE_DIR, "_NIFTY.csv")
    bench = None
    cached_bench = None
    if os.path.exists(bpath):
        cached_bench = _naive(pd.read_csv(bpath, index_col=0, parse_dates=True))
        is_fresh = _stamp(bpath) == today
        covers_range = not cached_bench.empty and cached_bench.index.min() <= cutoff
        if (is_fresh or offline) and covers_range:
            bench = cached_bench
    if bench is None and offline:
        bench = cached_bench if cached_bench is not None else pd.DataFrame()
    if bench is None:
        # Same retry + stale-cache-fallback resilience the per-symbol loop
        # above already has -- this was previously a bare call with no
        # fallback, so a single flaky/expired-token moment killed the whole
        # multi-hour data load even though every symbol's own fetch already
        # tolerated exactly that.
        import time
        for attempt in range(3):
            try:
                bench = _naive(kite_client.benchmark_candles(days))
                bench.to_csv(bpath)
                break
            except Exception as e:
                if attempt == 2:
                    print(f"[warn] NIFTY benchmark: fetch failed after 3 attempts "
                         f"({e}); using stale cache if any, else empty")
                    bench = cached_bench if cached_bench is not None else pd.DataFrame()
                else:
                    time.sleep(2)
    bench = bench[bench.index >= cutoff]
    if end_ts is not None and not bench.empty:
        bench = bench[bench.index <= end_ts]
    if progress_cb:
        progress_cb("Candles loaded", 1.0)
    return out, bench


def _stamp(path: str) -> str:
    return dt.date.fromtimestamp(os.path.getmtime(path)).isoformat()


def load_long_history_cached(symbols: list[str], min_days: int = 6100,
                             end_date: dt.date | None = None,
                             progress_cb=None) -> dict[str, pd.DataFrame]:
    """Deep daily history per symbol (~min_days=6100 -> ~16.7 years),
    cached separately from load_candles_cached()'s cache/{SYM}.csv --
    that cache is sized to whatever a single run's `days` window needs and
    gets FULLY re-fetched (all `days` worth) the moment it's a day stale,
    which is fine for a normal few-year backtest window but far too slow
    to do daily for 200+ symbols at 16-year depth.

    Only for the weekly/monthly confirmation gate (screener.apply_gates'
    weekly_monthly_gate_enabled), which needs deep history for its 200-bar
    weekly/monthly EMA lookbacks independent of whatever date range a
    given backtest run asked for -- see indicators._higher_tf_trend_ok.
    Every other backtest feature keeps using the run-scoped
    load_candles_cached(); this cache is never trimmed by a run's own
    `days`, so it only grows.

    end_date: the backtest run's own end date (None -> today, matching
    "Trailing years" mode which always runs through today). The cache is
    guaranteed fresh through at least this date -- explicit, not just
    incidental from always fetching to today -- and a custom `end_date`
    well in the past skips the fetch entirely once the cache already
    reaches it, even if real "today" has since moved on further.

    Once seeded (which does fetch through today -- Kite's API has no
    "as of a past date" fetch, and the extra rows are harmless, just
    sliced off by the caller's own point-in-time `.loc[:date]`), a stale
    cache fetches ONLY the days missing up to end_date and appends them
    (not a full min_days re-fetch) -- the whole point of a separate cache
    is to make this cheap on every subsequent day."""
    import time
    import kite_client
    os.makedirs(LONG_CACHE_DIR, exist_ok=True)
    target = end_date or dt.date.today()
    out = {}
    n = len(symbols)
    for i, sym in enumerate(symbols):
        if progress_cb:
            progress_cb(f"Long history {sym} ({i + 1}/{n})...", (i + 1) / n)
        path = os.path.join(LONG_CACHE_DIR, f"{sym}.csv")
        cached = None
        if os.path.exists(path):
            cached = _tz_naive(pd.read_csv(path, index_col=0, parse_dates=True))
        if cached is not None and not cached.empty:
            gap_days = (target - cached.index.max().date()).days
            if gap_days <= 0:
                out[sym] = cached
                continue
            try:
                # Kite always fetches through real today regardless of
                # `days`, so this naturally reaches target (target <=
                # today always, since a run's end_date can't be future).
                delta = _tz_naive(kite_client.fetch_daily_candles(sym, gap_days + 5))
                delta = delta[delta.index > cached.index.max()]
                combined = cached if delta.empty else pd.concat([cached, delta]).sort_index()
                combined.to_csv(path)
                out[sym] = combined
            except Exception as e:
                print(f"[warn] {sym}: long-history incremental fetch failed "
                     f"({e}); using stale cache ({gap_days}d behind)")
                out[sym] = cached
        else:
            try:
                full = _tz_naive(kite_client.fetch_daily_candles(sym, min_days))
                if not full.empty:
                    full.to_csv(path)
                out[sym] = full
            except Exception as e:
                print(f"[warn] {sym}: long-history seed fetch failed ({e}); skipping")
                out[sym] = pd.DataFrame()
        time.sleep(0.35)
    if progress_cb:
        progress_cb("Long history loaded", 1.0)
    return out


def make_synthetic_universe(n_symbols: int = 30, n_days: int = 900,
                            seed: int = 3) -> tuple[dict, pd.DataFrame]:
    """Synthetic market with momentum autocorrelation baked in, plus a few
    long-base-then-rally stocks for price-pattern diversity — used to verify
    engine mechanics without needing a live Kite connection."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end=dt.date.today(), periods=n_days)

    def ohlcv(close):
        noise = 1 + np.abs(rng.normal(0, 0.006, len(close)))
        return pd.DataFrame({
            "open": close * (1 + rng.normal(0, 0.002, len(close))),
            "high": close * noise,
            "low": close / noise,
            "close": close,
            "volume": rng.integers(2e5, 9e5, len(close)).astype(float),
        }, index=dates)

    candles = {}
    for i in range(n_symbols):
        # persistent drift regime -> creates real momentum
        drift = rng.choice([-0.0008, 0.0002, 0.0012], p=[0.3, 0.4, 0.3])
        rets = rng.normal(drift, 0.016, n_days)
        # regime shift halfway for some names
        if rng.random() < 0.5:
            rets[n_days // 2:] += rng.choice([-0.001, 0.001])
        candles[f"SYM{i:02d}"] = ohlcv(100 * np.cumprod(1 + rets))

    # three extra long-base-then-rally stocks, for price-pattern diversity
    for j in range(3):
        peak = 200
        c = np.concatenate([
            np.linspace(100, peak, 250),
            peak * (0.75 + 0.1 * np.sin(np.linspace(0, 9, n_days - 350)))
            + rng.normal(0, 1.5, n_days - 350),
            np.linspace(peak * 0.98, peak * 1.18, 100),
        ])
        candles[f"BRK{j}"] = ohlcv(c + rng.normal(0, 0.5, n_days))

    bench_rets = rng.normal(0.00035, 0.009, n_days)
    bench = ohlcv(100 * np.cumprod(1 + bench_rets))
    return candles, bench


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class Position:
    symbol: str
    qty: int
    entry_price: float
    stop: float
    entry_date: pd.Timestamp
    highest_close: float = 0.0
    sector: str | None = None
    # MTF-only fields (see run_backtest()'s mtf_enabled param) -- 0.0/False
    # for every plain-cash position, so dataclasses.asdict(t) on a Trade
    # (which has none of these) and every existing non-MTF code path stay
    # exactly as they were.
    mtf: bool = False
    funded_amount: float = 0.0   # broker-funded (borrowed) portion of this position's exposure
    mtf_interest_paid: float = 0.0  # running total, for reporting only
    # Set once at the FIRST entry, for every position (MTF or not) --
    # frozen regardless of later top-ups (which blend entry_price) or a
    # trailing stop (which ratchets `stop`). See run_backtest()'s
    # mtf_topup_enabled param: R-multiple for the top-up trigger is
    # always measured against this original risk, not a moving target.
    original_entry_price: float = 0.0
    initial_risk: float = 0.0
    mtf_topup_count: int = 0
    mtf_topup_last_r: float = 0.0


@dataclasses.dataclass
class Trade:
    symbol: str
    entry_date: pd.Timestamp
    exit_date: pd.Timestamp
    entry_price: float
    exit_price: float
    qty: int
    reason: str
    sector: str | None = None
    # MTF-only (see run_backtest()'s mtf_enabled param), 0.0 for every
    # plain-cash trade. entry_price/exit_price already have MTF brokerage
    # + the square-off charge baked in (same convention cost_bps uses),
    # so `pnl` below already nets those out -- mtf_interest_paid is
    # reported here purely for cost transparency (it was already deducted
    # from cash day-by-day as it accrued, so it's already reflected in
    # the equity curve; it is NOT additionally subtracted from `pnl`).
    mtf_interest_paid: float = 0.0

    @property
    def pnl(self):
        return (self.exit_price - self.entry_price) * self.qty

    @property
    def ret_pct(self):
        return (self.exit_price / self.entry_price - 1) * 100

    @property
    def holding_days(self):
        return (self.exit_date - self.entry_date).days


def rank_universe_asof(candles: dict, bench: pd.DataFrame,
                       date: pd.Timestamp, cfg: dict,
                       fundamentals_history: dict | None = None,
                       score_cache: dict | None = None,
                       sector_candles: dict | None = None,
                       sector_membership: dict | None = None,
                       long_candles: dict | None = None,
                       precomputed: dict | None = None,
                       precomputed_pivots: dict | None = None,
                       precomputed_mad: dict | None = None,
                       precomputed_weekly_monthly: dict | None = None,
                       precomputed_weekly_monthly_ok: dict | None = None) -> pd.DataFrame:
    """Point-in-time ranking: identical pipeline to the live screener, fed
    only data up to `date`. Fundamental gate is off by default (fundamentals_
    history=None reproduces that exactly); pass a fundamentals_history dict
    (fundamentals_agent.build_fundamentals_history) to turn it on with a real
    point-in-time score (fundamentals_agent.score_asof), not lookahead.

    sector_candles/sector_membership: optional, from sector_universe.
    sector_membership_and_candles() -- both None
    (default) means no "sector_rs" column ever gets attached, so
    screener.score()'s sector-bonus guard never fires (byte-identical to
    before this feature existed).

    long_candles: optional, from load_long_history_cached() -- deep
    (~16-year) per-symbol history for the weekly/monthly confirmation
    gate's 200-bar EMA lookbacks, independent of however short `candles`
    is for this particular run. None (default) means weekly/monthly
    indicators fall back to whatever's in `candles` itself (see
    indicators.compute_snapshot), same as before this existed.

    precomputed: optional, {symbol: DataFrame} from run_backtest()'s
    one-time indicators.precompute_daily_series() call -- avoids
    recomputing ema/atr/rsi/macd from scratch inside `sliced` on every
    single call to this function (i.e. every rebalance day). None
    (default, and always the case for live callers today) means
    compute_snapshot recomputes them directly, exactly as before this
    param existed -- correct either way, this only changes speed.

    precomputed_pivots: optional, {symbol: DataFrame} from run_backtest()'s
    one-time resistance_zones.precompute_pivots() call over long_candles --
    turns on the overhead-resistance score tilt (config.STRATEGY[
    "resistance_zone_weight"], 0 by default). None (default) means no
    "resistance_clearance" column ever gets attached, so screener.score()'s
    guard for it never fires (byte-identical to before this feature
    existed).

    precomputed_weekly_monthly: optional, {symbol: (weekly_full,
    monthly_full)} from run_backtest()'s one-time indicators.
    precompute_weekly_monthly_bars() call over long_candles -- passed
    through to screener.build_technical_table() to speed up the weekly/
    monthly confirmation gate (see that function and indicators.
    weekly_above_ema's docstrings). None (default) reproduces the
    original full-resample-every-call behavior exactly -- correct either
    way, this only changes speed.

    precomputed_weekly_monthly_ok: optional, {symbol: (weekly_ok, monthly_ok)}
    from indicators.precompute_weekly_monthly_trend_ok() -- the fully
    vectorized, resample-free fast path (see its own docstring). Takes
    priority over precomputed_weekly_monthly above when both are given --
    a plain daily-indexed lookup instead of even the reduced per-call
    resample _fast_higher_tf_close does, profiled (2026-08-30) at ~66% of
    a gate-enabled backtest's total runtime from pandas.resample()'s own
    per-call frequency-inference overhead alone. Verified byte-identical
    to the slow path after fixing compute_snapshot to thread cfg's ema_
    slow/ema_fast through consistently. None (default) falls through to
    precomputed_weekly_monthly's own path unchanged."""
    sliced = {s: df.loc[:date] for s, df in candles.items()
              if not df.empty and date in df.index}
    bench_slice = bench.loc[:date]
    long_sliced = None
    if long_candles is not None:
        long_sliced = {s: df.loc[:date] for s, df in long_candles.items()
                       if not df.empty}
    precomputed_rows = None
    if precomputed is not None:
        precomputed_rows = {s: precomputed[s].loc[date] for s in sliced
                            if s in precomputed and date in precomputed[s].index}
    tech = screener.build_technical_table(sliced, bench_slice, cfg=cfg, long_candles=long_sliced,
                                          precomputed=precomputed_rows,
                                          precomputed_weekly_monthly=precomputed_weekly_monthly,
                                          precomputed_weekly_monthly_ok=precomputed_weekly_monthly_ok,
                                          precomputed_mad=precomputed_mad)
    if tech.empty:
        return tech
    fundamentals = None
    if fundamentals_history is not None:
        import fundamentals_agent
        fundamentals = fundamentals_agent.score_asof(fundamentals_history, date, score_cache)
    if sector_candles is not None and sector_membership is not None:
        sector_rank = sector_universe.sector_rs_asof(
            sector_candles, bench_slice, date, cfg["sector_rs_lookback_days"])
        tech["sector_rs"] = [
            sector_universe.stock_sector_rs(sym, sector_membership, sector_rank)
            for sym in tech.index]
        # BACKTEST-ONLY (for now), off by default -- top_sector/sector_group
        # are always attached whenever sector data is given (cheap, and
        # needed by the per-sector position cap in run_backtest()'s
        # buy-fill step even for HELD symbols that may not pass all_gates
        # this month); the gate itself (restricting entries to the top-N
        # currently strongest GROUPS) only fires when explicitly enabled.
        #
        # sector_group (not the raw top_sector) is what the gate/cap
        # actually use -- several tracked indices are overlapping cuts of
        # the same real industry (e.g. 4 healthcare-flavored ones), so
        # capping by raw index name still let a real test portfolio end up
        # 100% one industry (see sector_universe.SECTOR_INDUSTRY_GROUPS).
        # Grouping the RS ranking itself (not just relabeling each stock's
        # raw winner) so "top N sectors" means top N GROUPS, each
        # represented by its own strongest member index.
        tech["top_sector"] = [
            sector_universe.stock_top_sector(sym, sector_membership, sector_rank)
            for sym in tech.index]
        tech["sector_group"] = tech["top_sector"].apply(
            lambda s: sector_universe.industry_group(s) if s else s)
        if cfg.get("sector_diversification_enabled", False):
            top_n = cfg.get("top_n_sectors", 3)
            # BACKTEST-ONLY (for now), off by default -- an alternative to
            # ranking sectors on raw RS alone. Composite of RS + 52-week-
            # high proximity + breadth (see sector_universe.
            # sector_composite_score's docstring for the research behind
            # each component). Breadth needs each stock's OWN pre-sector
            # gate status, so this calls apply_gates() once here (before
            # sector_diversify_ok exists in `tech`, so it's genuinely
            # "gates other than the sector filter," not circular) purely
            # to get that -- a second, real apply_gates() call still runs
            # below with sector_diversify_ok attached for the actual
            # result.
            if cfg.get("sector_composite_score_enabled", False):
                pre_gates = screener.apply_gates(tech, fundamentals=fundamentals, cfg=cfg)
                breadth = sector_universe.sector_breadth(sector_membership, pre_gates["all_gates"])
                composite = sector_universe.sector_composite_score(
                    sector_rank, sector_candles, date, breadth)
                group_rank = composite.groupby(
                    composite.index.to_series().apply(sector_universe.industry_group)).max()
            else:
                group_rank = sector_rank.groupby(
                    sector_rank.index.to_series().apply(sector_universe.industry_group)).max()
            top_group_names = set(group_rank.sort_values(ascending=False).head(top_n).index)
            tech["sector_diversify_ok"] = tech["sector_group"].isin(top_group_names)
    # BACKTEST-ONLY (for now), off by default -- overhead-resistance score
    # tilt (see resistance_zones.py). Only attached when the caller passed
    # precomputed pivots AND the weight is on, so this is a no-op (column
    # absent, screener.score()'s guard never fires) for every other run,
    # same pattern as sector_rs above.
    if precomputed_pivots is not None and cfg.get("resistance_zone_weight", 0.0):
        tech["resistance_clearance"] = [
            resistance_zones.resistance_clearance_asof(
                precomputed_pivots[sym], float(tech.loc[sym, "price"]), date,
                lookback_years=cfg.get("resistance_zone_lookback_years", 5.0),
                tolerance_pct=cfg.get("resistance_zone_cluster_tolerance_pct", 0.03),
                search_pct=cfg.get("resistance_zone_search_pct", 0.20))
            if sym in precomputed_pivots else None
            for sym in tech.index]
    gated = screener.apply_gates(tech, fundamentals=fundamentals, cfg=cfg)
    return screener.score(gated, cfg)


def _apply_sector_cap(ordered_syms: list[str], positions: dict, ranked: pd.DataFrame,
                      cfg: dict) -> list[str]:
    """Filters an already score-sorted list of NEW-entry candidates,
    dropping any symbol whose sector_group (see rank_universe_asof -- the
    industry-grouped counterpart to the raw top_sector, e.g. "Healthcare"
    covers 4 overlapping raw sector indices) is already at
    cfg['max_positions_per_sector'] -- counting currently held positions
    plus higher-ranked symbols earlier in this same list as they get
    greedily reserved, so the cap is enforced across the whole day's fill,
    not just per-candidate in isolation. Grouping (not the raw index name)
    is what makes this actually prevent single-industry concentration --
    capping by raw name alone still let a real test portfolio end up 100%
    healthcare-themed, since each of the 4 healthcare-flavored indices got
    its own independent allowance. Never touches already-HELD positions (a
    full sector doesn't force an exit, only blocks new entries) -- callers
    pass held positions separately for top-ups. No-op (returns the input
    unchanged) when the feature is off or sector_group data isn't
    available, e.g. no sector data was fetched this run."""
    if not cfg.get("sector_diversification_enabled", False) or ranked.empty \
            or "sector_group" not in ranked.columns:
        return ordered_syms
    max_per_sector = cfg.get("max_positions_per_sector", 3)
    sector_counts: dict[str, int] = {}
    for sym in positions:
        if sym in ranked.index:
            sec = ranked.loc[sym, "sector_group"]
            if sec:
                sector_counts[sec] = sector_counts.get(sec, 0) + 1
    kept = []
    for sym in ordered_syms:
        sec = ranked.loc[sym, "sector_group"] if sym in ranked.index else None
        if sec and sector_counts.get(sec, 0) >= max_per_sector:
            continue
        kept.append(sym)
        if sec:
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
    return kept


def _mad_stop_cfg(cfg: dict) -> dict:
    """Thin alias -- the actual mapping now lives in mad_trail_strategy.
    cfg_from_strategy() so indicators.compute_snapshot() and live_
    rebalance.py's stop ratchet (both wired in later, neither of which can
    import backtest.py without a circular import) can share it too."""
    return mad_trail_strategy.cfg_from_strategy(cfg)


def _initial_stop(entry_price: float, atr_now: float, cfg: dict, sym: str, date,
                  get_mad) -> float:
    """Explicit request ("MAD-stop on/off... its own parameters editable"):
    when cfg['mad_stop_enabled'], the MAD volatility trail's own one-sided
    ratcheting lower band becomes the stop outright whenever it's a
    sensible support (bull MAD-regime, sitting below entry) -- falls back
    to the plain ATR stop otherwise (e.g. the stock's own MAD trail isn't
    in a bull regime, or the band is missing/above price), so every entry
    always gets SOME stop. Mirrors the standalone A/B test in scripts/
    run_ema_stop_backtest_local.py's blended_stop-adjacent mad_stop logic,
    verified there to raise CAGR (33.82%->36.98%) and shrink max drawdown
    at the same time on a 5.6yr backtest.

    get_mad: run_backtest()'s _get_mad() lazy-cache getter (or None) --
    called only here, i.e. only for symbols actually about to be
    entered, not the whole universe."""
    atr_stop = entry_price - cfg["atr_stop_multiple"] * atr_now
    if not cfg.get("mad_stop_enabled", False) or get_mad is None:
        return atr_stop
    mad = get_mad(sym)
    m = mad.loc[date] if mad is not None and date in mad.index else None
    if m is not None and m["regime"] == 1 and not pd.isna(m["lower"]) and m["lower"] < entry_price:
        return float(m["lower"])
    return atr_stop


def _long_regime_bench(bench: pd.DataFrame, cfg: dict) -> pd.DataFrame | None:
    """NIFTY 50 history reaching cfg["history_days"] further back than
    `bench` itself -- the same lookback live_rebalance gives its own regime
    EMA. None when it can't be fetched, or when it doesn't match `bench`
    on the overlapping dates (synthetic data, a different index)."""
    try:
        import kite_client
        first = pd.Timestamp(bench.index[0]).date()
        days = (dt.date.today() - first).days + int(cfg.get("history_days", 1200))
        long_b = kite_client.benchmark_candles(days)
    except Exception:
        return None
    if long_b is None or long_b.empty:
        return None
    long_b = _tz_naive(long_b)
    lb = long_b["close"].groupby(long_b.index.normalize()).last()
    sb = _tz_naive(bench)["close"]
    sb = sb.groupby(sb.index.normalize()).last()
    common = lb.index.intersection(sb.index)
    if len(common) < 20 or float(((lb[common] / sb[common]) - 1).abs().median()) > 0.001:
        return None
    return long_b


def _regime_above_series(bench: pd.DataFrame, cfg: dict,
                         regime_bench: pd.DataFrame | None = None) -> pd.Series:
    """bench close > its regime_ema_period EMA, one bool per bench row.

    The EMA is computed over a LONG NIFTY history (regime_bench, else
    _long_regime_bench), not just the backtest's own bench window: an
    EMA200 seeded only ~1.4 years back hasn't converged. Live 2026-11-04,
    NIFTY closed at 23,960.6 -- live's EMA (1,200 days of history) was
    23,904.6 (above, full slots), the backtest's (history from Jun 2025)
    23,960.7 (below by 0.1, half slots), so the backtest bought a day late.
    Falls back to bench itself when no long history is available."""
    period = cfg.get("regime_ema_period", 200)
    fallback = bench["close"] > indicators.ema(bench["close"], period)
    src = regime_bench if regime_bench is not None else _long_regime_bench(bench, cfg)
    if src is None or src.empty:
        return fallback
    src = _tz_naive(src)
    above = (src["close"] > indicators.ema(src["close"], period))
    by_day = above.groupby(above.index.normalize()).last()
    bench_days = _tz_naive(bench).index.normalize()
    vals = [bool(by_day[d]) if d in by_day.index else bool(fb)
            for d, fb in zip(bench_days, fallback.values)]
    return pd.Series(vals, index=bench.index)


def run_backtest(candles: dict, bench: pd.DataFrame,
                 cfg: dict | None = None,
                 initial_capital: float = 1_000_000,
                 cost_bps: float = 0.0,
                 rebalance: str = "MS",
                 warmup_days: int = 260,
                 verbose: bool = False,
                 fundamentals_history: dict | None = None,
                 sector_candles: dict | None = None,
                 sector_membership: dict | None = None,
                 long_candles: dict | None = None,
                 start_date: dt.date | None = None,
                 progress_cb=None,
                 precomputed_pivots: dict | None = None,
                 track_daily_positions: bool = False,
                 mtf_enabled: bool = False,
                 fixed_risk_amount: float | None = None,
                 mtf_risk_pct: float | None = None,
                 mtf_equal_weight: bool = False,
                 mtf_leverage_map: dict | None = None,
                 mtf_leverage_utilization: float = 1.0,
                 mtf_leverage_top_n: int | None = None,
                 mtf_regime_gated: bool = False,
                 mtf_regime_below_utilization: float = 0.0,
                 mtf_regime_above_utilization: float = 0.5,
                 mtf_topup_enabled: bool = False,
                 mtf_topup_r_multiple: float = 1.0,
                 mtf_topup_pct: float = 0.20,
                 mtf_topup_repeat: bool = False,
                 regime_bench: pd.DataFrame | None = None,
                 rerank_on_open_slot: bool = True,
                 universe_asof="auto") -> dict:
    """Monthly-rebalanced long-only backtest.

    regime_bench: optional long NIFTY 50 history for the regime filter's
    EMA; None fetches one (see _regime_above_series) and falls back to
    `bench` if that isn't possible.

    rerank_on_open_slot (default True): on a non-rebalance day with a free
    slot, re-rank the universe and fill from that day's ranking, as the
    live daily run does. False reproduces the old fill-from-last-
    rebalance's-list behaviour.

    universe_asof: callable(date) -> set of symbols in F&O that day, or
    None. "auto" (default) uses fno_universe.members_asof (the weekly
    bhavcopy history, if built); None disables the filter. Load candles
    for fno_universe.backtest_symbols(...) so past members are present.

    track_daily_positions: off by default, zero cost when off. When True,
    the return dict's "daily_positions" is a long-format DataFrame (one
    row per open position per trading day, same columns as the existing
    end-of-run "open_positions" snapshot plus a leading `date` column) --
    lets a caller answer "what was open, at what unrealized P&L, on
    arbitrary date X" for any X in the simulated range, not just the
    final date. Reuses the same _price_asof() the daily mark-to-market
    step already computes, so this is a pure by-product of bookkeeping
    already happening every day, not a second pass over the data.

    precomputed_pivots: optional, {symbol: DataFrame} -- if omitted but
    long_candles and cfg["resistance_zone_weight"] are both set, this is
    computed internally (once per symbol, from long_candles) via
    resistance_zones.precompute_pivots(); pass it explicitly only to reuse
    pivots already computed elsewhere. None with the weight off (default)
    means the overhead-resistance score tilt never activates, byte-
    identical to before this feature existed.

    start_date: clamps the actual simulated/traded date range to >= this
    date, on top of (not instead of) the warmup_days skip below -- the
    warmup skip alone only approximately lands near a caller's intended
    start (it depends on exactly how much candle history was fetched),
    so a caller asking for e.g. "2025-01-01 to 2025-06-30" could
    otherwise see real trades dated weeks before 2025-01-01. None
    (default) reproduces the original behavior exactly -- warmup_days
    alone decides where the simulation starts, as before this existed.

    cost_bps defaults to 0 -- Zerodha charges no brokerage on equity
    delivery (CNC). Statutory costs (STT, stamp duty, exchange/SEBI
    charges) still apply in reality (~5-7 bps round trip) and aren't
    broker-specific; pass a non-zero cost_bps (e.g. via --cost-bps on the
    CLI) to model them back in for a more conservative backtest. Fully
    orthogonal to mtf_enabled below -- MTF's own costs are added on top
    of whatever cost_bps you pass, not a replacement for it.

    mtf_enabled (False by default -- every existing call/result is
    byte-identical unless explicitly turned on): switches sizing and
    cost accounting to Zerodha's Margin Trading Facility model instead
    of plain cash CNC.
      - Position sizing: pass EXACTLY ONE of fixed_risk_amount (a flat
        rupee risk per trade, e.g. 3000 -- stays constant regardless of
        account size, so compounding capital doesn't grow position size
        the way screener.position_size() does) or mtf_risk_pct (e.g.
        0.3 -- risks that % of CURRENT total equity each trade, same
        compounding behavior as screener.position_size()'s risk_per_
        trade_pct, just computed independently of it since MTF may want
        its own risk %). Both ultimately size via screener.fixed_risk_
        position_size(risk_amount, price, stop) -- mtf_risk_pct just
        computes a fresh risk_amount = equity_now * mtf_risk_pct / 100
        immediately before each entry instead of using one fixed
        number for the whole run. A third option, mtf_equal_weight,
        sizes off CAPITAL instead of risk -- same idea as screener.
        capital_position_size()/advanced_equal_weight_sizing (each of
        up to max_positions slots gets ~equity/max_positions), except
        that amount is deployed as the MARGIN deposit and then
        leveraged up to its symbol's own real exposure (margin_budget /
        (margin_pct/100)) -- i.e. "put 10% of equity down, control
        ~10%/margin_pct of equity in stock", not "risk 10% if stopped
        out". This is the one to use to compare against a baseline run
        with advanced_equal_weight_sizing/capital_equal_weight_sizing
        on -- same per-slot capital commitment, MTF adds the leverage
        on top instead of changing the sizing philosophy entirely the
        way fixed_risk_amount/mtf_risk_pct do. Exactly one of
        fixed_risk_amount / mtf_risk_pct / mtf_equal_weight is required
        when mtf_enabled=True.
      - Per-symbol leverage/margin% comes from mtf_leverage_map (symbol
        -> {"margin_pct","leverage"}, defaults to load_mtf_leverage_map()
        reading assets/Zerodha - Approved Securities for MTF.csv if not
        passed explicitly) -- Zerodha's real per-stock multiplier (2x-5x
        as of this CSV's snapshot), NOT a flat leverage figure. A symbol
        missing from the map falls back to margin_pct=100 (no leverage).
      - mtf_leverage_utilization (1.0 = full eligible leverage, the
        default -- byte-identical to before this existed): linearly
        interpolates each symbol's EFFECTIVE leverage between 1x (0.0)
        and its full Zerodha-eligible leverage (1.0) -- e.g. 0.5 with a
        4x-eligible stock uses 2.5x (halfway from 1x to 4x), not 2x.
        Exists because maxing out real per-stock leverage on every slot
        compounds fast but with a proportionally amplified drawdown AND
        this engine does not model margin calls/forced liquidation --
        real MTF accounts get force-squared-off by the broker if equity
        falls too far relative to leveraged exposure, well before a
        backtest's own stop-loss would exit, so a full-leverage backtest
        number can overstate what's actually survivable in practice.
        Dialing this down is a way to explore a more realistic risk
        level without margin-call simulation.
      - mtf_leverage_top_n (None = every position eligible, the default):
        an alternative to leverage_utilization for spreading risk --
        instead of using LESS leverage on EVERY position, use FULL
        leverage but only on the N best-scored NEW entries each fill
        (simple-greedy-path only, matches its own score-descending fill
        order -- sym_rank is that loop's 0-indexed position). Positions
        beyond the Nth still open (unleveraged, margin_pct=100) rather
        than being skipped -- concentrates leverage on your highest-
        conviction picks instead of diluting it uniformly. A decision
        made ONCE at entry (not re-evaluated as scores/ranks shift for
        already-open positions). Combinable with mtf_leverage_
        utilization (applies utilization only within the leveraged N).
      - mtf_regime_gated (False by default): ties leverage utilization
        to NIFTY 50's own regime -- same close-vs-EMA(cfg[regime_ema_
        period], default 200) signal regime_filter_enabled uses,
        computed independently of that flag so this works without it.
        At each entry, uses mtf_regime_below_utilization (default 0.0
        -- NO leverage, plain 1x margin) when NIFTY is below its
        regime EMA that day, or mtf_regime_above_utilization (default
        0.5 -- half of each symbol's eligible leverage) when above.
        Overrides mtf_leverage_utilization's fixed value with this
        regime-dependent one (don't pass both -- regime wins); still
        composes with mtf_leverage_top_n (the regime-derived
        utilization only applies within the leveraged N, same as a
        fixed utilization would). A DIFFERENT decision than
        regime_filter_enabled's own (that caps how many NEW positions
        may open in a bad regime; this instead lets every position
        open but sizes its leverage, not its count, off the regime) --
        the two are independent and may be combined.
      - mtf_topup_enabled (False by default): a DIFFERENT thing from all
        the above -- instead of leveraging the INITIAL entry, entries
        stay on whatever sizing this run would otherwise use (leave
        fixed_risk_amount/mtf_risk_pct/mtf_equal_weight all unset/False
        to keep entries on the plain baseline sizing, e.g. the current
        advanced_equal_weight_sizing/capital_equal_weight_sizing config
        -- pyramiding onto an already-CNC position with an MTF-funded
        add-on), and instead adds an MTF-funded TOP-UP once a position
        both (a) has an unrealized gain of >= mtf_topup_r_multiple
        (default 1.0, i.e. "R") times its ORIGINAL entry-to-stop risk
        (frozen at first entry -- Position.initial_risk/original_entry_
        price, unaffected by any later top-up's blended entry_price or
        a trailing stop's ratcheting), AND (b) is still in the current
        top-max_positions ranked candidate set (current_candidate_syms,
        refreshed each rebalance -- membership is checked as of the
        MOST RECENT rebalance, not re-ranked daily). The top-up adds
        mtf_topup_pct (default 0.20 = 20%) MORE SHARES on top of the
        position's CURRENT qty, funded via MTF at that symbol's own
        leverage (blended into entry_price the same weighted-average
        way top_up_position() already works; the position becomes
        Position.mtf=True from that point on, so it starts accruing
        interest on just the added funded_amount, not the original
        plain-cash shares). mtf_topup_repeat (False by default) decides
        whether this can fire again at each FURTHER R gained (2R, 3R,
        ...) as long as it's still top-ranked each time, or only ONCE
        per position at its first qualifying R. Composes with mtf_
        leverage_utilization/mtf_regime_gated (both apply to the top-up
        itself, same as they would to an entry). Requires mtf_enabled=
        True; does not itself require any of fixed_risk_amount/
        mtf_risk_pct/mtf_equal_weight to be set.
      - cash is only debited the MARGIN portion at entry (not the full
        exposure); the broker-funded remainder (Position.funded_amount)
        is a running debt, repaid from proceeds at exit, and accrues
        MTF_DAILY_INTEREST_RATE (0.04%/day) from the day AFTER entry
        until exit (inclusive) -- see the daily loop's own "MTF interest
        accrual" step. The equity curve nets this debt out correctly
        (mark-to-market = cash + open positions' full exposure value -
        their outstanding funded_amount), so leverage shows its real P&L
        amplification without a phantom equity inflation from the
        borrowed portion.
      - MTF brokerage (min(Rs.20, 0.3%) per order) and a Rs.50+18%GST
        square-off charge (on exit only) are deducted from cash directly
        at entry/exit -- baked into Trade.entry_price/exit_price the same
        way cost_bps already is, so Trade.pnl stays net-of-cost.
      - Pledge/unpledge fees (Rs.15+18%GST per stock per distinct
        buy-day, on pledge and on unpledge) are NOT modeled -- this
        engine averages a position's cost basis across top-ups rather
        than tracking per-lot purchase dates, so an accurate per-lot fee
        wasn't implementable without a bigger position-tracking rewrite.
        Understates real MTF cost by roughly Rs.35+GST per position (more
        for positions built via multiple top-up days).
      - Only the simple greedy entry path is MTF-aware (the
        advanced_equal_weight_sizing allocator and top_up_position() are
        NOT -- fixed-risk sizing is a different sizing philosophy than
        equal-weight capital allocation, so mixing them wasn't attempted;
        set advanced_equal_weight_sizing=False when mtf_enabled=True).

    fundamentals_history: optional, from fundamentals_agent.build_
    fundamentals_history() -- turns on a real point-in-time fundamental
    quality gate (see module docstring's Known limitations). None (default)
    reproduces the original technical-only behavior exactly.

    sector_candles/sector_membership: optional, from sector_universe.
    sector_membership_and_candles() -- turns on the
    sector relative-strength score bonus (config.STRATEGY["sector_bonus_
    weight"], 0 by default). Both None (default) reproduces the original
    behavior exactly.

    long_candles: optional, from load_long_history_cached() -- deep
    (~16-year) per-symbol history feeding the weekly/monthly confirmation
    gate's 200-bar EMA lookbacks (config.STRATEGY["weekly_monthly_gate_
    enabled"], off by default), independent of however short `candles`
    is for this run. None (default) reproduces the original behavior --
    weekly/monthly indicators fall back to whatever's in `candles`, which
    is often too short for the 200-bar (or even 50-bar) lookback to ever
    resolve, silently failing that gate closed for the whole run.

    market regime filter: config.STRATEGY["regime_filter_enabled"] (False
    by default) caps how many NEW positions may be open at once to
    max_positions * regime_position_multiplier (0.5 by default) on any day
    NIFTY 50's own close is below its regime_ema_period (200) EMA -- never
    force-sells an existing position purely because the regime flipped,
    same "only blocks new entries" philosophy as the sector cap
    (_apply_sector_cap). With equal-weight sizing, filling fewer of the
    original slots also means proportionally less total capital deployed
    (each filled slot is still sized off the FULL max_positions), not just
    fewer names -- e.g. 5 of 10 original slots filled leaves ~50% in cash,
    not the same capital concentrated into 5 names.

    entry confirmation: config.STRATEGY["entry_confirm_days"] (0/off by
    default) requires a stock to have stayed in the confirm-pool (top
    entry_confirm_pool_size candidates by score each rebalance event,
    default max_positions*2) for this many CONSECUTIVE rebalance events
    before it's eligible for a NEW buy -- filters out one-event "wonder"
    ranks that reverse right after qualifying. Never affects sells. Tested
    and NOT recommended (see config.py's own comment) -- a 5.6yr PDF-config
    backtest with the regime filter already on found 0 -> 2 made CAGR,
    Sharpe, and max drawdown all worse at once.

    trailing stop: config.STRATEGY["trailing_stop_enabled"] (False by
    default) ratchets each position's stop up to highest_close_since_entry
    - trailing_atr_multiple*ATR as it gains, never back down -- see the
    daily loop's step 1b. Off by default reproduces the original fixed
    entry-stop behavior exactly.

    Rules replayed exactly as the README workflow:
      entries : gate-passers fill any open slot the moment it's free -- at
                the rebalance itself, or on any later day a stop-loss frees
                one, rather than only at the next month's rebalance -- so
                capital doesn't sit idle in cash for weeks. Sized equal-risk
                off the 2.5x ATR stop.
      stops   : if day's low touches the stop -> exit at stop (GTT proxy)
      exits   : at rebalance, drop anything below its 200 EMA or outside the
                top 2x max_positions ranking

    rebalance: "MS" (default) re-evaluates the 200-EMA/rank exit rule on the
    first trading day of each month only -- this is the cadence every
    documented A/B result in config.py/README was actually measured at.
    "D" re-evaluates it every trading day instead, matching the cadence
    live_rebalance.py's scheduled job actually runs at (Mon-Fri) if its
    proposal is executed that often -- added specifically to let that
    live/backtest cadence gap be measured rather than assumed. "W"
    re-evaluates it once per calendar week, on the last trading day of
    that week (Friday, or the prior trading day if Friday is a market
    holiday) -- backtest-only for now, no live scheduled job runs this
    cadence yet. Buys/top-ups always fill any open slot daily regardless
    of which of these is chosen -- only the SELL/keep-zone check's
    frequency changes. No other value is supported.
    """
    cfg = dict(cfg or config.STRATEGY)
    cost = cost_bps / 10_000
    has_flat = fixed_risk_amount is not None and fixed_risk_amount > 0
    has_pct = mtf_risk_pct is not None and mtf_risk_pct > 0
    if mtf_enabled:
        n_entry_sizing_modes = sum([has_flat, has_pct, mtf_equal_weight])
        if n_entry_sizing_modes > 1:
            raise ValueError("mtf_enabled=True allows AT MOST ONE of a positive "
                            "fixed_risk_amount, a positive mtf_risk_pct, or "
                            "mtf_equal_weight=True")
        if n_entry_sizing_modes == 0 and not mtf_topup_enabled:
            raise ValueError("mtf_enabled=True requires either an entry sizing mode "
                            "(fixed_risk_amount/mtf_risk_pct/mtf_equal_weight) or "
                            "mtf_topup_enabled=True (entries stay on the baseline "
                            "sizing, MTF is used only for top-ups)")
        if mtf_leverage_map is None:
            mtf_leverage_map = load_mtf_leverage_map()
    # Whether try_enter() should route a NEW position through MTF sizing at
    # all -- False when mtf_topup_enabled is the only MTF feature on, so
    # entries fall through to the plain baseline sizing further down and
    # ONLY the top-up (a separate step in the daily loop) touches MTF.
    mtf_entry_sizing = mtf_enabled and (has_flat or has_pct or mtf_equal_weight)
    # Created once per run (not module-level) so repeated backtests in one
    # process (Streamlit reruns, multiple CLI invocations) never share stale
    # state -- see fundamentals_agent.score_asof for the memoization key.
    score_cache: dict = {}

    # One-time, O(symbols x history) precompute of the causal daily EWM
    # indicators (ema/atr/rsi/macd) -- see indicators.precompute_daily_
    # series's docstring for why this is safe (not an approximation).
    # Replaces recomputing them from scratch inside a growing
    # df.loc[:date] slice on every single rebalance day below, which
    # profiled as ~87% of a daily-cadence backtest's total runtime.
    n_syms = len(candles)
    precomputed: dict = {}
    for i, (sym, df) in enumerate(candles.items()):
        if progress_cb and (i % max(1, n_syms // 20) == 0 or i == n_syms - 1):
            progress_cb(f"Precomputing indicators ({i + 1}/{n_syms})...",
                       (i + 1) / n_syms * 0.1)
        if not df.empty and len(df) >= cfg["ema_slow"]:
            precomputed[sym] = indicators.precompute_daily_series(df, cfg)

    # One-time precompute of swing-pivot history for the overhead-
    # resistance score tilt (see resistance_zones.py) -- only when the
    # feature is on and deep history was actually provided; pivot count is
    # small and roughly constant per year of history (unlike daily bar
    # count), so this and its per-day lookup stay cheap regardless of how
    # long the backtest window is.
    if precomputed_pivots is None and long_candles is not None \
            and cfg.get("resistance_zone_weight", 0.0):
        precomputed_pivots = {}
        window = cfg.get("resistance_zone_pivot_window", 10)
        for sym, df in long_candles.items():
            if not df.empty:
                precomputed_pivots[sym] = resistance_zones.precompute_pivots(df, window=window)

    # One-time precompute of the weekly/monthly confirmation gate's
    # resampled bar history -- see indicators.precompute_weekly_monthly_
    # bars's docstring for why this is safe. Replaces re-resampling all of
    # long_candles from scratch for every symbol on every single rebalance
    # day below, profiled as ~45% of a gate-enabled backtest's runtime.
    precomputed_weekly_monthly: dict = {}
    # 2026-08-30 addition: the fully vectorized, resample-free fast path
    # (indicators.precompute_weekly_monthly_trend_ok) -- see rank_universe_
    # asof's own docstring for why this replaces the line above's per-call
    # resample() entirely, profiled at ~66% of a gate-enabled backtest's
    # total runtime by itself. precomputed_weekly_monthly above is kept
    # (built alongside, unconditionally when the gate is on) only as the
    # fallback for any other caller of build_technical_table that doesn't
    # pass this newer param.
    precomputed_weekly_monthly_ok: dict = {}
    if long_candles is not None and cfg.get("weekly_monthly_gate_enabled", False):
        for sym, df in long_candles.items():
            if not df.empty:
                precomputed_weekly_monthly[sym] = indicators.precompute_weekly_monthly_bars(df["close"])
                precomputed_weekly_monthly_ok[sym] = indicators.precompute_weekly_monthly_trend_ok(df, cfg)

    # Lazy, per-symbol cache of the MAD volatility trail (see mad_trail_
    # strategy.precompute_mad_trail), only when mad_stop_enabled -- same
    # off-by-default -> zero extra cost guarantee as every other optional
    # precompute above. Computed on first actual need via _get_mad(), NOT
    # eagerly for the whole universe: the only two consumers that affect
    # backtest OUTPUT (_initial_stop() at entry, and the trailing-ratchet
    # block below for currently-held positions) only ever need a symbol's
    # trail once it's actually bought -- a small, dynamically-determined
    # subset of the universe, not knowable before the day-loop runs. The
    # third consumer, compute_snapshot()'s suggested_stop ranking-display
    # field (never read by backtest's own trading decisions, and never
    # shown anywhere in the Backtest UI either -- only the live Screener
    # page displays it), reads this SAME dict passively via screener.
    # build_technical_table()'s precomputed_mad param and just falls back
    # to the plain ATR stop for a symbol that isn't cached yet, rather
    # than forcing a computation nobody will read. Sourced from
    # long_candles when available (deeper warmup history for the trail's
    # own median/MAD windows), falling back to the backtest's own
    # `candles` otherwise -- same source preference as before, just
    # computed lazily instead of upfront for every universe symbol.
    precomputed_mad: dict = {}
    _mad_cfg = _mad_stop_cfg(cfg) if cfg.get("mad_stop_enabled", False) else None

    def _get_mad(sym: str) -> pd.DataFrame | None:
        if sym not in precomputed_mad:
            mad_src = long_candles if long_candles is not None else candles
            df = mad_src.get(sym)
            if df is not None and not df.empty and len(df) >= _mad_cfg["mt_med_len"]:
                precomputed_mad[sym] = mad_trail_strategy.precompute_mad_trail(df, _mad_cfg)
            else:
                precomputed_mad[sym] = None
        return precomputed_mad[sym]

    # One-time precompute of the market-regime filter (see module docstring
    # on regime_filter_enabled below) -- NIFTY's own close vs. its causal
    # EWM, computed once over the whole benchmark series exactly like
    # indicators.precompute_daily_series does for stocks (safe for the same
    # reason: a causal ewm at position i depends only on rows [0..i]).
    if universe_asof == "auto":
        try:
            import fno_universe
            universe_asof = fno_universe.members_asof
        except Exception:
            universe_asof = None

    bench_above_regime_ema = None
    if cfg.get("regime_filter_enabled", False) or mtf_regime_gated:
        bench_above_regime_ema = _regime_above_series(bench, cfg, regime_bench)

    dates = bench.index.sort_values()
    dates = dates[warmup_days:]
    if start_date is not None:
        dates = dates[dates >= pd.Timestamp(start_date)]
    if rebalance == "D":
        rb_dates = set(dates)
    elif rebalance == "W":
        # last trading day of each ISO calendar week -- Friday if it's a
        # trading day, otherwise whatever trading day precedes it (Friday
        # itself just isn't IN `weekday_dates` on a market holiday, so
        # grouping by ISO (year, week) and taking the max already lands on
        # the right day with no holiday-calendar lookup needed). Restricted
        # to Mon-Fri specifically -- NSE occasionally holds a special
        # Saturday/Sunday live session (Budget-day reaction, Diwali Muhurat
        # trading), which would otherwise get picked as "the last trading
        # day of the week" instead of the Friday the user actually means.
        weekday_dates = dates[dates.dayofweek < 5]
        iso = weekday_dates.isocalendar()
        rb_dates = set(pd.Series(weekday_dates).groupby(
            [iso["year"].values, iso["week"].values]).max())
    else:
        # first trading day of each month
        rb_dates = set(pd.Series(dates).groupby(
            [dates.year, dates.month]).min())

    cash = initial_capital
    positions: dict[str, Position] = {}
    trades: list[Trade] = []
    curve = []
    daily_positions_rows: list[dict] = []
    # Recomputed once per day below (see bench_above_regime_ema) -- how
    # many positions try_enter()/the fill loops are allowed to hold open
    # RIGHT NOW. Only ever caps NEW entries, same "never forces an exit"
    # philosophy as _apply_sector_cap -- a regime flip alone never sells an
    # existing position, it only pauses fresh buying until positions roll
    # off naturally (stop/rebalance exit) down to the reduced cap.
    effective_max_positions = cfg["max_positions"]
    # Gate-passers not yet held, refreshed at each rebalance (same monthly
    # cadence as everything else -- a stock's gate status can go stale for
    # up to a month either way) and consumed daily by step 2b so a slot
    # freed by a stop mid-month doesn't sit in cash until next rebalance.
    watchlist: dict[str, pd.Series] = {}
    # Full gate-passing set for the current month, INCLUDING held symbols --
    # watchlist deliberately excludes held ones (it's "what to buy next"),
    # but allocate_equal_weight_buys()'s top-up mechanic needs to know which
    # held positions are still legitimately good candidates this month, not
    # just which ones are newly biddable.
    current_candidate_syms: list[str] = []
    # Entry-confirmation streak (see config.py's entry_confirm_days) -- how
    # many CONSECUTIVE rebalance events each symbol has stayed in the
    # confirm-pool, reset to 0 the event it drops out. Persists across the
    # whole backtest, updated once per rebalance event below.
    candidate_streak: dict[str, int] = {}
    have_ranking = False

    def _rank_asof(date):
        # Point-in-time F&O membership (fno_universe.members_asof): rank
        # only stocks that were actually in F&O on `date`, like the live
        # run did that day. None (no history built / not covered) keeps
        # the old behaviour: every symbol passed in.
        allowed = universe_asof(pd.Timestamp(date).date()) if universe_asof else None
        day_candles = ({s: c for s, c in candles.items() if s in allowed}
                       if allowed and not allowed.isdisjoint(candles) else candles)
        return rank_universe_asof(
            day_candles, bench, date, cfg,
            fundamentals_history=fundamentals_history, score_cache=score_cache,
            sector_candles=sector_candles, sector_membership=sector_membership,
            long_candles=long_candles, precomputed=precomputed,
            precomputed_pivots=precomputed_pivots, precomputed_mad=precomputed_mad,
            precomputed_weekly_monthly=precomputed_weekly_monthly,
            precomputed_weekly_monthly_ok=precomputed_weekly_monthly_ok)

    def close_position(sym, price, date, reason):
        nonlocal cash
        pos = positions.pop(sym)
        if pos.mtf:
            # Full exposure value comes back, minus repaying the broker-
            # funded debt and this exit order's own costs -- see
            # run_backtest()'s mtf_enabled docstring for the accounting.
            exposure_out = pos.qty * price
            exit_brokerage = min(MTF_BROKERAGE_CAP, MTF_BROKERAGE_PCT * exposure_out)
            exit_costs = exit_brokerage + MTF_SQUAREOFF_CHARGE
            cash += exposure_out - pos.funded_amount - exit_costs
            exit_price = price - (exit_costs / pos.qty if pos.qty else 0.0)
            trades.append(Trade(sym, pos.entry_date, date, pos.entry_price,
                                exit_price, pos.qty, reason, sector=pos.sector,
                                mtf_interest_paid=pos.mtf_interest_paid))
        else:
            proceeds = pos.qty * price * (1 - cost)
            cash += proceeds
            trades.append(Trade(sym, pos.entry_date, date, pos.entry_price,
                                price * (1 - cost), pos.qty, reason, sector=pos.sector))

    def _price_asof(sym: str, date) -> float | None:
        """Last known close at or before `date` -- forward-fills over a
        single-stock trading halt or an index-only session (confirmed via
        2017-10-19: NSE's Diwali Muhurat trading -- NIFTY has a normal
        candle that day, but only 4 of 208 universe stocks do). An exact
        `date` match instead of this silently priced every non-trading
        position at zero for that one day, producing a fictional
        flash-crash-to-near-zero point in the equity curve (traced a real
        -100% "max drawdown" to exactly this). None only if the symbol
        has no candle at all up to `date` (shouldn't happen for a
        position already held, since it must have had an entry-day
        candle at or before any later date)."""
        sliced = candles[sym].loc[:date, "close"]
        return float(sliced.iloc[-1]) if not sliced.empty else None

    def try_enter(sym, row, price, stop, date, qty_override=None, sym_rank=None):
        nonlocal cash
        if len(positions) >= effective_max_positions or sym in positions:
            return
        if mtf_entry_sizing:
            leverage_eligible = mtf_leverage_top_n is None or \
                (sym_rank is not None and sym_rank < mtf_leverage_top_n)
            if not leverage_eligible:
                margin_pct = 100.0  # beyond the top N -- opens unleveraged, not skipped
            else:
                if mtf_regime_gated:
                    regime_above = bool(bench_above_regime_ema.get(date, True)) \
                        if bench_above_regime_ema is not None else True
                    utilization = mtf_regime_above_utilization if regime_above \
                        else mtf_regime_below_utilization
                else:
                    utilization = mtf_leverage_utilization
                raw_margin_pct = mtf_leverage_map.get(sym, {}).get("margin_pct", 100.0)
                if utilization < 1.0 and raw_margin_pct > 0:
                    raw_leverage = 100.0 / raw_margin_pct
                    effective_leverage = 1.0 + utilization * (raw_leverage - 1.0)
                    margin_pct = 100.0 / effective_leverage
                else:
                    margin_pct = raw_margin_pct
            if qty_override is not None:
                qty = qty_override
            elif mtf_equal_weight:
                # Equal-weight CAPITAL (margin) allocation, leveraged up
                # to this symbol's own real exposure -- see run_backtest()
                # docstring's mtf_equal_weight entry. Deliberately ignores
                # `stop` for sizing (same as screener.capital_position_
                # size()/the advanced_equal_weight_sizing allocator this
                # mirrors) -- stop still governs the exit, just not qty.
                equity_now = cash + sum(
                    p.qty * (_price_asof(s, date) or 0.0) - (p.funded_amount if p.mtf else 0.0)
                    for s, p in positions.items())
                margin_budget = equity_now / cfg["max_positions"]
                exposure_target = margin_budget / (margin_pct / 100)
                qty = max(int(exposure_target / price), 0)
            elif mtf_risk_pct is not None:
                equity_now = cash + sum(
                    p.qty * (_price_asof(s, date) or 0.0) - (p.funded_amount if p.mtf else 0.0)
                    for s, p in positions.items())
                risk_amount = equity_now * mtf_risk_pct / 100
                qty = screener.fixed_risk_position_size(risk_amount, price, stop)
            else:
                qty = screener.fixed_risk_position_size(fixed_risk_amount, price, stop)
            if qty <= 0:
                return
            exposure = qty * price
            margin_required = exposure * margin_pct / 100
            entry_brokerage = min(MTF_BROKERAGE_CAP, MTF_BROKERAGE_PCT * exposure)
            if margin_required + entry_brokerage > cash:
                # Cash-constrained shrink (rare -- fixed_risk_amount alone
                # usually needs far less than max_positions-worth of cash).
                # Conservative: divides by (1 + brokerage pct) even though
                # brokerage is capped at Rs.20, so this never OVER-shrinks.
                qty = max(int(cash / (price * (margin_pct / 100 + MTF_BROKERAGE_PCT))), 0)
                if qty <= 0:
                    return
                exposure = qty * price
                margin_required = exposure * margin_pct / 100
                entry_brokerage = min(MTF_BROKERAGE_CAP, MTF_BROKERAGE_PCT * exposure)
            funded_amount = exposure - margin_required
            cash -= margin_required + entry_brokerage
            entry_price = price + entry_brokerage / qty
            sector = row.get("top_sector") if hasattr(row, "get") else None
            positions[sym] = Position(sym, qty, entry_price, stop, date,
                                      highest_close=entry_price, sector=sector,
                                      mtf=True, funded_amount=funded_amount,
                                      original_entry_price=entry_price,
                                      initial_risk=abs(entry_price - stop))
            if verbose:
                print(f"{date.date()} BUY(MTF) {sym:8s} x{qty} @ {price:.1f} "
                     f"margin {margin_required:.0f} funded {funded_amount:.0f} stop {stop:.1f}")
            return
        if qty_override is not None:
            qty = qty_override
        else:
            equity_now = cash + sum(
                p.qty * (_price_asof(s, date) or 0.0)
                for s, p in positions.items())
            if cfg.get("capital_equal_weight_sizing", False):
                open_slots_remaining = cfg["max_positions"] - len(positions)
                qty = screener.capital_position_size(
                    equity_now, cash, price, open_slots_remaining, cfg["max_positions"])
            else:
                qty = screener.position_size(equity_now, price, stop, cfg)
        qty = min(qty, int(cash / (price * (1 + cost))))
        if qty <= 0:
            return
        cash -= qty * price * (1 + cost)
        entry_price = price * (1 + cost)
        # row is the ranked-table row for this symbol (from watchlist),
        # which already carries top_sector whenever sector data was given
        # to this run -- None (Series.get's default) when it wasn't, e.g.
        # sector_bonus_weight and sector_diversification_enabled both
        # off/unset, same as every other optional column. Deliberately
        # top_sector (the actual resolved NSE index, e.g. "NIFTY IND
        # DEFENCE") rather than sector_group (the industry-grouped label
        # used internally by the diversification cap, e.g. "Industrials")
        # -- the raw index name is more informative for display, and every
        # stock resolves to exactly one of the two real NSE index
        # categories (sectoral or thematic), so there's always a genuine
        # index name to show, not a made-up bucket.
        sector = row.get("top_sector") if hasattr(row, "get") else None
        positions[sym] = Position(sym, qty, entry_price, stop, date,
                                  highest_close=entry_price, sector=sector,
                                  original_entry_price=entry_price,
                                  initial_risk=abs(entry_price - stop))
        if verbose:
            print(f"{date.date()} BUY  {sym:8s} x{qty} @ {price:.1f} stop {stop:.1f}")

    def top_up_position(sym, extra_qty, price, date):
        """EXPERIMENTAL, backtest-only -- adds to an ALREADY-open position
        (screener.allocate_equal_weight_buys' top-up mechanic), weighted-
        averaging the cost basis. Distinct from try_enter(), which only
        ever opens a brand-new position."""
        nonlocal cash
        if sym not in positions or extra_qty <= 0:
            return
        extra_qty = min(extra_qty, int(cash / (price * (1 + cost))))
        if extra_qty <= 0:
            return
        cost_amt = extra_qty * price * (1 + cost)
        pos = positions[sym]
        new_qty = pos.qty + extra_qty
        pos.entry_price = (pos.entry_price * pos.qty + price * (1 + cost) * extra_qty) / new_qty
        pos.qty = new_qty
        cash -= cost_amt
        if verbose:
            print(f"{date.date()} TOPUP {sym:8s} +{extra_qty} @ {price:.1f} (new qty {new_qty})")

    def mtf_topup_position(sym, pos, price, date) -> None:
        """See run_backtest()'s mtf_topup_enabled docstring. Adds
        mtf_topup_pct more shares, funded via MTF, once the position's
        gain (vs its ORIGINAL entry/risk, never a moved stop or a prior
        top-up's blended price) crosses the next qualifying R-multiple
        and it's still in the current top-ranked candidate set. Blends
        entry_price the same weighted-average way top_up_position()
        does; marks the position mtf=True so it starts accruing
        interest on just the newly-funded amount."""
        nonlocal cash
        if pos.initial_risk <= 0:
            return
        r_multiple = (price - pos.original_entry_price) / pos.initial_risk
        if mtf_topup_repeat:
            next_r = pos.mtf_topup_last_r + mtf_topup_r_multiple
            if r_multiple < next_r:
                return
        else:
            if pos.mtf_topup_count > 0 or r_multiple < mtf_topup_r_multiple:
                return
        extra_qty = int(pos.qty * mtf_topup_pct)
        if extra_qty <= 0:
            return
        if mtf_regime_gated:
            regime_above = bool(bench_above_regime_ema.get(date, True)) \
                if bench_above_regime_ema is not None else True
            utilization = mtf_regime_above_utilization if regime_above \
                else mtf_regime_below_utilization
        else:
            utilization = mtf_leverage_utilization
        raw_margin_pct = mtf_leverage_map.get(sym, {}).get("margin_pct", 100.0)
        if utilization < 1.0 and raw_margin_pct > 0:
            raw_leverage = 100.0 / raw_margin_pct
            effective_leverage = 1.0 + utilization * (raw_leverage - 1.0)
            margin_pct = 100.0 / effective_leverage
        else:
            margin_pct = raw_margin_pct
        exposure = extra_qty * price
        margin_required = exposure * margin_pct / 100
        entry_brokerage = min(MTF_BROKERAGE_CAP, MTF_BROKERAGE_PCT * exposure)
        if margin_required + entry_brokerage > cash:
            extra_qty = max(int(cash / (price * (margin_pct / 100 + MTF_BROKERAGE_PCT))), 0)
            if extra_qty <= 0:
                return
            exposure = extra_qty * price
            margin_required = exposure * margin_pct / 100
            entry_brokerage = min(MTF_BROKERAGE_CAP, MTF_BROKERAGE_PCT * exposure)
        funded_amount_added = exposure - margin_required
        new_qty = pos.qty + extra_qty
        fill_price = price + entry_brokerage / extra_qty
        pos.entry_price = (pos.entry_price * pos.qty + fill_price * extra_qty) / new_qty
        pos.qty = new_qty
        pos.mtf = True
        pos.funded_amount += funded_amount_added
        pos.mtf_topup_count += 1
        pos.mtf_topup_last_r = mtf_topup_r_multiple * pos.mtf_topup_count if not mtf_topup_repeat \
            else pos.mtf_topup_last_r + mtf_topup_r_multiple
        cash -= margin_required + entry_brokerage
        if verbose:
            print(f"{date.date()} MTF-TOPUP {sym:8s} +{extra_qty} @ {price:.1f} "
                 f"(R={r_multiple:.2f}, new qty {new_qty}, funded +{funded_amount_added:.0f})")

    n_dates = len(dates)
    for i, date in enumerate(dates):
        # Throttled to ~100 updates over the whole run rather than every
        # single day -- calling into Streamlit's session state from here
        # on every trading day (thousands of them for a 5yr run) would add
        # measurable overhead for no visible benefit between updates that
        # close together anyway.
        if progress_cb and (i % max(1, n_dates // 100) == 0 or i == n_dates - 1):
            progress_cb(f"Simulating {date.date()}...", 0.1 + (i + 1) / n_dates * 0.9)
        if bench_above_regime_ema is not None:
            regime_ok = bool(bench_above_regime_ema.get(date, True))
            effective_max_positions = cfg["max_positions"] if regime_ok else \
                max(1, int(cfg["max_positions"] * cfg.get("regime_position_multiplier", 0.5)))

        # 0) MTF daily interest accrual -- on every OPEN MTF position's
        # funded (borrowed) amount, starting the day AFTER entry (T+1)
        # through the day it's sold (inclusive, since it's still "funded"
        # for that whole day). A real cash outflow, deducted immediately
        # rather than accrued-then-batched, so it shows up in the same
        # day's mark-to-market below.
        if mtf_enabled:
            for pos in positions.values():
                if pos.mtf and date > pos.entry_date:
                    interest = pos.funded_amount * MTF_DAILY_INTEREST_RATE
                    cash -= interest
                    pos.mtf_interest_paid += interest

        # 1) stop checks on today's bar
        for sym in list(positions):
            df = candles[sym]
            if date not in df.index:
                continue
            bar = df.loc[date]
            pos = positions[sym]
            if bar["low"] <= pos.stop:
                fill = min(pos.stop, bar["high"])  # gap-down fills lower
                fill = min(fill, bar["open"]) if bar["open"] < pos.stop else fill
                close_position(sym, fill, date, "stop")

        # 1b) trailing stop: ratchet each surviving position's stop up to
        # highest_close_since_entry - trailing_atr_multiple*ATR, never back
        # down. Runs AFTER today's stop-check above, so today's own close
        # only affects tomorrow's check -- same causal, decide-off-
        # completed-bars model the rest of this engine already uses (see
        # try_enter's identical same-day ATR use for the entry stop).
        # mad_stop_enabled ratchets off the MAD trail's own one-sided
        # ratcheting lower band unconditionally (that ratchet IS the
        # ongoing stop mechanism for this mode, independent of
        # trailing_stop_enabled -- there's no separate "initial-only"
        # variant, same as the standalone A/B test this was validated
        # against). trailing_stop_enabled still gates the plain ATR
        # trailing stop exactly as before when mad_stop is off.
        if cfg.get("mad_stop_enabled", False):
            for sym, pos in positions.items():
                mad = precomputed_mad.get(sym)
                if mad is None or date not in mad.index:
                    continue
                new_stop = float(mad.loc[date, "lower"])
                if new_stop > pos.stop:
                    pos.stop = new_stop
        elif cfg.get("trailing_stop_enabled", False):
            for sym, pos in positions.items():
                df = candles[sym]
                if date not in df.index:
                    continue
                pos.highest_close = max(pos.highest_close, float(df.loc[date, "close"]))
                atr_now = float(indicators.atr(df.loc[:date], cfg["atr_period"]).iloc[-1])
                new_stop = pos.highest_close - cfg["trailing_atr_multiple"] * atr_now
                if new_stop > pos.stop:
                    pos.stop = new_stop

        # 1c) MTF top-up -- see mtf_topup_position()'s own docstring.
        # "Still top-ranked" is checked against current_candidate_syms as
        # of the MOST RECENT rebalance (step 2 below refreshes it), not
        # re-ranked daily.
        if mtf_topup_enabled:
            for sym, pos in list(positions.items()):
                if sym not in current_candidate_syms or date not in candles[sym].index:
                    continue
                price = float(candles[sym].loc[date, "close"])
                mtf_topup_position(sym, pos, price, date)

        # 2) monthly rebalance: recompute the universe, drop trend/rank
        # failures, and refresh the standing watchlist (see step 2b).
        if date in rb_dates:
            ranked = _rank_asof(date)
            have_ranking = True
            if not ranked.empty:
                candidates = ranked[ranked["all_gates"]]
                keep_zone = set(candidates.head(cfg["max_positions"] * 2).index)

                for sym in list(positions):
                    px = candles[sym].loc[date, "close"] if date in candles[sym].index else None
                    if px is None:
                        continue
                    if screener.sell_check(sym, ranked, candidates, keep_zone,
                                          cfg["max_positions"], cfg):
                        close_position(sym, float(px), date, "rebalance")

                # Replace the watchlist wholesale -- next rebalance is the
                # only re-evaluation of gates/ranking either way. Consumed
                # by step 2b below in BOTH entry modes, so a slot freed by a
                # stop mid-month doesn't sit in cash until next rebalance.
                watchlist = {sym: row for sym, row in candidates.iterrows()
                            if sym not in positions}
                current_candidate_syms = list(candidates.index)

                # Entry confirmation (config.py's entry_confirm_days, off by
                # default): track the consecutive-event streak against the
                # confirm-pool, then filter `watchlist` itself so BOTH entry
                # paths below (the advanced allocator and the simple greedy
                # loop) get it uniformly. Only gates NEW entries -- keep_zone/
                # sell_check and current_candidate_syms above are unaffected.
                confirm_days = cfg.get("entry_confirm_days", 0)
                if confirm_days:
                    confirm_pool_size = cfg.get("entry_confirm_pool_size") \
                        or cfg["max_positions"] * 2
                    confirm_syms_now = set(candidates.head(confirm_pool_size).index)
                    for sym in list(candidate_streak.keys()):
                        if sym not in confirm_syms_now:
                            candidate_streak[sym] = 0
                    for sym in confirm_syms_now:
                        candidate_streak[sym] = candidate_streak.get(sym, 0) + 1
                    watchlist = {sym: row for sym, row in watchlist.items()
                                if candidate_streak.get(sym, 0) >= confirm_days}

        # 2a) mid-week re-rank (rerank_on_open_slot, on by default): live
        # runs the full screener every day and fills a freed slot from
        # THAT day's ranking, but sells only on rebalance days. Without
        # this the backtest filled mid-week slots from the list frozen at
        # the last rebalance -- e.g. 2026-11-26 live re-ranked and bought
        # PNB, the backtest took BANKINDIA from its 20 Nov list. Only
        # re-ranks on days a slot is actually open (no sells here).
        if (rerank_on_open_slot and have_ranking and date not in rb_dates
                and len(positions) < effective_max_positions):
            ranked_today = _rank_asof(date)
            if not ranked_today.empty:
                ranked = ranked_today
                candidates = ranked[ranked["all_gates"]]
                watchlist = {sym: row for sym, row in candidates.iterrows()
                            if sym not in positions}
                current_candidate_syms = list(candidates.index)
                if cfg.get("entry_confirm_days", 0):
                    watchlist = {sym: row for sym, row in watchlist.items()
                                if candidate_streak.get(sym, 0) >= cfg["entry_confirm_days"]}

        # 2b) fill any open slot from the standing watchlist -- every day,
        # not just at rebalance, so freed-up capital gets redeployed right
        # away instead of idling in cash until next month.
        if watchlist and cfg.get("advanced_equal_weight_sizing", False):
            # EXPERIMENTAL: screener.allocate_equal_weight_buys() decides
            # the WHOLE day's allocation in one pass (equal-weight target,
            # cross-slot borrowing within tolerance, stop-not-substitute on
            # shortfall, top-up of underweighted existing holdings) instead
            # of try_enter()'s one-symbol-at-a-time greedy fill below.
            ordered_syms = [sym for sym, _ in sorted(
                watchlist.items(), key=lambda kv: kv[1].get("score", 0), reverse=True)
                if date in candles[sym].index]
            ordered_syms = _apply_sector_cap(ordered_syms, positions, ranked, cfg)
            # Held positions that are STILL legitimately good candidates
            # this month (not being sold) -- eligible for the allocator's
            # top-up mechanic. Held symbols are never in `watchlist`
            # itself (that's specifically "what's biddable"), so without
            # this the top-up path could never fire at all.
            held_still_candidates = [sym for sym in current_candidate_syms
                                     if sym in positions and date in candles[sym].index]
            allocator_syms = ordered_syms + held_still_candidates
            prices = {sym: float(candles[sym].loc[:date, "close"].iloc[-1])
                     for sym in allocator_syms}
            held_info = {}
            for sym, pos in positions.items():
                p = _price_asof(sym, date)
                if p is not None:
                    held_info[sym] = (pos.qty, p)
                    prices.setdefault(sym, p)
            equity_now = cash + sum(
                p.qty * (_price_asof(s, date) or 0.0)
                for s, p in positions.items())
            alloc = screener.allocate_equal_weight_buys(
                allocator_syms, prices, held_info, cash_pool=cash,
                total_equity=equity_now, max_positions=cfg["max_positions"],
                tolerance_pct=cfg.get("equal_weight_tolerance_pct", 0.10))
            for sym, (qty, _reason) in alloc["new_buys"].items():
                if len(positions) >= effective_max_positions:
                    break
                price = prices[sym]
                atr_now = float(indicators.atr(candles[sym].loc[:date], cfg["atr_period"]).iloc[-1])
                stop = _initial_stop(price, atr_now, cfg, sym, date, _get_mad)
                try_enter(sym, watchlist[sym], price, stop, date, qty_override=qty)
                if sym in positions:
                    watchlist.pop(sym, None)
            for sym, extra_qty in alloc["top_ups"].items():
                top_up_position(sym, extra_qty, prices[sym], date)
        elif watchlist and len(positions) < effective_max_positions:
            # Highest-score candidates get first pick of the limited slots.
            ordered = sorted(watchlist.items(),
                            key=lambda kv: kv[1].get("score", 0), reverse=True)
            capped_syms = set(_apply_sector_cap(
                [s for s, _ in ordered], positions, ranked, cfg))
            ordered = [(s, r) for s, r in ordered if s in capped_syms]
            for sym_rank, (sym, row) in enumerate(ordered):
                if len(positions) >= effective_max_positions:
                    break
                if sym in positions or date not in candles[sym].index:
                    continue
                df_upto = candles[sym].loc[:date]
                price = float(df_upto["close"].iloc[-1])
                atr_now = float(indicators.atr(df_upto, cfg["atr_period"]).iloc[-1])
                stop = _initial_stop(price, atr_now, cfg, sym, date, _get_mad)
                try_enter(sym, row, price, stop, date, sym_rank=sym_rank)
                if sym in positions:
                    watchlist.pop(sym, None)

        # 3) mark to market -- an MTF position's full exposure value
        # (qty * price) already includes the broker-funded portion, which
        # cash was never debited for at entry (only the margin was), so
        # its outstanding funded_amount must be subtracted here as an
        # outstanding debt -- otherwise equity would be inflated by
        # money that was never actually the account's own.
        mtm = cash + sum(
            p.qty * (_price_asof(s, date) or 0.0) - (p.funded_amount if p.mtf else 0.0)
            for s, p in positions.items())
        curve.append((date, mtm))

        if track_daily_positions:
            for sym, pos in positions.items():
                price = _price_asof(sym, date)
                if price is None:
                    continue
                daily_positions_rows.append({
                    "date": date, "symbol": sym, "entry_date": pos.entry_date,
                    "entry_price": pos.entry_price, "current_price": price,
                    "qty": pos.qty, "stop": pos.stop,
                    "unrealized_pnl": (price - pos.entry_price) * pos.qty,
                    "unrealized_ret_pct": (price / pos.entry_price - 1) * 100,
                    "holding_days": (date - pos.entry_date).days,
                    "sector": pos.sector,
                })

    # Positions still open when the date range runs out are left OPEN, not
    # force-liquidated — a forced "end" close was fictional (the position
    # never actually exited) and was contaminating win rate / avg-hold /
    # profit-factor stats with a same-day forced sale that wouldn't happen
    # in real trading. curve[] already carries each day's mark-to-market
    # value (cash + open positions at that day's close, see step 3 above),
    # so the equity curve's last point is already correct as-is — no
    # override needed once we stop liquidating.
    last = dates[-1]
    open_positions = []
    for sym, pos in positions.items():
        if candles[sym].loc[:last].empty:
            continue
        last_price = float(candles[sym].loc[:last, "close"].iloc[-1])
        unrealized_pnl = (last_price - pos.entry_price) * pos.qty
        open_positions.append({
            "symbol": sym, "entry_date": pos.entry_date, "entry_price": pos.entry_price,
            "current_price": last_price, "qty": pos.qty, "stop": pos.stop,
            "unrealized_pnl": unrealized_pnl,
            "unrealized_ret_pct": (last_price / pos.entry_price - 1) * 100,
            "holding_days": (last - pos.entry_date).days,
            "sector": pos.sector,
        })
    open_positions_df = pd.DataFrame(open_positions)

    equity = pd.Series(dict(curve)).sort_index()
    metrics = compute_metrics(equity, trades, bench.loc[equity.index[0]:])
    metrics["Final Capital"] = round(float(equity.iloc[-1]), 2)
    metrics["Open positions"] = len(open_positions_df)
    if mtf_enabled:
        # Cost transparency -- interest is already reflected in the
        # equity curve (deducted from cash day-by-day as it accrued);
        # shown here as a total so "how much did leverage actually cost"
        # is a direct read, not something you'd have to sum trades for.
        metrics["MTF interest paid (closed trades)"] = round(
            sum(t.mtf_interest_paid for t in trades), 2)
        metrics["MTF interest accrued (still-open positions)"] = round(
            sum(p.mtf_interest_paid for p in positions.values() if p.mtf), 2)
    return {
        "equity_curve": equity,
        "trades": pd.DataFrame([dataclasses.asdict(t) | {
            "pnl": t.pnl, "ret_pct": t.ret_pct, "holding_days": t.holding_days,
        } for t in trades]),
        "open_positions": open_positions_df,
        "daily_positions": pd.DataFrame(daily_positions_rows),
        "final_capital": float(equity.iloc[-1]),
        "metrics": metrics,
    }


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def compute_metrics(equity: pd.Series, trades: list[Trade],
                    bench: pd.DataFrame) -> dict:
    rets = equity.pct_change().dropna()
    years = max((equity.index[-1] - equity.index[0]).days / 365.25, 1e-9)
    cagr = (equity.iloc[-1] / equity.iloc[0]) ** (1 / years) - 1
    dd = (equity / equity.cummax() - 1).min()
    sharpe = rets.mean() / rets.std() * np.sqrt(252) if rets.std() else np.nan

    b = bench["close"].reindex(equity.index).ffill()
    bench_cagr = (b.iloc[-1] / b.iloc[0]) ** (1 / years) - 1

    wins = [t for t in trades if t.pnl > 0]
    losses = [t for t in trades if t.pnl <= 0]
    gross_win = sum(t.pnl for t in wins)
    gross_loss = -sum(t.pnl for t in losses)

    return {
        "CAGR %": round(cagr * 100, 2),
        "NIFTY CAGR %": round(bench_cagr * 100, 2),
        "Alpha (CAGR) %": round((cagr - bench_cagr) * 100, 2),
        "Sharpe": round(float(sharpe), 2),
        "Max drawdown %": round(dd * 100, 2),
        "Trades": len(trades),
        "Win rate %": round(100 * len(wins) / len(trades), 1) if trades else np.nan,
        "Profit factor": round(gross_win / gross_loss, 2) if gross_loss else np.inf,
        "Avg hold (days)": round(np.mean([t.holding_days for t in trades]), 0) if trades else np.nan,
    }


def yearly_performance(equity: pd.Series, bench: pd.DataFrame,
                       trades: pd.DataFrame) -> pd.DataFrame:
    """Calendar-year breakdown of the equity curve vs NIFTY, plus each
    year's trade count/win rate (by exit date -- a trade's P&L is realized
    in the year it closes, not the year it opened). A year's starting value
    is the prior trading day's close if the equity curve extends before it
    (i.e. not the backtest's very first year), so a partial first/last
    calendar year is still a fair like-for-like return, not inflated by
    starting exactly at that year's first available price."""
    nifty = bench["close"].reindex(equity.index).ffill()
    rows = []
    for yr in sorted(equity.index.year.unique()):
        yr_eq = equity[equity.index.year == yr]
        prior_eq = equity[equity.index < yr_eq.index[0]]
        start_val = prior_eq.iloc[-1] if not prior_eq.empty else yr_eq.iloc[0]
        strat_ret = (yr_eq.iloc[-1] / start_val - 1) * 100

        yr_nifty = nifty[nifty.index.year == yr]
        prior_nifty = nifty[nifty.index < yr_nifty.index[0]]
        n_start = prior_nifty.iloc[-1] if not prior_nifty.empty else yr_nifty.iloc[0]
        nifty_ret = (yr_nifty.iloc[-1] / n_start - 1) * 100

        if not trades.empty:
            yr_trades = trades[pd.to_datetime(trades["exit_date"]).dt.year == yr]
        else:
            yr_trades = trades
        n_trades = len(yr_trades)
        win_rate = (100 * (yr_trades["pnl"] > 0).sum() / n_trades) if n_trades else np.nan

        rows.append({
            "Year": yr, "Strategy %": round(strat_ret, 2),
            "NIFTY %": round(nifty_ret, 2),
            "Alpha %": round(strat_ret - nifty_ret, 2),
            "Trades": n_trades,
            "Win rate %": round(win_rate, 1) if n_trades else np.nan,
        })
    return pd.DataFrame(rows).set_index("Year")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--synthetic", action="store_true",
                    help="run on synthetic data (no Kite needed)")
    ap.add_argument("--years", type=float, default=3.0,
                    help="trailing years from today (ignored if --start-date given)")
    ap.add_argument("--start-date", type=str, default=None,
                    help="YYYY-MM-DD -- simulate a specific historical window "
                        "instead of trailing --years from today")
    ap.add_argument("--end-date", type=str, default=None,
                    help="YYYY-MM-DD, defaults to today -- only used with --start-date")
    ap.add_argument("--capital", type=float, default=1_000_000)
    ap.add_argument("--cost-bps", type=float, default=0.0,
                    help="statutory costs (STT, stamp duty, exchange/SEBI "
                        "charges) per side -- 0 by default since Zerodha "
                        "charges no brokerage on equity delivery")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    cfg = dict(config.STRATEGY)
    sim_start_date = None

    if args.synthetic:
        candles, bench = make_synthetic_universe()
    elif args.start_date:
        start = dt.datetime.strptime(args.start_date, "%Y-%m-%d").date()
        end = (dt.datetime.strptime(args.end_date, "%Y-%m-%d").date()
              if args.end_date else dt.date.today())
        days = (dt.date.today() - start).days + 400  # extra for indicator warmup
        candles, bench = load_candles_cached(universe_for_backtest(start, end), days, end_date=end)
        sim_start_date = start
    else:
        days = int(args.years * 365) + 400  # extra for indicator warmup
        candles, bench = load_candles_cached(
            universe_for_backtest(dt.date.today() - dt.timedelta(days=int(args.years * 365))), days)
        sim_start_date = dt.date.today() - dt.timedelta(days=int(args.years * 365))

    res = run_backtest(candles, bench, cfg,
                       initial_capital=args.capital,
                       cost_bps=args.cost_bps, verbose=args.verbose,
                       start_date=sim_start_date)

    print("\n=== Metrics ===")
    for k, v in res["metrics"].items():
        print(f"{k:24s} {v}")

    res["equity_curve"].rename("equity").to_csv("backtest_equity.csv")
    res["trades"].to_csv("backtest_trades.csv", index=False)
    print("\nSaved: backtest_equity.csv, backtest_trades.csv")


if __name__ == "__main__":
    main()
