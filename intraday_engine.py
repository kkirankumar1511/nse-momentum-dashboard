"""
Live/paper orchestration for the "DaysLowVolumnBreakout" intraday
strategy -- run as `python intraday_engine.py` during real market hours
(09:15 to the Admin-configured squareoff, 15:10 IST by default --
config.STRATEGY["intraday_squareoff_time"], kept ahead of Zerodha's
15:25 MIS auto-square-off, see run_live()'s own comment on this), no flags needed for normal/scheduled use: the mode
is decided entirely by config.STRATEGY["intraday_live_enabled"] (the
Admin page checkbox) at each invocation, so a scheduled daily launch
runs the exact same command every day and automatically trades live
the very next time it starts after that checkbox is saved on, with no
per-day manual step. Paper mode (the default, while that flag is off)
simulates every fill at the exact computed price, no Kite orders; live
mode places real MIS orders. `--paper` on the command line forces
paper regardless (a manual safety valve); `--live` is accepted for
explicit intent but can never bypass the config gate if it's off.

Structured so the DECISION logic (given data already fetched) is
independently testable without wall-clock waits or a real Kite session
-- see verify_intraday_engine.py, which replays one real historical
day's actual 5-min candles through run_selection()/process_candle()/
check_intracandle_exit() and confirms the engine reproduces the same
entries/exits the already-verified batch backtest (intraday_strategy.
find_entry()/simulate_exit()) produces for that day. Only run_live()
itself (the real-time wall-clock loop) is unverifiable outside real
market hours.
"""

from __future__ import annotations

import datetime as dt
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests
from kiteconnect import exceptions as kite_ex

import config
import intraday_db as idb
import intraday_market as mkt
import intraday_strategy as strat
import live_ticker
import kite_client
import notify
import nse_holidays
import sector_universe as su
import state_db

EMA_WARMUP_DAYS = 120  # >> "several weeks" Spec.md §1 asks for, comfortably covers EMA21/ATR14 warmup
# Per-boundary refresh window -- deliberately small (see run_live()'s own
# comment on this): only needs to safely reach back to the last candle
# already in a tracker's cached t.hist, which is at most a few calendar
# days ago even across a weekend/holiday. Measured 2026-09-17: a days=3
# fetch is ~13x faster than re-pulling the full EMA_WARMUP_DAYS (0.11s
# vs 1.2-1.4s per symbol) -- Kite's historical API appears to chunk a
# request internally in proportion to the days asked for.
_REFRESH_WINDOW_DAYS = 3
# Fallback only -- config.STRATEGY["intraday_paper_capital"]/["intraday_live_capital"]
# (both Admin-editable) are what run_live() actually seeds each mode's
# starting capital from; this constant is just the .get() default for a
# fresh install where those keys haven't been written to the DB yet.
DEFAULT_PAPER_CAPITAL = 1_000_000.0
# How often the loop wakes up to check the ticker's in-memory cache and
# wall-clock conditions (candle boundary, squareoff time) -- NOT a network
# poll cadence any more (see live_ticker.py): trigger/stop/target prices
# themselves come from live WebSocket ticks the instant they arrive, this
# just bounds how quickly the loop notices them.
CHECK_INTERVAL_SECONDS = 1
TICK_STALE_SECONDS = 20  # fall back to a REST get_ltp() if the feed goes quiet this long
# Signal-candle re-check -- seconds after the signal candle CLOSES at which
# it is re-fetched in a background thread and the signal re-validated
# against the settled candle. Kite keeps revising a just-closed candle for
# a while after its close (see the per-boundary refresh comment in
# run_live()); M&M 2026-11-11's 10:50 candle was read red at 10:55:0x and
# armed a LONG signal, but settled green by Rs.0.40 -- a candle the rule
# (and the backtest) rejects. All before the next boundary (close + 300s).
# The re-check NEVER delays an order: arming is still immediate, the
# fetch runs off the main loop, and a trigger that fires before a
# re-check lands goes through exactly as before.
SIGNAL_RECHECK_OFFSETS_S = (15, 45, 120, 240)
# NSE settlement-type suffixes a stock's Kite trading symbol can carry
# while under a temporary special settlement/surveillance category (most
# commonly "-BE", trade-for-trade) -- the company itself trades
# completely normally, just under this suffixed symbol instead of its
# plain one. See _prev_close_and_0925()'s docstring for why this matters.
# Single canonical list lives on kite_client (its own instrument_map()
# needed the identical fallback for the sector gate's candle fetches,
# v5.4 spec copy 8 §0.3.6) -- referenced here rather than kept as a
# second, separately-drifting copy; that drift is exactly how this list
# ended up missing "-SM"/"-ST"/"-IL" until that audit.
_NSE_SETTLEMENT_SUFFIXES = kite_client._SURVEILLANCE_SUFFIXES


def _push(title: str, message: str) -> None:
    """Sends a push to every subscribed device (same pattern/helper as
    state_db.job_run()'s own notify calls) -- no-op if VAPID keys aren't
    configured or nobody's subscribed. Never allowed to interrupt the
    engine's own trading logic: notification delivery is best-effort,
    not a hard dependency for anything that calls this."""
    try:
        for dead in notify.send_webpush_all(state_db.get_push_subscriptions(),
                                            title, message, notify.DASHBOARD_URL):
            state_db.delete_push_subscription(dead)
    except Exception as e:
        print(f"[intraday_engine] push notification failed -- {e}")


# Transient network failures (DNS, dropped connection, Kite rate limit/5xx).
# 2026-12-16 12:50: a few seconds of DNS failure on the VPS made ONE 5-min
# candle refresh raise, which killed the whole engine -- no squareoff step,
# no day-P&L booking, no signals for the rest of the session.
_NET_ERRORS = (requests.exceptions.RequestException, kite_ex.NetworkException, OSError)


def _retry_net(fn, *args, tries: int = 3, what: str = "", **kwargs):
    """fn(*args, **kwargs), retried on a transient network error with a
    short backoff (2s, 4s). Returns None if every try fails -- callers
    must treat None as "skip this one for now", never crash on it."""
    for attempt in range(1, tries + 1):
        try:
            return fn(*args, **kwargs)
        except _NET_ERRORS as e:
            if attempt == tries:
                print(f"[intraday_engine] network error, giving up on {what or fn.__name__} "
                      f"after {tries} tries -- {type(e).__name__}: {str(e)[:160]}")
                return None
            time.sleep(2 * attempt)


# ---------------------------------------------------------------------------
# §2 -- day-bias + candidate selection (testable: pass in already-fetched data)
# ---------------------------------------------------------------------------

def run_selection(date: str, nifty50_symbols: list[str], fno_symbols: list[str],
                  close_0925: dict[str, float], prev_day_close: dict[str, float],
                  mode: str, checkpoint: str = "09:30") -> dict:
    """Spec.md §2, given today's 09:25-candle closes + previous closes
    already fetched for the full nifty50 UNION fno universe. Writes
    intraday_days/intraday_daily_selection and returns
    {"nifty_ratio", "day_bias", "candidates": [{"symbol","direction"}],
    "checkpoint"} -- candidates is empty when day_bias is None (skip day).

    checkpoint: v5.4 §5o -- "09:30" for the normal primary check
    (close_0925/prev_day_close are the usual 09:25-candle-close-based
    batch quote()), or "09:45" when the caller is retrying after the
    primary check came back neutral -- same close_0925/prev_day_close
    PARAMETER NAMES, but by the time that call happens the batched
    quote()'s current price IS the 09:40-labelled candle's close
    instead (the caller, run_live(), is responsible for re-fetching and
    passing the right snapshot; this function only threads the label
    through to idb.record_day() and the returned dict, it does no
    waiting or re-fetching itself, same as every other wall-clock-free
    decision function in this module)."""
    nifty_ratio, nifty_rets = mkt.compute_first15_breadth(nifty50_symbols, close_0925, prev_day_close)
    bias = (strat.day_bias(nifty_ratio)
           if len(nifty_rets) >= strat.MIN_NIFTY50_BREADTH_SAMPLE else None)
    advancers = sum(1 for v in nifty_rets.values() if v > 0)
    decliners = sum(1 for v in nifty_rets.values() if v < 0)
    idb.record_day(date, nifty_ratio, bias, advancers, decliners, checkpoint=checkpoint)

    if bias is None:
        return {"nifty_ratio": nifty_ratio, "day_bias": None, "candidates": [], "checkpoint": checkpoint}

    fno_rets = {}
    for sym in fno_symbols:
        c0925, prev_close = close_0925.get(sym), prev_day_close.get(sym)
        if c0925 is None or prev_close is None or prev_close == 0:
            continue
        fno_rets[sym] = strat.first15_return(c0925, prev_close)

    # v5.4 §4/§8 -- overnight-gap filter applied to the FULL ranked
    # universe BEFORE picking the top TOP_N_CANDIDATES, not just to the
    # top-N after the fact -- a gapped-out stock that would have ranked
    # in the top 5 is skipped and the next-best non-gapped stock takes
    # its place. Walking the ranked list lazily (stopping once
    # TOP_N_CANDIDATES are accepted) means this only ever fetches the
    # 09:15 candle for as many symbols as actually needed to fill the
    # pool (typically just a few beyond 5, matching the spec's own ~6.5%
    # measured discard rate), not the whole ~200-symbol F&O universe.
    # Admin-editable operational knobs -- see config.py's own comment by
    # these keys for why only these two (not the strategy-edge constants)
    # are overridable from Admin.
    gap_filter_pct = config.STRATEGY.get("intraday_gap_filter_pct", strat.GAP_FILTER_PCT)
    top_n_candidates = config.STRATEGY.get("intraday_top_n_candidates", strat.TOP_N_CANDIDATES)

    today_date = dt.date.fromisoformat(date)

    def _gap_check(sym: str) -> float | None:
        gap = _overnight_gap_pct(sym, prev_day_close.get(sym), today_date)
        if not strat.passes_gap_filter(gap, threshold=gap_filter_pct):
            print(f"[intraday_engine] {sym}: excluded from candidate pool -- "
                 f"09:15 gap {'unresolvable' if gap is None else f'{gap:+.2f}%'} "
                 f"(threshold ±{gap_filter_pct}%)")
        return gap

    # v5.4 §0.9.3 -- this WAS a duplicate of rank_and_accept_candidates()'s
    # own walk; now it calls the shared helper so the day's first selection
    # and §5u's rolling re-selections can never disagree about
    # substitution. GAP_FILTER_SUBSTITUTE=False means a gapped name is
    # dropped and the day runs with fewer than TOP_N candidates.
    accepted = strat.rank_and_accept_candidates(
        fno_rets, bias, top_n_candidates, _gap_check,
        gap_threshold=gap_filter_pct)

    candidates = [{"symbol": sym, "direction": bias, "rank": i + 1}
                 for i, (sym, _, _) in enumerate(accepted)]
    idb.record_candidates(date, [
        {"rank": i + 1, "symbol": sym, "ret_first15_pct": round(ret, 3), "gap_pct": gap}
        for i, (sym, ret, gap) in enumerate(accepted)])
    return {"nifty_ratio": nifty_ratio, "day_bias": bias, "candidates": candidates,
           "checkpoint": checkpoint}


def _overnight_gap_pct(symbol: str, prev_close: float | None, today: dt.date) -> float | None:
    """v5.4 §4 step 1 -- today's 09:15 candle's own OPEN vs the previous
    day's close. Read from the historical-candle API (not quote()): by
    the time run_selection() runs (09:30, after its own wait), the 09:15
    candle has already closed and its open is a fixed historical fact --
    no need to have polled at 09:15:00 itself."""
    if prev_close is None or prev_close == 0:
        return None
    try:
        intraday = kite_client.fetch_intraday_candles(symbol, days=2, interval="5minute")
        row = intraday[intraday.index == pd.Timestamp(today) + pd.Timedelta(hours=9, minutes=15)]
        if row.empty:
            return None
        return (float(row.iloc[0]["open"]) - prev_close) / prev_close * 100.0
    except Exception as e:
        print(f"[intraday_engine] {symbol}: gap-filter fetch failed -- {e}")
        return None


def resolve_sector_gates(date: str, candidates: list[dict], close_0925: dict[str, float],
                         prev_close: dict[str, float], today: dt.date) -> None:
    """Spec v2 §6 -- for each candidate, resolve its primary sector and
    compute that sector's OWN first-15m A/D ratio ONCE (§6.4: fixed for
    the whole day, looked up -- not recomputed -- when a breakout later
    triggers). Mutates each `candidates` dict in place, adding "sector",
    "sector_ratio", "sector_gate_pass"; also persists these to
    intraday_daily_selection so the Dashboard can show them.

    §10.3's data-completeness warning is handled here explicitly: a
    sector typically has far fewer constituents than NIFTY50/F&O (15-30
    vs 50-200+), so ONE missing member's data materially skews the
    ratio. close_0925/prev_close are extended with a fetch for any
    sector constituent not already covered by the caller's own batch
    (mirrors _prev_close_and_0925()'s own fetch), but if any constituent
    STILL has no data after that, the gate fails closed (sector_ratio=
    None, sector_gate_pass=False) rather than silently computing a ratio
    off an incomplete member set -- do not loosen this to "skip missing
    symbols and compute anyway", that is exactly the bug §10.3 found."""
    catalog = su.fetch_index_constituents()
    symbols = [c["symbol"] for c in candidates]
    profiles = su.resolve_sector_profiles(symbols)

    for c in candidates:
        sym = c["symbol"]
        sector = profiles.get(sym, {}).get("primary_sector")
        c["sector"] = sector
        if sector is None:
            # §6.1.5 -- no resolvable primary sector at all: automatic fail.
            c["sector_ratio"] = None
            c["sector_gate_pass"] = False
            idb.update_candidate_sector_gate(date, sym, None, None, False)
            continue

        members = list(catalog.get(sector, {}).keys())
        missing = [s for s in members if s not in close_0925 or s not in prev_close]
        if missing:
            extra_c0925, extra_prev = _prev_close_and_0925(missing, today)
            close_0925.update(extra_c0925)
            prev_close.update(extra_prev)
        still_missing = [s for s in members if s not in close_0925 or s not in prev_close]
        if still_missing:
            print(f"[intraday_engine] sector gate: {sector} incomplete data for "
                 f"{len(still_missing)}/{len(members)} constituents "
                 f"({still_missing[:5]}{'...' if len(still_missing) > 5 else ''}) -- "
                 f"treating gate as FAILED (Spec v2 §10.3 fail-closed on incomplete data)")
            c["sector_ratio"] = None
            c["sector_gate_pass"] = False
            idb.update_candidate_sector_gate(date, sym, sector, None, False)
            continue

        sector_ratio, _ = mkt.compute_first15_breadth(members, close_0925, prev_close)
        gate_pass = strat.sector_gate_pass(sector_ratio, c["direction"])
        c["sector_ratio"] = sector_ratio
        c["sector_gate_pass"] = gate_pass
        idb.update_candidate_sector_gate(date, sym, sector, sector_ratio, gate_pass)


# Comfortably more than the ~19 trading days daily_rng_atr() needs (14
# sessions for ATR14 + 5 more for the mean-range window) once weekends/
# holidays are accounted for -- a fixed, generous buffer rather than
# something that could silently run short near a long holiday stretch.
RNG_ATR_FETCH_DAYS = 45


def resolve_rng_atr_gate(date: str, candidates: list[dict]) -> None:
    """v5.4 §5s -- for each candidate, fetch its own daily candle history
    and resolve the daily vol-regime floor ONCE (same timing as
    resolve_sector_gates() above -- call this right after it, at 09:30,
    before any signal scanning). Mutates each `candidates` dict in place,
    adding "rng_atr"/"rng_atr_gate_pass"; persists both to
    intraday_daily_selection so the Dashboard can show them and so a
    later trigger looks this up instead of recomputing it.

    Live's own daily fetch naturally stops at YESTERDAY's close (today's
    daily candle doesn't exist in Kite's API yet at 09:30) -- so unlike
    a backtest, which must explicitly exclude "today" via rng_atr_asof()'s
    own strictly-before-day filter, here that filter is a no-op safety
    net, not the thing doing the real exclusion work. Both paths still
    go through the exact same rng_atr_asof() call, deliberately, so
    there's only one place this day-boundary logic could ever drift."""
    today = dt.date.fromisoformat(date)
    for c in candidates:
        sym = c["symbol"]
        try:
            daily_df = kite_client.fetch_daily_candles(sym, days=RNG_ATR_FETCH_DAYS)
        except Exception as e:
            print(f"[intraday_engine] {sym}: vol-regime floor fetch failed -- {e}")
            daily_df = None
        rng_atr = None
        if daily_df is not None and not daily_df.empty:
            series = strat.daily_rng_atr(daily_df)
            rng_atr = strat.rng_atr_asof(series, today)
        gate_pass = strat.rng_atr_gate_pass(rng_atr)
        c["rng_atr"] = rng_atr
        c["rng_atr_gate_pass"] = gate_pass
        idb.update_candidate_rng_atr_gate(date, sym, rng_atr, gate_pass)


def _rolling_reselect(date_str: str, checkpoint: str, all_syms: list[str], fno_syms: list[str],
                      bias: str, already_selected: set[str], today: dt.date, mode: str) -> list[dict]:
    """v5.4 §5u -- one rolling re-ranking pass, for checkpoint in
    {"09:35", "09:40", "09:45"} (09:30 is the day's own initial
    selection, handled separately in run_live()). Called the moment
    that checkpoint's own wall-clock time arrives -- same "call
    _prev_close_and_0925() again, promptly, right at the checkpoint"
    convention the existing 09:45 retry already established (its
    quote()-based last_price read is only a valid proxy for "this
    candle's close" called right at its own checkpoint, not revisited
    later -- see that function's own docstring).

    Returns ONLY the NEWLY-admitted candidates (symbols not already in
    `already_selected`), each with sector/rng_atr gates already resolved
    and persisted (entry_checkpoint=`checkpoint`) -- ready for
    _build_tracker(). BIAS is NOT recomputed here -- v5.4 §5u.1: "BIAS
    logic is UNCHANGED (5o)" -- only the candidate ranking re-runs."""
    close_map, prev_close = _prev_close_and_0925(all_syms, today)
    fno_rets = {}
    for sym in fno_syms:
        c_px, pc = close_map.get(sym), prev_close.get(sym)
        if c_px is None or pc is None or pc == 0:
            continue
        fno_rets[sym] = strat.first15_return(c_px, pc)

    gap_filter_pct = config.STRATEGY.get("intraday_gap_filter_pct", strat.GAP_FILTER_PCT)
    top_n_candidates = config.STRATEGY.get("intraday_top_n_candidates", strat.TOP_N_CANDIDATES)
    accepted = strat.rank_and_accept_candidates(
        fno_rets, bias, top_n_candidates,
        lambda sym: _overnight_gap_pct(sym, prev_close.get(sym), today),
        gap_threshold=gap_filter_pct)

    new_candidates = [
        {"symbol": sym, "direction": bias, "rank": local_rank,
        "ret_first15_pct": round(ret, 3), "gap_pct": gap, "entry_checkpoint": checkpoint}
        for local_rank, (sym, ret, gap) in enumerate(accepted, start=1)
        if sym not in already_selected]
    if not new_candidates:
        return []

    idb.record_candidates(date_str, new_candidates)
    print(f"[intraday_engine] {checkpoint} rolling re-select: "
         f"{len(new_candidates)} new candidate(s) -- "
         f"{[c['symbol'] for c in new_candidates]}")
    # Same post-selection gate timing/placement as the day's initial
    # selection (resolve_sector_gates() right after run_selection()) --
    # just scoped to the FEW new entrants, not the whole day's pool.
    resolve_sector_gates(date_str, new_candidates, close_map, prev_close, today)
    resolve_rng_atr_gate(date_str, new_candidates)

    _summary = ", ".join(
        f"#{c['rank']} {c['symbol']} ({c['ret_first15_pct']:+.2f}%) "
        f"sectorGate={'PASS' if c.get('sector_gate_pass') else 'FAIL'} "
        f"rngATR={'PASS' if c.get('rng_atr_gate_pass') else 'FAIL'}"
        for c in new_candidates)
    _push(f"KK Trading — {checkpoint} rolling re-select ({mode})",
         f"{len(new_candidates)} new {bias} candidate(s) entered the top-N pool: {_summary}. "
         f"Signal scanning starts from the {strat.checkpoint_candle(checkpoint)} candle just "
         f"closed -- the same one that qualified each of them.")
    return new_candidates


# ---------------------------------------------------------------------------
# Per-candidate tracking
# ---------------------------------------------------------------------------

class CandidateTracker:
    """Live state for one of the day's (at most 2) candidates -- the
    engine keeps one of these per candidate, updated as candles close
    and (once a position opens) as LTP ticks arrive."""

    def __init__(self, date: str, symbol: str, direction: str,
                ema21_series: pd.Series, atr14_series: pd.Series,
                first_candle_low: float, first_candle_high: float,
                rank: int, sector: str | None = None, sector_ratio: float | None = None,
                sector_gate_pass: bool = False, sig_range_low: float | None = None,
                sig_range_high: float | None = None, ema50_series: pd.Series | None = None,
                fvg_lo: float | None = None, fvg_hi: float | None = None,
                rng_atr: float | None = None, rng_atr_gate_pass: bool = False,
                window_start: str = strat.SIGNAL_WINDOW_START):
        self.date = date
        self.symbol = symbol
        self.direction = direction
        self.ema21_series = ema21_series
        self.atr14_series = atr14_series
        # v5.4 §5n -- the fair-value-gap veto zone, from the day's 09:15
        # and 09:25 candles -- fixed for the whole day like sig_range_low/
        # high, no mid-day refresh needed (both source candles are fully
        # known and unchanging well before this tracker is even built).
        self.fvg_lo = fvg_lo
        self.fvg_hi = fvg_hi
        # v5.4 §5m -- the signal candle's own trend filter. None (not
        # just an all-NaN series) would mean "filter off" to step_candle()
        # -- run_live() always builds a real series (see tracker
        # construction below), so this is adopted/on for every live
        # tracker; kept as a constructor default only so other callers
        # (tests) aren't forced to supply one.
        self.ema50_series = ema50_series
        # v3 Spec §4 -- this candidate's rank in the day's top-5 pool,
        # used ONLY to break ties when two-or-more candidates confirm a
        # breakout at the exact same candle timestamp (lower rank wins).
        self.rank = rank
        # v2 Spec §3.2 step 1b -- the day's 09:15 candle's own low/high,
        # fixed for the whole day (never refreshed, unlike ema21_series/
        # atr14_series which need the newest candle appended each boundary).
        self.first_candle_low = first_candle_low
        self.first_candle_high = first_candle_high
        # v5.4 §5i.1 -- the one-sided signal gate's own fixed reference
        # range (09:20+09:25 candles' low/high), separate from the 09:15
        # first-candle values above. None fails closed -- see
        # intraday_strategy.signal_in_range().
        self.sig_range_low = sig_range_low
        self.sig_range_high = sig_range_high
        # v2 Spec §6 -- resolved once at 09:30 (resolve_sector_gates()),
        # looked up (not recomputed) the moment a breakout triggers.
        self.sector = sector
        self.sector_ratio = sector_ratio
        self.sector_gate_pass = sector_gate_pass
        # v5.4 §5s -- resolved once at 09:30 (resolve_rng_atr_gate()),
        # same lookup-not-recompute convention as the sector gate above.
        self.rng_atr = rng_atr
        self.rng_atr_gate_pass = rng_atr_gate_pass
        # v5.4 §5u -- the checkpoint candle this candidate first entered
        # the rolling top-N at, PER TRACKER (not a single day-level value
        # any more) -- a candidate admitted at, say, the 09:40 checkpoint
        # must never be evaluated against candles before the 09:35 one,
        # which it structurally couldn't have been known to qualify
        # against. strat.checkpoint_candle(entry_checkpoint).
        self.window_start = window_start
        self.signal_state = strat.new_signal_state()
        self.vol_min_so_far: float | None = None
        self.signal_db_id: int | None = None
        self.position_id: int | None = None
        self.done = False  # invalidated, or position fully closed -- nothing left to do today
        # Cached raw candle history (EMA_WARMUP_DAYS deep), set by the
        # caller right after construction. Performance-critical: each
        # candle-close boundary used to re-fetch this whole ~120-day
        # history per candidate just to pick up ONE new candle (measured
        # 2026-09-17: ~1.2-1.4s/symbol, i.e. up to ~6s sequential for a
        # full 5-candidate pool, most of it wasted re-downloading days
        # already known) -- that blocked the tick-driven stop/target/
        # entry checks for the SAME 6s once every 5 minutes, on live
        # market data. Instead, each boundary now fetches only a small
        # recent window (~0.11s/symbol, measured) and merges it into this
        # cached frame before recomputing ema21_series/atr14_series -- see
        # run_live()'s per-boundary loop.
        self.hist: pd.DataFrame | None = None
        # v5.2 EMA-trail: the newest CLOSED candle label already checked
        # against the trail EMA for this tracker's open position (so a
        # boundary is never evaluated twice, and a skipped boundary is
        # caught up in order rather than lost).
        self.trail_checked_through = pd.Timestamp.min
        # Pending background re-check of the active signal's own candle
        # (see SIGNAL_RECHECK_OFFSETS_S / _service_signal_rechecks()).
        self.recheck: dict | None = None
        # Entry-candle 1-minute-close rule (check_intracandle_exit()):
        # the minute currently being watched inside the entry candle and
        # the last LTP seen in it -- that LTP becomes the minute's close
        # once the next minute starts. In memory only: after a restart
        # mid-candle, check_entry_candle_close() still catches a 5-min
        # close beyond the stop.
        self.ec_minute: pd.Timestamp | None = None
        self.ec_last: float | None = None


def process_candle(tracker: CandidateTracker, ts: pd.Timestamp, row: pd.Series) -> dict | None:
    """One closed 5-min candle for one candidate -- advances its signal
    state (step_candle()) only. Returns the raw event dict (see
    step_candle()'s docstring), or None if nothing happened or
    tracker.done already.

    v3 Spec §4's causal multi-candidate walk requires collecting every
    candidate's "triggered" event at the SAME boundary FIRST, sorting by
    rank, then applying the day's shared 2-slot cap -- so unlike v2,
    this function does NOT itself call _open_position_from_trigger() on
    a trigger; the caller (run_live()'s boundary-processing block) does,
    only for the entries that actually win a slot after that sort. The
    tracker is marked done the instant it triggers regardless of what
    happens next (Spec v3 §4: resolved the moment a breakout confirms,
    whether or not it ends up winning a slot).

    Caller must update tracker.vol_min_so_far with this candle's own
    volume (running min, inclusive) BEFORE calling this -- see
    step_candle()'s docstring for why (the running min starts at 09:15,
    two candles before the signal window itself opens at 09:30)."""
    if tracker.done or tracker.position_id is not None:
        # A position is already open (triggered by this same candle's
        # close just above, or by a live tick before this candle even
        # closed -- see check_tick_entry()) -- step_candle() would
        # otherwise keep hunting for a brand-new signal candle on every
        # subsequent close and could trigger a SECOND, unmanaged entry
        # for a candidate that already has one open (each candidate
        # gets at most one position per day, Spec.md §4).
        return None
    e21 = tracker.ema21_series.get(ts)
    sig_atr = tracker.atr14_series.get(ts)
    e50 = tracker.ema50_series.get(ts) if tracker.ema50_series is not None else None
    new_state, event = strat.step_candle(
        tracker.signal_state, ts, row, tracker.direction, e21, sig_atr, tracker.vol_min_so_far,
        tracker.first_candle_low, tracker.first_candle_high,
        tracker.sig_range_low, tracker.sig_range_high, e50=e50,
        fvg_lo=tracker.fvg_lo, fvg_hi=tracker.fvg_hi)
    tracker.signal_state = new_state

    if event is None:
        return None

    if event["type"] == "invalidated":
        if tracker.signal_db_id is not None:
            idb.update_signal_status(tracker.signal_db_id, "invalidated")
        # Always recorded here too (not just when a signal happened to be
        # active) -- a candidate invalidated on its very first eligible
        # candle never has a signal_db_id at all, and would otherwise
        # leave the Dashboard with no way to tell "invalidated" apart
        # from "still watching" for the rest of the day.
        idb.mark_candidate_status(tracker.date, tracker.symbol, "invalidated")
        tracker.done = True
        return event

    if event["type"] == "signal_formed":
        # §5l -- re-signal removed: "replaced_expired" is True when this
        # same candle just killed a DIFFERENT signal (the old continuation
        # gate/window exhausted) before qualifying as an ordinary fresh
        # signal in its own right, all within the same step_candle() call
        # -- retire that old row as "expired" (step_candle() never emits
        # a separate signal_expired event for it) before creating the new
        # one, so the Dashboard/tradebook still shows both lines.
        if event.get("replaced_expired") and tracker.signal_db_id is not None:
            idb.update_signal_status(tracker.signal_db_id, "expired")
        tracker.signal_db_id = idb.create_signal(
            tracker.date, tracker.symbol, str(event["time"]), event["high"], event["low"], event["atr"])
        return event

    if event["type"] == "signal_expired":
        if tracker.signal_db_id is not None:
            idb.update_signal_status(tracker.signal_db_id, "expired")
        tracker.signal_db_id = None
        return event

    if event["type"] == "triggered":
        if tracker.signal_db_id is not None:
            idb.update_signal_status(tracker.signal_db_id, "triggered")
        # Resolved the instant it triggers (Spec v3 §4) -- whether this
        # candidate actually gets a trade depends on the sector gate AND
        # the day's remaining slots, both applied by the caller after
        # collecting every candidate's trigger at this same boundary.
        tracker.done = True
        return event

    return event


def _candle_ohlcv(row: pd.Series) -> tuple:
    return tuple(round(float(row[k]), 4) for k in ("open", "high", "low", "close", "volume"))


def _fmt_ohlcv(v: tuple) -> str:
    o, h, l, c, vol = v
    return f"O {o} H {h} L {l} C {c} V {int(vol)}"


def _arm_signal_recheck(tracker: CandidateTracker, ts, pre_state: dict,
                        pre_vol_min: float | None, row: pd.Series) -> None:
    """Schedules the background re-checks of a just-formed signal's own
    candle. `pre_state`/`pre_vol_min` are the tracker's signal state and
    running volume min from BEFORE that candle was stepped, so the
    re-check can re-run the exact same step_candle() call on the settled
    candle."""
    close_at = pd.Timestamp(ts).to_pydatetime() + dt.timedelta(minutes=5)
    tracker.recheck = {
        "ts": ts, "pre_state": pre_state, "pre_vol_min": pre_vol_min,
        "seen": _candle_ohlcv(row),
        "due": [close_at + dt.timedelta(seconds=s) for s in SIGNAL_RECHECK_OFFSETS_S],
        "future": None}


def _fetch_recent_candles(symbol: str) -> pd.DataFrame:
    """Worker-thread body: network only, touches no tracker state."""
    return kite_client.fetch_intraday_candles(symbol, days=_REFRESH_WINDOW_DAYS, interval="5minute")


def _service_signal_rechecks(trackers: list[CandidateTracker], pool: ThreadPoolExecutor,
                             last_candle_ts, now: dt.datetime) -> None:
    """Called once per main-loop pass. Never blocks: it only submits a
    fetch to the worker pool or picks up one that has already finished
    (future.done()); validation itself is a few milliseconds of pandas.
    A failed fetch leaves the signal armed exactly as it is (fail open)."""
    for t in trackers:
        rc = t.recheck
        if rc is None:
            continue
        if (t.done or t.position_id is not None
                or t.signal_state.get("active_signal") is None
                or (last_candle_ts is not None and last_candle_ts > rc["ts"])):
            # Triggered / resolved / superseded by a newer candle already
            # stepped on the old data -- nothing left to correct.
            t.recheck = None
            continue
        fut = rc["future"]
        if fut is None:
            if rc["due"] and now >= rc["due"][0]:
                rc["due"].pop(0)
                rc["future"] = pool.submit(_fetch_recent_candles, t.symbol)
            elif not rc["due"]:
                t.recheck = None
            continue
        if not fut.done():
            continue
        rc["future"] = None
        try:
            _apply_signal_recheck(t, fut.result())
        except Exception as e:  # noqa: BLE001 -- fail open, the signal stays armed
            print(f"{now:%H:%M:%S} {t.symbol}: signal re-check skipped ({e}) -- signal kept as armed")


def _apply_signal_recheck(t: CandidateTracker, delta: pd.DataFrame) -> None:
    rc = t.recheck
    ts = rc["ts"]
    row_df = delta[delta.index == ts]
    if row_df.empty:
        return
    row = row_df.iloc[0]
    seen = _candle_ohlcv(row)
    if seen == rc["seen"]:
        return  # unchanged since last look
    before = rc["seen"]
    rc["seen"] = seen
    hist = pd.concat([t.hist, delta])
    hist = hist[~hist.index.duplicated(keep="last")].sort_index()
    hist = _closed_only(hist, ts)
    e21_s, atr_s = strat.ema21(hist["close"]), strat.atr14(hist)
    e50_s = strat.ema_n(hist["close"], 50) if t.ema50_series is not None else None
    vol = float(row["volume"])
    vmin = vol if rc["pre_vol_min"] is None else min(rc["pre_vol_min"], vol)
    new_state, ev = strat.step_candle(
        rc["pre_state"], ts, row, t.direction, e21_s.get(ts), atr_s.get(ts), vmin,
        t.first_candle_low, t.first_candle_high, t.sig_range_low, t.sig_range_high,
        e50=e50_s.get(ts) if e50_s is not None else None, fvg_lo=t.fvg_lo, fvg_hi=t.fvg_hi)
    # Adopt the settled data either way -- the next boundary would anyway.
    t.hist, t.ema21_series, t.atr14_series, t.vol_min_so_far = hist, e21_s, atr_s, vmin
    if e50_s is not None:
        t.ema50_series = e50_s
    now = dt.datetime.now()
    what = f"{_fmt_ohlcv(before)} -> {_fmt_ohlcv(seen)}"
    etype = ev["type"] if ev else None
    old = t.signal_state.get("active_signal") or {}
    if etype == "signal_formed":
        new = new_state["active_signal"]
        t.signal_state = new_state
        if (new["hi"], new["lo"]) != (old.get("hi"), old.get("lo")):
            if t.signal_db_id is not None:
                idb.update_signal_levels(t.signal_db_id, float(new["hi"]), float(new["lo"]),
                                         float(new["atr"]))
            print(f"{now:%H:%M:%S} {t.symbol}: signal candle {ts:%H:%M} settled ({what}) -- "
                  f"still a signal, levels {old.get('hi')}/{old.get('lo')} -> {new['hi']}/{new['lo']}")
        else:
            print(f"{now:%H:%M:%S} {t.symbol}: signal candle {ts:%H:%M} settled ({what}) -- still a signal")
        return
    if etype == "triggered":
        # Only possible when an OLDER signal was active before this candle
        # and the settled candle breaks it out -- never act on an entry
        # from a re-check; keep the armed signal as it is.
        print(f"{now:%H:%M:%S} {t.symbol}: signal candle {ts:%H:%M} settled ({what}) -- "
              f"would confirm an earlier signal instead; kept as armed")
        return
    t.signal_state = new_state
    if t.signal_db_id is not None:
        idb.update_signal_status(t.signal_db_id, "revised_away")
    t.signal_db_id = None
    t.recheck = None
    if etype == "invalidated":
        t.done = True
        idb.mark_candidate_status(t.date, t.symbol, "invalidated")
    print(f"{now:%H:%M:%S} {t.symbol}: signal WITHDRAWN -- candle {ts:%H:%M} settled ({what}) "
          f"and no longer qualifies ({etype or 'no signal'})")
    _push(f"KK Trading — {t.symbol} signal withdrawn",
          f"The {ts:%H:%M} signal candle settled differently after its close ({what}) and "
          f"no longer meets the signal rule -- the armed entry was cancelled before any order.")


def _open_position_from_trigger(tracker: CandidateTracker, event: dict,
                                capital_alloc: float, risk_budget: float, mode: str) -> dict:
    """Shared by both trigger paths -- process_candle()'s candle-close
    "triggered" event (step_candle()) and check_tick_trigger()'s live-
    tick equivalent -- so a breakout is sized/recorded identically no
    matter which one detected it first.

    v2 Spec §6 -- the sector-confirmation gate is checked HERE, right
    after a breakout triggers and before any sizing/order placement --
    it can only ever drop THIS candidate's trade, never affect the
    other candidate. tracker.sector_gate_pass was resolved once, at
    whichever checkpoint first admitted this candidate (v5.4 §5u: 09:30
    for the day's initial pool, or 09:35/09:40/09:45 for a later rolling
    entrant -- resolve_sector_gates() either way), not recomputed now."""
    if not tracker.sector_gate_pass:
        tracker.done = True
        idb.mark_candidate_status(tracker.date, tracker.symbol, "sector_gate_failed")
        _sector_detail = (f"{tracker.sector or 'unresolved'}, ratio {tracker.sector_ratio:.2f}"
                         if tracker.sector_ratio is not None
                         else f"{tracker.sector or 'unresolved'}, no data")
        _push(f"KK Trading — {tracker.symbol} trade dropped (sector gate)",
             f"Breakout triggered but {tracker.symbol}'s sector ({_sector_detail}) "
             f"didn't confirm {tracker.direction} -- no trade taken ({mode} mode).")
        return {"type": "sector_gate_failed", "sector": tracker.sector,
               "sector_ratio": tracker.sector_ratio}

    # v5.4 §5s -- same post-trigger, drop-only-this-candidate placement
    # as the sector gate just above. tracker.rng_atr_gate_pass was
    # resolved once, at whichever checkpoint first admitted this
    # candidate (same v5.4 §5u timing as sector_gate_pass above), not
    # recomputed now.
    if not tracker.rng_atr_gate_pass:
        tracker.done = True
        idb.mark_candidate_status(tracker.date, tracker.symbol, "rng_atr_gate_failed")
        _rng_atr_detail = (f"{tracker.rng_atr:.2f}" if tracker.rng_atr is not None else "no data")
        _push(f"KK Trading — {tracker.symbol} trade dropped (vol-regime floor)",
             f"Breakout triggered but {tracker.symbol}'s daily range/ATR14 ({_rng_atr_detail}) "
             f"is below the {strat.MIN_RNG_ATR} floor -- no trade taken ({mode} mode).")
        return {"type": "rng_atr_gate_failed", "rng_atr": tracker.rng_atr}

    entry_price, stop_price = event["entry_price"], event["stop_price"]
    qty = strat.position_size(capital_alloc, risk_budget, entry_price, stop_price)
    if qty <= 0:
        tracker.done = True
        return {"type": "entry_skipped_zero_qty"}
    target = strat.target_price(entry_price, stop_price, tracker.direction)
    order_id = None
    if mode == "live":
        side = "BUY" if tracker.direction == strat.LONG else "SELL"
        order_id = kite_client.place_order(
            tracker.symbol, qty, side, product="MIS", order_type="SL",
            price=entry_price, trigger_price=entry_price)
    tracker.position_id = idb.record_new_position(
        tracker.date, tracker.symbol, tracker.direction, str(event["entry_time"]),
        entry_price, stop_price, target, qty, mode,
        signal_time=str(event["signal_time"]), order_id=order_id)
    capital_used = qty * entry_price  # notional deployed -- qty x fill price, not margin/leverage
    _push(f"KK Trading — {tracker.symbol} position opened ({mode})",
         f"{tracker.direction} qty {qty} @ ₹{entry_price:.2f} (₹{capital_used:,.2f} deployed) -- "
         f"stop ₹{stop_price:.2f}, target ₹{target:.2f}")
    return {"type": "position_opened", "position_id": tracker.position_id,
           "qty": qty, "entry_price": entry_price, "stop_price": stop_price, "target": target,
           "capital_used": capital_used}


def check_tick_entry(tracker: CandidateTracker, ltp: float, now: dt.datetime,
                     capital_alloc: float, risk_budget: float, mode: str,
                     day_state: dict) -> dict | None:
    """Tick-driven counterpart to process_candle()'s candle-close trigger
    check (Spec.md §6.2) -- called on every live tick for a candidate
    that has an active signal but no position yet, so a breakout is
    caught the instant price crosses the trigger level rather than
    waiting up to 5 minutes for the candle to close. No-ops once
    tracker.done, a position already exists, or the day's trade slots
    (`day_state["slots_remaining"]`, Spec v3 §4) are already used up.

    Note: unlike the candle-close path, this does NOT (and cannot) check
    the v3 confirm-color rule -- a live tick has no "candle color" until
    that candle closes. A tick-driven trigger is a reasonable-but-not-
    identical-to-backtest approximation for this reason (see Spec v3
    §9's live-vs-candle-close audit); it is still gated by the sector
    gate and the day's slot cap exactly like the candle-close path."""
    if tracker.done or tracker.position_id is not None or day_state["slots_remaining"] <= 0:
        return None
    event = strat.check_tick_trigger(tracker.signal_state, tracker.direction, ltp, now)
    if event is None:
        return None
    # Mirror step_candle()'s own state mutation on trigger (clears
    # active_signal) so the candle-close path, if it still runs for this
    # boundary, doesn't see a stale active signal and re-trigger it.
    tracker.signal_state = dict(tracker.signal_state, active_signal=None, breakout_counter=0)
    if tracker.signal_db_id is not None:
        idb.update_signal_status(tracker.signal_db_id, "triggered")
    tracker.done = True  # resolved the instant it triggers (Spec v3 §4)
    result = _open_position_from_trigger(tracker, event, capital_alloc, risk_budget, mode)
    if result["type"] == "position_opened":
        day_state["slots_remaining"] -= 1
        # Start watching the entry minute from the fill, so it has a close
        # even if no further tick arrives before the minute ends.
        tracker.ec_minute = pd.Timestamp(now).floor("min")
        tracker.ec_last = float(result["entry_price"])
    return result


def _closed_only(hist: pd.DataFrame | None, boundary: pd.Timestamp) -> pd.DataFrame | None:
    """NO-LOOK-AHEAD guard: keeps only candles whose label is <= the last
    fully CLOSED candle's label (`boundary`). A candle's label is its
    OPEN time, so anything labeled after `boundary` is still forming (or
    hasn't started) and its close/EMA contribution is not yet knowable."""
    if hist is None:
        return None
    return hist[hist.index <= boundary]


def _floor5(ts: pd.Timestamp) -> pd.Timestamp:
    """The 5-minute candle label (open time) containing `ts`."""
    ts = pd.Timestamp(ts)
    return ts.replace(second=0, microsecond=0, nanosecond=0) - pd.Timedelta(minutes=ts.minute % 5)


def check_intracandle_exit(tracker: CandidateTracker, ltp: float, now: dt.datetime,
                           mode: str) -> dict | None:
    """v5.4 exit, tick-driven part (§2.2/§5b/§5i.2). Between candle
    closes, watch LTP against the open position's stop/target:

    1. STOP/BREAKEVEN first, always. Before the first half books, the
       ORIGINAL stop protects the full remaining quantity (the v5
       spec's prose said the runner rides with no stop at all; the
       validated backtest code and v5.2's own exit-path table, e.g.
       "EMA5-trail -> stop: 89 positions", said otherwise -- corrected
       here). Once the first half IS booked (fixed target or the EMA
       trail), §5b's breakeven rule shifts the level protecting the
       runner from the original stop up (LONG) / down (SHORT) to the
       ENTRY PRICE -- checked here, before the target/touch block below,
       so it can only ever take effect from the tick after the booking
       confirmed, never the same tick.
    2. TARGET, only until first touched: price reaching the 1:2R target
       no longer books the first half there by default. Where the target
       sits vs EMA10 (§5i.2 -- EMA5 is no longer consulted at all) of the
       last COMPLETED candle (never the still-forming touch candle -- no
       look-ahead) decides whether to DEFER (persist target_touch_time +
       trail_ema, sell nothing; the trail itself is checked at candle
       closes by step_position_boundary()) or, if EMA10 doesn't apply,
       book the first half at the fixed target exactly like v5.1.

    No-ops entirely if this tracker has no open position. Target
    checking additionally no-ops while `now` is still inside the
    position's own ENTRY CANDLE (v5.4 §5i.3, as specified: no intrabar
    TARGET check applies to the entry candle itself -- the backtest has
    no tick data either way, so a target touch there is deferred to the
    next candle onward exactly as before).

    STOP on the entry candle -- the 1-MINUTE-CLOSE rule (adopted
    2026-12-09, replacing the at-the-stop intrabar exit of d547e35): a
    tick through the stop inside the entry candle does NOT exit. Instead
    the last LTP seen in each minute, from the fill on, stands in for
    that minute's close; when a minute ends with its close beyond the
    stop, the FULL position exits right then, at the current price (a
    market order in live mode). From the next 5-min candle on, the
    normal tick stop applies. The backtest models the same rule from
    1-minute candles (intraday_backtest._entry_candle_minute_exit()).
    Measured 2021-12..2026-12 against the at-the-stop rule: CAGR 36.9%
    vs 33.0% (+48.5R -- entry-candle wicks had been stopping out 7 big
    winners, e.g. BSOFT 2022-12-01 +17.1R), worst trade -2.75R vs -1.22R
    (a minute can close well past the stop). The check runs before the
    stop check below, so the entry candle's last minute is judged on its
    close before the next candle's tick stop could fire at the stop
    price. check_entry_candle_close() stays as the fallback for a 5-min
    close beyond the stop that ticks missed (feed outage, restart)."""
    if tracker.position_id is None:
        return None
    pos = idb.get_position(tracker.position_id)
    if pos is None or pos["status"] != "open":
        return None
    entry_label = _floor5(pd.Timestamp(pos["entry_time"]))
    in_entry_candle = _floor5(now) == entry_label

    direction = pos["direction"]
    already_took_target = pos["qty_remaining"] < pos["qty"]
    if not already_took_target and (in_entry_candle or tracker.ec_minute is not None):
        minute = pd.Timestamp(now).floor("min")
        if tracker.ec_minute is not None and minute > tracker.ec_minute:
            closed_px = tracker.ec_last
            tracker.ec_minute = None
            beyond = (closed_px <= pos["stop_price"]) if direction == strat.LONG \
                else (closed_px >= pos["stop_price"])
            if beyond:
                print(f"{now:%H:%M:%S} {pos['symbol']}: entry-candle 1-min close {closed_px:.2f} "
                      f"beyond stop {pos['stop_price']:.2f} -- exiting at {ltp:.2f}")
                return _close_leg(tracker, pos, "stop", pos["qty_remaining"], ltp, now, mode)
        if in_entry_candle:
            if tracker.ec_minute is None or minute >= tracker.ec_minute:
                tracker.ec_minute, tracker.ec_last = minute, float(ltp)
            return None  # no tick stop and no target inside the entry candle
        tracker.ec_minute = None

    active_stop = pos["entry_price"] if already_took_target else pos["stop_price"]
    hit_stop = ltp <= active_stop if direction == strat.LONG else ltp >= active_stop
    if hit_stop:
        leg_type = "breakeven" if already_took_target else "stop"
        return _close_leg(tracker, pos, leg_type, pos["qty_remaining"], active_stop, now, mode)
    if in_entry_candle:
        return None  # target stays deferred until the next candle (§5i.3, unchanged)
    if already_took_target:
        return None  # runner survives this tick; nothing else to check until squareoff

    # Target logic applies only once: not yet touched.
    if pos.get("target_touch_time") is not None:
        return None
    hit_target = ltp >= pos["target_price"] if direction == strat.LONG else ltp <= pos["target_price"]
    if not hit_target:
        return None

    half = pos["qty"] // 2
    # EMA10 from the last COMPLETED candle only (§5i.2).
    last_closed = _last_closed_candle_label(now)
    closed = _closed_only(getattr(tracker, "hist", None), last_closed)
    e10 = None
    if closed is not None and not closed.empty:
        e10 = strat.ema_n(closed["close"], strat.TRAIL_EMA_SLOW).iloc[-1]
    trail = strat.choose_trail_ema(direction, pos["target_price"], e10)

    if half <= 0:
        # A 1-share position can't be split -- mark touched (so this isn't
        # re-evaluated every tick) and let it ride whole; stop/squareoff
        # still apply.
        idb.mark_target_touched(tracker.position_id, str(now), None)
        return None
    if trail is None:
        # EMA10 doesn't apply -> v5.1 behavior: book the first half at
        # the fixed target price right now (runner's stop becomes
        # breakeven starting the NEXT tick, via already_took_target above).
        idb.mark_target_touched(tracker.position_id, str(now), None)
        return _close_leg(tracker, pos, "target", half, pos["target_price"], now, mode)

    idb.mark_target_touched(tracker.position_id, str(now), trail)
    _push(f"KK Trading — {pos['symbol']} target touched ({mode})",
         f"1:2R target {pos['target_price']:.2f} reached -- first-half booking "
         f"deferred, trailing EMA{trail}; original stop still protects the full position.")
    return {"type": "target_touched", "trail_ema": trail, "target": pos["target_price"],
            "ema10": float(e10)}


def check_entry_candle_close(tracker: CandidateTracker, boundary: pd.Timestamp, now: dt.datetime,
                             mode: str) -> dict | None:
    """v5.4 §5i.3 -- the "entry-candle close" rule, ported EXACTLY as
    specified: no intrabar stop check applies to the entry candle
    itself (check_intracandle_exit() suppresses all tick-driven
    checking for that same window -- see its own docstring); the ONLY
    check on the entry candle is its own CLOSE versus the stop,
    evaluated once, the moment that candle actually closes. If breached,
    the FULL position closes at that CLOSE price (not the stop price) --
    a deliberate, accepted trade-off: the realized loss can overshoot
    the position's sized risk budget (spec's own measured bound: mean
    1.30R, median 1.19R, max 2.40R across the affected trades). Normal
    intrabar stop/target behavior resumes from the next candle onward,
    unaffected by this.

    Must be called from the per-boundary loop that processes newly
    CLOSED candles, once per boundary. No-ops for any boundary other
    than this position's own entry candle, for a tracker with no open
    position, or if this isn't a brand-new (nothing booked yet)
    position -- this rule only ever concerns the very first candle."""
    if tracker.position_id is None:
        return None
    pos = idb.get_position(tracker.position_id)
    if pos is None or pos["status"] != "open" or pos["qty_remaining"] != pos["qty"]:
        return None
    entry_candle_label = _floor5(pd.Timestamp(pos["entry_time"]))
    if boundary != entry_candle_label:
        return None
    if tracker.hist is None:
        return None
    row = tracker.hist[tracker.hist.index == boundary]
    if row.empty:
        return None
    close_px = float(row.iloc[0]["close"])
    direction = pos["direction"]
    breached = (close_px <= pos["stop_price"]) if direction == strat.LONG else (close_px >= pos["stop_price"])
    if not breached:
        return None
    return _close_leg(tracker, pos, "entry_candle_close", pos["qty_remaining"], close_px, now, mode)


def _refresh_position_hist(tracker: CandidateTracker, boundary: pd.Timestamp) -> bool:
    """Merges a small recent window of closed candles into tracker.hist
    (same pattern as the signal path -- keep the NEWEST value for any
    overlapping label, since a just-closed candle can still settle for a
    few minutes) and drops anything labeled after `boundary`. Returns
    False (leaving hist untouched) if the fetch fails, so a transient API
    error can't take down the engine loop while a position is open."""
    try:
        delta = kite_client.fetch_intraday_candles(tracker.symbol, days=_REFRESH_WINDOW_DAYS,
                                                   interval="5minute")
    except Exception as e:
        print(f"[intraday_engine] {tracker.symbol}: candle refresh failed -- {e}")
        return False
    merged = pd.concat([tracker.hist, delta]) if tracker.hist is not None else delta
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    tracker.hist = _closed_only(merged, boundary)
    return True


def step_position_boundary(tracker: CandidateTracker, boundary: pd.Timestamp, now: dt.datetime,
                           mode: str, live_price_fn) -> dict | None:
    """v5.2 exit, candle-close part (spec §1 steps 3-5). Called once per
    newly CLOSED candle (label `boundary`) for a tracker with an open
    position -- independent of the day's remaining trade slots.

    While the first-half booking is deferred: for each closed candle
    AFTER the touch candle (the touch candle itself is excluded, like the
    backtest), compare that candle's own close to that same candle's own
    trail EMA. The first candle closing through it (LONG: below, SHORT:
    above) books 50% at the NEXT candle's open.

    NO LOOK-AHEAD: only candles labeled <= `boundary` (fully closed) are
    ever examined; the fill is the next candle's open only if that candle
    is ALREADY closed in hist (catch-up case) -- otherwise it's the live
    price right now, i.e. the first price after the crossing candle
    closed, never the crossing candle's own close (a value the order
    could not actually have traded at)."""
    if tracker.position_id is None:
        return None
    pos = idb.get_position(tracker.position_id)
    if pos is None or pos["status"] != "open":
        return None
    if pos["qty_remaining"] < pos["qty"]:
        return None  # first half already booked -- nothing candle-close-driven left

    _refresh_position_hist(tracker, boundary)  # keeps EMAs current for the touch decision too

    touch_time, span = pos.get("target_touch_time"), pos.get("trail_ema")
    if touch_time is None or span is None or pd.isna(span) or tracker.hist is None:
        return None
    span = int(span)
    touch_label = _floor5(touch_time)
    hist = _closed_only(tracker.hist, boundary)
    ema = strat.ema_n(hist["close"], span)
    start = max(touch_label, tracker.trail_checked_through)  # strictly AFTER the touch candle
    todo = hist[(hist.index > start) & (hist.index <= boundary)]
    tracker.trail_checked_through = boundary
    for ts, row in todo.iterrows():
        if not strat.trail_crossed(pos["direction"], float(row["close"]), ema.get(ts)):
            continue
        later = hist[hist.index > ts]
        if not later.empty:
            fill_px = float(later.iloc[0]["open"])   # next candle already closed: exact open
        else:
            fill_px = live_price_fn()
            if fill_px is None:
                fill_px = float(row["close"])        # last resort only; no live price available
        half = pos["qty"] // 2
        if half <= 0:
            return None
        return _close_leg(tracker, pos, f"ema{span}_trail_exit", half, fill_px, now, mode)
    return None


def force_squareoff(tracker: CandidateTracker, ltp: float, now: dt.datetime, mode: str) -> dict | None:
    """Spec §5.4 -- force-close, time-driven regardless of price. Called
    by run_live() once its own loop exits at the configured squareoff
    time (15:10:00 by default) -- ahead of Zerodha's 15:25:00 equity MIS
    auto-square-off (from 2026-12-07; 15:12:00 for CAS stocks before),
    the actual broker-enforced cutoff this code trades against. Matches
    the backtest's own squareoff-price convention (simulate_exit_v54(),
    the squareoff-labeled candle's OPEN, at that same real time -- corrected
    2026-10-21 from the candle's close/15:15:00, which this code never
    actually waits for) -- see run_live()'s own comment on this exact
    point."""
    if tracker.position_id is None:
        return None
    pos = idb.get_position(tracker.position_id)
    if pos is None or pos["status"] != "open":
        return None
    return _close_leg(tracker, pos, "squareoff", pos["qty_remaining"], ltp, now, mode)


def _close_leg(tracker: CandidateTracker, pos: dict, leg_type: str, qty: int,
              exit_price: float, now: dt.datetime, mode: str) -> dict:
    side = "SELL" if pos["direction"] == strat.LONG else "BUY"
    order_id = None
    if mode == "live":
        order_id = kite_client.place_order(pos["symbol"], qty, side, product="MIS", order_type="MARKET")
    sign = 1 if pos["direction"] == strat.LONG else -1
    gross = (exit_price - pos["entry_price"]) * qty * sign
    cost = strat.round_trip_cost(pos["entry_price"], exit_price, qty, direction=pos["direction"])
    net = gross - cost
    idb.close_position_leg(tracker.position_id, leg_type, qty, exit_price, str(now), gross, cost, net, order_id)
    if leg_type in ("stop", "squareoff", "breakeven", "entry_candle_close"):
        # All four always close the FULL remaining quantity (breakeven
        # is the §5b runner exit, entry_candle_close is §5i.3's own
        # full-position exit) -- nothing left for this tracker to do for
        # the rest of the day.
        tracker.done = True
    _push(f"KK Trading — {pos['symbol']} {leg_type} hit ({mode})",
         f"qty {qty} @ ₹{exit_price:.2f} -- net P&L ₹{net:+,.2f}")
    return {"type": "leg_closed", "leg_type": leg_type, "qty": qty, "exit_price": exit_price, "net_pnl": net}


# ---------------------------------------------------------------------------
# Real-time loop -- run_live() itself is not unit-testable (wall-clock,
# real Kite session); everything it calls above is.
# ---------------------------------------------------------------------------

def _prev_close_and_0925(symbols: list[str], today: dt.date) -> tuple[dict[str, float], dict[str, float]]:
    """Fetches, for each symbol: previous trading day's daily close, and
    today's 09:25-candle close (= price at 09:30 real time). A symbol
    missing either is silently excluded (matches the validated scratch
    script's own dropna behavior, see intraday_strategy.day_bias's
    caller in run_selection()).

    Fast path: ONE batched kite.quote() call (kite_client.get_quote_
    with_change()) for every symbol at once -- measured 2026-09-15:
    0.15s for 204 symbols, vs ~72s for the old one-symbol-at-a-time
    historical-candle loop (Kite's historical API has no batch mode;
    quote() does). quote()'s own last_price becomes the "09:25 candle
    close" value -- Spec.md's own definition of that value IS "price at
    09:30 real time", so this is a direct read of the same thing, not
    an approximation of a different one. Relies on this function only
    ever being called right at/after 09:30 (true today: run_live()'s
    only call site is immediately after _wait_until(09:30)) -- calling
    it much later in the day would make last_price stale for this
    purpose, since it's no longer close to 09:30.

    Falls back to the old slow-but-robust per-symbol historical-candle
    fetch ONLY for symbols the batched call (and the settlement-suffix
    retry below) didn't return usable data for (rare -- e.g. a
    newly-listed stock quote() doesn't recognize yet), so a handful of
    stragglers can't silently degrade the whole run back to 72s."""
    close_0925, prev_close = {}, {}
    try:
        quotes = kite_client.get_quote_with_change(symbols)
        for sym, q in quotes.items():
            if q.get("last_price"):
                close_0925[sym] = float(q["last_price"])
            if q.get("prev_close"):
                prev_close[sym] = float(q["prev_close"])
    except Exception as e:
        print(f"[intraday_engine] batched quote() fetch failed, falling back to "
             f"per-symbol fetch for all {len(symbols)} symbols -- {e}")

    missing = [s for s in symbols if s not in close_0925 or s not in prev_close]
    if missing:
        # A "missing" symbol is often NOT actually missing data -- NSE
        # temporarily moves a stock into a trade-for-trade/surveillance
        # settlement segment, which changes its Kite trading symbol to
        # e.g. "HFCL-BE" instead of "HFCL", while the underlying company
        # keeps trading completely normally. Confirmed live 2026-09-17:
        # HFCL had real, current quote data the whole time under -BE;
        # treating it as genuinely missing would have wrongly failed the
        # sector gate (Spec v2 §6/§10.3) closed for a stock that wasn't
        # actually missing anything. Tried BEFORE the slow per-symbol
        # historical-candle fallback below, since it's one more cheap
        # batch call, not a real fallback path.
        suffix_keys = [f"{s}{suf}" for s in missing for suf in _NSE_SETTLEMENT_SUFFIXES]
        try:
            suffix_quotes = kite_client.get_quote_with_change(suffix_keys)
        except Exception as e:
            suffix_quotes = {}
            print(f"[intraday_engine] settlement-suffix retry fetch failed -- {e}")
        for s in missing:
            for suf in _NSE_SETTLEMENT_SUFFIXES:
                q = suffix_quotes.get(f"{s}{suf}")
                if q and q.get("last_price") and q.get("prev_close"):
                    close_0925[s] = float(q["last_price"])
                    prev_close[s] = float(q["prev_close"])
                    break

    missing = [s for s in symbols if s not in close_0925 or s not in prev_close]
    if missing:
        print(f"[intraday_engine] {len(missing)} symbol(s) still missing after the "
             f"batched quote() + settlement-suffix retry -- falling back to per-symbol "
             f"fetch for those")
    today_ts = pd.Timestamp(today)
    for sym in missing:
        try:
            daily = kite_client.fetch_daily_candles(sym, days=10)
            prior = daily[daily.index.normalize() < today_ts]
            if not prior.empty:
                prev_close[sym] = float(prior["close"].iloc[-1])
            intraday = kite_client.fetch_intraday_candles(sym, days=2, interval="5minute")
            row = intraday[intraday.index == today_ts + pd.Timedelta(hours=9, minutes=25)]
            if not row.empty:
                close_0925[sym] = float(row["close"].iloc[0])
        except Exception as e:
            print(f"[intraday_engine] {sym}: fallback prev_close/0925 fetch failed -- {e}")
        time.sleep(0.1)
    return close_0925, prev_close


def _wait_until(target: dt.time) -> None:
    now = dt.datetime.now()
    target_dt = dt.datetime.combine(now.date(), target)
    if now < target_dt:
        time.sleep((target_dt - now).total_seconds())


def _last_closed_candle_label(now: dt.datetime) -> dt.datetime:
    """The label (start time) of the most recently FULLY CLOSED 5-min
    candle as of `now` -- e.g. at 09:37, the candle labeled 09:30
    (covering 09:30-09:35) is the last one closed; the candle labeled
    09:35 (covering 09:35-09:40) is still forming. Getting this off by
    one candle would make the engine try to process a bar that hasn't
    closed yet (caught during review, before ever running live)."""
    floor = now.replace(second=0, microsecond=0) - dt.timedelta(minutes=now.minute % 5)
    return floor - dt.timedelta(minutes=5)


def _get_live_ltp(ticker: live_ticker.LiveTicker, token: int, symbol: str) -> float | None:
    """Prefers the live WebSocket tick; falls back to a one-off REST
    get_ltp() call if the feed has gone stale (e.g. mid-reconnect) or
    hasn't produced a tick for this token yet, so a quiet patch in the
    feed can't silently freeze trigger/stop/target checks."""
    age = ticker.last_tick_age(token)
    if age is not None and age <= TICK_STALE_SECONDS:
        return ticker.get_ltp(token)
    try:
        return kite_client.get_ltp([symbol])[symbol]
    except Exception as e:
        print(f"[intraday_engine] {symbol}: REST LTP fallback failed -- {e}")
        return ticker.get_ltp(token)


def _build_tracker(c: dict, date_str: str, today: dt.date, window_start: str) -> CandidateTracker | None:
    """Builds one candidate's full day-fixed state (continuous EMA21/
    ATR14/EMA50 series, the 09:15 first-candle low/high, the 09:20+09:25
    one-sided-signal reference range, the FVG veto zone, and the running
    vol-min seed) from a fresh history fetch, and wraps it in a
    CandidateTracker. Returns None (after marking the candidate
    "invalidated") if the 09:15 candle itself is missing -- can't safely
    build the first-candle gate without it.

    Extracted from run_live()'s own initial-candidate-construction loop
    (v5.4 §5u) so the SAME logic builds a tracker whether `c` came from
    the day's FIRST selection (09:30, or 09:45 on a retry day) or from a
    later rolling re-selection (09:35/09:40/09:45) adding a fresh
    entrant mid-day -- one code path, not two that could quietly drift
    apart on exactly the kind of day-fixed state a late entrant most
    needs to get right."""
    sym = c["symbol"]
    hist = _retry_net(kite_client.fetch_intraday_candles, sym, days=EMA_WARMUP_DAYS,
                      interval="5minute", what=f"{sym} history")
    if hist is None or hist.empty:
        print(f"[intraday_engine] {sym}: no history after retries -- not tracked today")
        return None
    ema21_series = strat.ema21(hist["close"])
    atr14_series = strat.atr14(hist)
    # v5.4 §5m (adopted, supersedes §5l) -- the signal candle must
    # also close on the trend side of EMA50. EMA_WARMUP_DAYS=120 is
    # ~9,000 5-min candles, comfortably past the 50-candle min_periods
    # for any symbol with at least a few hours of trading history, so
    # this only ever fails closed (NaN) in a genuinely new listing's
    # first day or two.
    ema50_series = strat.ema_n(hist["close"], 50)
    today_so_far = hist[hist.index.normalize() == pd.Timestamp(today)]
    # v2 Spec §3.2 step 1b -- the day's very first (09:15) candle's
    # own low/high, captured once, fixed for the whole day.
    first_candle = today_so_far.loc[today_so_far.index == pd.Timestamp(today) + pd.Timedelta(hours=9, minutes=15)]
    if first_candle.empty:
        print(f"[intraday_engine] {sym}: 09:15 candle missing -- cannot apply the "
             f"first-candle gate safely, dropping this candidate for today.")
        idb.mark_candidate_status(date_str, sym, "invalidated")
        return None
    first_candle_low = float(first_candle.iloc[0]["low"])
    first_candle_high = float(first_candle.iloc[0]["high"])
    # v5.4 §5i.1 -- the one-sided signal gate's own fixed reference
    # range, from the 09:20 AND 09:25 candles specifically (distinct
    # from the 09:15 first_candle above). Both are already-closed
    # history by the time this runs (09:30+), same timing guarantee
    # as the 09:15 candle. Missing either -> fail closed (None),
    # matching signal_in_range()'s own fail-closed contract.
    c20 = today_so_far.loc[today_so_far.index == pd.Timestamp(today) + pd.Timedelta(hours=9, minutes=20)]
    c25 = today_so_far.loc[today_so_far.index == pd.Timestamp(today) + pd.Timedelta(hours=9, minutes=25)]
    if not c20.empty and not c25.empty:
        sig_range_low = min(float(c20.iloc[0]["low"]), float(c25.iloc[0]["low"]))
        sig_range_high = max(float(c20.iloc[0]["high"]), float(c25.iloc[0]["high"]))
    else:
        print(f"[intraday_engine] {sym}: 09:20/09:25 candle missing -- one-sided "
             f"signal gate fails closed, no fresh signal can form for this candidate today.")
        sig_range_low, sig_range_high = None, None
    # v5.4 §5n (adopted, supersedes §5m) -- the fair-value-gap veto
    # zone, from the SAME 09:15 (first_candle) and 09:25 (c25)
    # candles already fetched above -- no new data needed. (None,
    # None) when c25 is missing or there's genuinely no gap that day
    # -- both correctly leave the veto inert (see fvg_vetoed()).
    if not c25.empty:
        fvg_lo, fvg_hi = strat.fair_value_gap(first_candle_high, first_candle_low,
                                              float(c25.iloc[0]["high"]), float(c25.iloc[0]["low"]))
    else:
        fvg_lo, fvg_hi = None, None
    t = CandidateTracker(date_str, sym, c["direction"], ema21_series, atr14_series,
                        first_candle_low, first_candle_high, c["rank"],
                        sector=c.get("sector"), sector_ratio=c.get("sector_ratio"),
                        sector_gate_pass=c.get("sector_gate_pass", False),
                        sig_range_low=sig_range_low, sig_range_high=sig_range_high,
                        ema50_series=ema50_series, fvg_lo=fvg_lo, fvg_hi=fvg_hi,
                        rng_atr=c.get("rng_atr"), rng_atr_gate_pass=c.get("rng_atr_gate_pass", False),
                        window_start=window_start)
    t.hist = hist
    # Seed the running vol-min from today's pre-window candles (session
    # open through window_start) -- see step_candle()'s docstring; the
    # running min starts at session open, not at the signal-window
    # start. v5.4 §5o/§5u: window_start can be later than 09:30 (a
    # 09:45-retry day, or a candidate this tracker's own LATER rolling
    # checkpoint just admitted) -- so candles between 09:30 and
    # window_start would never be seen by EITHER this seed OR the
    # per-boundary update (which only runs from window_start onward)
    # unless the seed's own cutoff also extends to cover them. max()
    # keeps the existing 09:30 cutoff exactly as before when
    # window_start is earlier (the normal, first-checkpoint case).
    _cutoff_hm = max(dt.time(9, 30), dt.datetime.strptime(window_start, "%H:%M").time())
    _cutoff_ts = pd.Timestamp(today).replace(hour=_cutoff_hm.hour, minute=_cutoff_hm.minute)
    pre_window = today_so_far.loc[today_so_far.index < _cutoff_ts]
    t.vol_min_so_far = float(pre_window["volume"].min()) if not pre_window.empty else None
    return t


def run_live(mode: str = "paper") -> None:
    """Entry point: `python intraday_engine.py` (paper mode) during real
    market hours. Idles/exits immediately on a non-trading day."""
    today = dt.date.today()
    if not nse_holidays.is_trading_day(today):
        print(f"{dt.datetime.now():%d %b %Y %H:%M:%S} Not an NSE trading day -- exiting.")
        return
    date_str = today.isoformat()
    starting_capital = config.STRATEGY.get(
        "intraday_live_capital" if mode == "live" else "intraday_paper_capital",
        DEFAULT_PAPER_CAPITAL)
    idb.ensure_capital_seeded(mode, starting_capital)

    # Read once per run: an Admin change takes effect at the next engine
    # start. resolve_squareoff_time() falls back to 15:10 on a bad value.
    squareoff_str = strat.resolve_squareoff_time(config.STRATEGY)
    squareoff_at = dt.datetime.strptime(squareoff_str, "%H:%M").time()
    print(f"Squareoff time: {squareoff_str}")

    print(f"Waiting for 09:30 ({dt.datetime.now():%H:%M:%S} now)...")
    _wait_until(dt.time(9, 30))

    nifty50 = mkt.fetch_nifty50_constituents()
    # v5.4 §0.10 -- UNIVERSE_RAW, not UNIVERSE. config.UNIVERSE's skip list
    # ("Skip stocks from scanner") is a POSITIONAL-trading preference whose
    # own Admin help scopes it to the Screener, Live Rebalance and
    # backtest.py; every current entry is reason "Higher Stock Value",
    # which is about sizing a positional holding, not an intraday trade at
    # 5x leverage on a 0.50% risk budget. Reading UNIVERSE here was
    # silently excluding 6 F&O names (BOSCHLTD, FORCEMOT, PAGEIND,
    # POWERINDIA, SHREECEM, SOLARINDS) from LIVE intraday selection.
    fno_syms = list(config.UNIVERSE_RAW)
    all_syms = sorted(set(nifty50) | set(fno_syms))
    print(f"Fetching 09:25 close + prev close for {len(all_syms)} symbols...")
    close_0925, prev_close = _prev_close_and_0925(all_syms, today)

    sel = run_selection(date_str, nifty50, fno_syms, close_0925, prev_close, mode)
    print(f"nifty_ratio={sel['nifty_ratio']:.2f}  day_bias={sel['day_bias']}  "
         f"candidates={sel['candidates']}")

    if sel["day_bias"] is None:
        # v5.4 §5o -- one retry 15 minutes later before sitting out the
        # day: if the 09:30 check landed in the neutral gap, wait for
        # the 09:40-labelled candle to close and recheck breadth there.
        # A rescued day takes its bias AND its candidate ranking from
        # the 09:45 close only (never mixed with the discarded 09:30
        # data) -- close_0925/prev_close are overwritten with the retry
        # snapshot below so every downstream use (sector gate, tracker
        # construction) is automatically consistent with whichever
        # checkpoint actually decided the day.
        print(f"09:30 check neutral (ratio {sel['nifty_ratio']:.2f}) -- "
             f"waiting for the 09:45 retry ({dt.datetime.now():%H:%M:%S} now)...")
        _wait_until(dt.time(9, 45))
        close_0925, prev_close = _prev_close_and_0925(all_syms, today)
        sel = run_selection(date_str, nifty50, fno_syms, close_0925, prev_close, mode,
                            checkpoint="09:45")
        print(f"09:45 retry: nifty_ratio={sel['nifty_ratio']:.2f}  day_bias={sel['day_bias']}  "
             f"candidates={sel['candidates']}")

    if sel["day_bias"] is None:
        print("No clear day bias (09:30 or 09:45) -- no trading today.")
        _push("KK Trading — no intraday trade today",
             f"NIFTY 50 first-15m ratio was {sel['nifty_ratio']:.2f} at the 09:45 retry -- "
             f"doesn't clear the LONG (>{strat.BIAS_RATIO_LONG_MIN}) or SHORT "
             f"(<{strat.BIAS_RATIO_SHORT_MAX}) threshold either. Sitting out today ({mode} mode).")
        return
    if not sel["candidates"]:
        print("Day bias set but no valid candidates -- no trading today.")
        _push("KK Trading — no intraday trade today",
             f"Day bias was {sel['day_bias']} (ratio {sel['nifty_ratio']:.2f}) "
             f"but no valid F&O candidates found. Sitting out today ({mode} mode).")
        return

    # v2 Spec §6.4 -- resolve each candidate's sector-confirmation-gate
    # ratio ONCE here, right after selection, using this checkpoint's own
    # snapshot data (extended with any sector constituents not already
    # covered) -- fixed for THIS candidate's whole day once resolved,
    # looked up (never recomputed) the moment a breakout later triggers
    # (see _open_position_from_trigger()). v5.4 §5u: this is only the
    # INITIAL batch (09:30, or 09:45 on a retry day) -- any candidate a
    # later rolling checkpoint admits gets the identical treatment inside
    # _rolling_reselect(), which pushes its own notification below.
    resolve_sector_gates(date_str, sel["candidates"], close_0925, prev_close, today)
    # v5.4 §5s -- same timing/placement as the sector gate just above.
    resolve_rng_atr_gate(date_str, sel["candidates"])

    _cands_df = idb.get_candidates(date_str)

    def _one_cand_summary(r: pd.Series) -> str:
        head = f"#{int(r['rank'])} {r['symbol']} ({r['ret_first15_pct']:+.2f}%)"
        sector_bit = (f"sector={r['sector']} ratio={r['sector_ratio']:.2f} "
                     f"gate={'PASS' if r['sector_gate_pass'] else 'FAIL'}"
                     if pd.notna(r['sector_ratio']) else "sector=unresolved")
        rng_bit = (f"rngATR={r['rng_atr']:.2f} {'PASS' if r['rng_atr_gate_pass'] else 'FAIL'}"
                  if pd.notna(r['rng_atr']) else "rngATR=no data")
        return f"{head} {sector_bit} {rng_bit}"

    _cand_summary = ", ".join(_one_cand_summary(r) for _, r in _cands_df.iterrows())
    _checkpoint_bit = (f"{sel['checkpoint']} retry" if sel["checkpoint"] == "09:45"
                       else f"{sel['checkpoint']}, more may be added through 09:45 via rolling re-selection")
    _push(f"KK Trading — {sel['day_bias']} day ({mode})",
         f"NIFTY 50 ratio {sel['nifty_ratio']:.2f} -> {sel['day_bias']}. "
         f"Initial candidates ({_checkpoint_bit}): {_cand_summary}")

    max_trades_per_day = config.STRATEGY.get("intraday_max_trades_per_day", strat.MAX_TRADES_PER_DAY)
    leverage = config.STRATEGY.get("intraday_leverage", strat.LEVERAGE)
    risk_pct_per_trade = config.STRATEGY.get(
        "intraday_risk_pct_per_trade", strat.MAX_RISK_PCT_PER_TRADE * 100) / 100

    capital = idb.get_capital(mode)["current_capital"]
    capital_alloc = (capital / max_trades_per_day) * leverage
    risk_budget = capital * risk_pct_per_trade

    # v5.4 §5o -- on a day rescued by the 09:45 retry, no signal may be
    # evaluated before the 09:40-labelled candle (today's shortlist
    # wasn't knowable any earlier). v5.4 §5u: on a PRIMARY day this is
    # now the FIRST checkpoint's window_start only -- each candidate
    # added later by a rolling re-selection gets its OWN, later
    # window_start (see _build_tracker() below), not this one.
    window_start = "09:40" if sel["checkpoint"] == "09:45" else strat.SIGNAL_WINDOW_START

    trackers = [t for c in sel["candidates"]
               if (t := _build_tracker(c, date_str, today, window_start)) is not None]

    # Live tick feed (WebSocket, not REST polling) -- all candidates'
    # trigger/stop/target checks below react to real ticks as they
    # arrive instead of a fixed poll cadence. See live_ticker.py.
    inst_map = kite_client.instrument_map()
    token_by_symbol = {t.symbol: inst_map[t.symbol] for t in trackers if t.symbol in inst_map}
    ticker = live_ticker.LiveTicker({tok: sym for sym, tok in token_by_symbol.items()})
    ticker.start()

    # v3 Spec §4 -- the day's shared trade-slot cap, mutated by both the
    # candle-close path (below) and the tick-driven path
    # (check_tick_entry()) -- a single dict so both share the same live
    # count rather than each keeping its own (which would let both
    # independently think a slot was free and double-fill it).
    day_state = {"slots_remaining": max_trades_per_day}

    # v5.4 §5u -- rolling re-rank at 09:35/09:40/09:45 on a PRIMARY day
    # only; a RETRY day (bias only resolved at 09:45) keeps today's
    # existing single-checkpoint behavior untouched -- the shortlist
    # itself wasn't knowable any earlier on such a day (§5u.1).
    is_retry_day = sel["checkpoint"] == "09:45"
    already_selected_symbols = {t.symbol for t in trackers}
    pending_reselect_checkpoints = [] if is_retry_day else ["09:35", "09:40", "09:45"]
    reselected_checkpoints_done: set[str] = set()

    def _squareoff_open() -> None:
        for t in trackers:
            if t.position_id is None:
                continue
            token = token_by_symbol.get(t.symbol)
            ltp = _get_live_ltp(ticker, token, t.symbol) if token is not None else None
            if ltp is None:
                try:
                    ltp = kite_client.get_ltp([t.symbol])[t.symbol]
                except Exception:
                    pos = idb.get_position(t.position_id)
                    ltp = pos["entry_price"] if pos else None
            if ltp is None:
                continue
            event = force_squareoff(t, ltp, dt.datetime.now(), mode)
            if event:
                print(f"squareoff {t.symbol}: {event}")

    crash: Exception | None = None
    try:
        last_candle_ts = None
        last_pos_candle_ts = None  # v5.2 trail step's own boundary tracker
        print(f"Entering intraday loop (09:30-{squareoff_str})...")
        recheck_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="signal-recheck")
        while True:
            now = dt.datetime.now()
            # Zerodha (the broker this account trades through) auto-
            # square-offs equity MIS positions at 15:25:00 real time
            # (from 2026-12-07; it was 15:12:00 for CAS/F&O stocks before
            # the unified 15:30 session) -- a hard broker-side cutoff,
            # not something this code can trade past. Exiting this loop
            # at the configured squareoff (15:10:00 by default, Admin
            # caps it at 15:20) leaves a buffer for order placement/fill
            # latency before that cutoff -- force_squareoff() fires right
            # at this moment, at whatever the real-time LTP is. CORRECTED 2026-10-21: the
            # backtest's own squareoff-price convention (simulate_exit_
            # v54(), Spec v3 §9) used to use the "15:10"-labeled candle's
            # CLOSE (the price at 15:15:00, five minutes further along
            # than this code ever actually waits) -- an unreachable,
            # overly optimistic assumption for one of the most common
            # exit paths there is. It now uses that same candle's OPEN
            # instead (~15:10:00, matching this loop's own real-time
            # exit), so there's no longer a real divergence between what
            # the backtest measures and what live/paper can achieve here.
            if now.time() >= squareoff_at:
                break

            boundary = _last_closed_candle_label(now)

            # v5.4 §5u -- rolling re-selection: the instant the candle a
            # pending checkpoint ranks on has just closed, re-run
            # selection and fold in any new top-N entrant. Checked BEFORE
            # the per-tracker boundary processing below, so a symbol
            # admitted at this exact boundary is already in `trackers`
            # (with its own correct, later window_start) by the time
            # that processing reaches it -- no one-boundary gap.
            for _cp in pending_reselect_checkpoints:
                if (_cp not in reselected_checkpoints_done
                        and boundary.strftime("%H:%M") == strat.checkpoint_candle(_cp)):
                    reselected_checkpoints_done.add(_cp)
                    # tries=1: a partial reselect may already have recorded
                    # candidates, so a failed one is skipped, not repeated.
                    _new_cands = _retry_net(_rolling_reselect, date_str, _cp, all_syms, fno_syms,
                                            sel["day_bias"], already_selected_symbols, today, mode,
                                            tries=1, what=f"{_cp} rolling re-select") or []
                    _new_window_start = strat.checkpoint_candle(_cp)
                    for _c in _new_cands:
                        _nt = _build_tracker(_c, date_str, today, _new_window_start)
                        if _nt is None:
                            continue
                        trackers.append(_nt)
                        already_selected_symbols.add(_nt.symbol)
                        _tok = inst_map.get(_nt.symbol)
                        if _tok is not None:
                            token_by_symbol[_nt.symbol] = _tok
                            ticker.add_tokens({_tok: _nt.symbol})
                        else:
                            print(f"[intraday_engine] {_nt.symbol}: no instrument token -- "
                                 f"tick-driven stop/target/entry checks won't cover it, "
                                 f"candle-close checks still will.")

            # v5.2 EMA-trail (candle-close part): for every OPEN position,
            # check the newly closed candle against its trail EMA. Its own
            # boundary tracker (NOT last_candle_ts) and deliberately outside
            # the `slots_remaining > 0` gate of the signal block below --
            # that gate stops all signal processing once both slots fill,
            # which is exactly when open positions most need this.
            if last_pos_candle_ts is None or boundary > last_pos_candle_ts:
                for t in trackers:
                    if t.position_id is None:
                        continue
                    # v5.4 s5i.3 -- the entry-candle close rule, checked
                    # once right as the entry candle itself closes, BEFORE
                    # the trail-boundary step below (which already no-ops
                    # for a position that hasn't touched target yet, so
                    # ordering is not load-bearing, just logical).
                    _ecev = check_entry_candle_close(t, boundary, dt.datetime.now(), mode)
                    if _ecev:
                        print(f"{boundary} {t.symbol}: {_ecev}")
                        continue  # position just closed -- nothing left to check this boundary
                    _tok = token_by_symbol.get(t.symbol)
                    _px_fn = (lambda _t=t, _k=_tok: _get_live_ltp(ticker, _k, _t.symbol)) \
                        if _tok is not None else (lambda: None)
                    _ev = step_position_boundary(t, boundary, dt.datetime.now(), mode, _px_fn)
                    if _ev:
                        print(f"{boundary} {t.symbol}: {_ev}")
                last_pos_candle_ts = boundary

            # v2 Spec §3.1 -- SIGNAL_WINDOW_START moved to "09:30" (the
            # candle labeled 09:30 is now itself eligible). v5.4 §5o/§5u:
            # the day-level window_start variable above is only ever the
            # FIRST checkpoint's own value now -- the actual per-boundary
            # eligibility check moved to PER TRACKER (t.window_start)
            # inside the loop below, since a candidate admitted by a
            # later rolling checkpoint has a later one of its own. Only
            # the day-wide dedup/slot-cap conditions stay gating this
            # whole block.
            if ((last_candle_ts is None or boundary > last_candle_ts)
                    and day_state["slots_remaining"] > 0):
                # v3 Spec §4 -- collect EVERY candidate's event at this
                # SAME boundary first; only after all of them have been
                # advanced do we sort the ones that triggered by rank and
                # apply the day's shared slot cap. Acting on each tracker
                # immediately as it's evaluated (as v1/v2 did, fine there
                # since it only ever had 2 candidates and no shared slot
                # cap to race over) would let whichever candidate simply
                # happens to iterate first claim a slot regardless of
                # rank, if two or more confirm at this exact timestamp --
                # this collect-then-sort step is what Spec v3 §4 requires
                # instead: ties broken by rank, not iteration order.
                fires_this_candle = []  # (rank, tracker, event)
                for t in trackers:
                    if t.done or t.position_id is not None:
                        # Once a position is open, EMA21/ATR14/vol tracking
                        # no longer matters (process_candle() would no-op
                        # anyway, see its own guard) -- skip the refetch
                        # below entirely rather than pay for it uselessly
                        # every 5 minutes until the position closes.
                        continue
                    if boundary.time() < dt.datetime.strptime(t.window_start, "%H:%M").time():
                        # v5.4 §5u -- this tracker's own entry checkpoint
                        # hasn't happened yet (a later rolling entrant) --
                        # not eligible for this boundary at all, same as
                        # every tracker used to be gated before its single
                        # shared window_start.
                        continue
                    # Refresh t.hist with just a SMALL recent window and
                    # merge it in, rather than re-fetching the whole
                    # ~120-day history every boundary -- the trackers'
                    # series were only ever set ONCE at setup time (before
                    # market open even finished its first 15 minutes), so
                    # t.ema21_series.get(ts)/t.atr14_series.get(ts) came
                    # back None for every candle closing after that
                    # snapshot, silently disabling both invalidation and
                    # signal formation for the whole day (confirmed live
                    # 2026-09-16: YESBANK's real 09:35 candle satisfied
                    # every signal condition when replayed offline with
                    # fresh series, but produced nothing live because
                    # sig_atr came back None from the frozen snapshot) --
                    # that bug's fix originally re-fetched the FULL
                    # history each time, which worked but cost ~1.2-1.4s/
                    # symbol (measured 2026-09-17), blocking the tick-
                    # driven stop/target/entry checks below for up to ~6s
                    # across a full 5-candidate pool, once every 5 minutes,
                    # on live market data. A small window (days=3, safely
                    # covers today + a weekend/holiday gap) measured at
                    # ~0.11s/symbol instead -- merged into the cached
                    # t.hist (keeping the newest value for any overlapping
                    # timestamp, since a just-closed candle's own data can
                    # still settle/revise slightly for a few minutes after
                    # its close -- confirmed live 2026-09-17) before
                    # recomputing the continuous EMA21/ATR14 series.
                    delta = _retry_net(kite_client.fetch_intraday_candles, t.symbol,
                                       days=_REFRESH_WINDOW_DAYS, interval="5minute",
                                       what=f"{t.symbol} {boundary:%H:%M} candle refresh")
                    if delta is None:
                        # Skip this symbol for this one candle; the next
                        # boundary's 3-day window re-merges it, so the
                        # EMA/ATR series catch up automatically.
                        continue
                    row_df = delta[delta.index == boundary]
                    if row_df.empty:
                        continue
                    t.hist = pd.concat([t.hist, delta])
                    t.hist = t.hist[~t.hist.index.duplicated(keep="last")].sort_index()
                    t.hist = _closed_only(t.hist, boundary)  # no look-ahead: never a forming candle
                    t.ema21_series = strat.ema21(t.hist["close"])
                    t.atr14_series = strat.atr14(t.hist)
                    # v5.4 §5m -- same frozen-snapshot bug class as the
                    # ema21/atr14 refresh above (2026-09-16 YESBANK fix):
                    # without refreshing this too, ema50_series would stay
                    # pinned to its 09:15-ish initial snapshot all day,
                    # silently going stale (though its own NaN-fails-closed
                    # behavior means staleness here would block signals
                    # rather than wrongly admit them -- still wrong, just a
                    # safer failure direction than the original bug).
                    t.ema50_series = strat.ema_n(t.hist["close"], 50)
                    row = row_df.iloc[0]
                    _pre_state, _pre_vol = t.signal_state, t.vol_min_so_far
                    t.vol_min_so_far = (row["volume"] if t.vol_min_so_far is None
                                       else min(t.vol_min_so_far, row["volume"]))
                    event = process_candle(t, boundary, row)
                    if event and event["type"] == "triggered":
                        fires_this_candle.append((t.rank, t, event))
                    elif event:
                        if event["type"] == "signal_formed":
                            _arm_signal_recheck(t, boundary, _pre_state, _pre_vol, row)
                            print(f"{boundary} {t.symbol}: {event} "
                                  f"candle[{_fmt_ohlcv(_candle_ohlcv(row))}] "
                                  f"read {dt.datetime.now():%H:%M:%S}")
                        else:
                            print(f"{boundary} {t.symbol}: {event}")
                last_candle_ts = boundary

                for rank, t, event in sorted(fires_this_candle, key=lambda x: x[0]):
                    if day_state["slots_remaining"] <= 0:
                        # Lost the tie / day already filled by an earlier
                        # candidate this same boundary -- t.done is already
                        # True (set in process_candle() the instant it
                        # triggered), no position opened, nothing more to do.
                        print(f"{boundary} {t.symbol}: triggered but day's "
                             f"{max_trades_per_day} slots already filled -- no trade")
                        continue
                    result = _open_position_from_trigger(t, event, capital_alloc, risk_budget, mode)
                    print(f"{boundary} {t.symbol}: {result}")
                    if result["type"] == "position_opened":
                        day_state["slots_remaining"] -= 1

            # Non-blocking: picks up finished background re-checks of each
            # armed signal's own candle (see SIGNAL_RECHECK_OFFSETS_S).
            _service_signal_rechecks(trackers, recheck_pool, last_candle_ts, dt.datetime.now())

            for t in trackers:
                # BUGFIX 2026-09-18: `done` means "stop searching for a NEW
                # entry" (set the instant a trigger fires, Spec v3 §4) --
                # it does NOT mean "nothing left to watch for this
                # candidate." A tracker with an OPEN position still has
                # `done=True` (set the moment it triggered) but must keep
                # being checked here for its stop/target, or it silently
                # loses tick-driven exit monitoring for the rest of the
                # day the instant it opens -- confirmed live: ATHERENERG's
                # stop was breached and sat unclosed for several minutes
                # because this exact guard skipped it every single tick
                # after entry, until a manual intervention closed it. Only
                # skip a tracker that's BOTH done AND has no open position
                # (invalidated / expired / sector-gate-failed / slots-
                # filled -- genuinely nothing left to do for it).
                if t.done and t.position_id is None:
                    continue
                token = token_by_symbol.get(t.symbol)
                if token is None:
                    continue
                ltp = _get_live_ltp(ticker, token, t.symbol)
                if ltp is None:
                    continue
                now2 = dt.datetime.now()
                # Tick-driven entry, restored -- catches a breakout the
                # instant a live tick crosses the trigger level rather than
                # waiting up to 5 minutes for the candle to close. This can
                # NEVER fire during the signal candle itself: active_signal
                # is only ever set inside step_candle() once that candle has
                # actually CLOSED (intraday_strategy.py's step_candle(),
                # bottom branch) -- so the earliest any live tick can be
                # checked against a trigger is already within the candle
                # immediately following the signal candle, never before.
                if t.position_id is None:
                    event = check_tick_entry(t, ltp, now2, capital_alloc, risk_budget, mode, day_state)
                else:
                    event = check_intracandle_exit(t, ltp, now2, mode)
                if event:
                    print(f"{now2:%H:%M:%S} {t.symbol}: {event}")

            if day_state["slots_remaining"] <= 0:
                # v3 Spec §4 -- "the outer timestamp loop then breaks --
                # no further candles are processed for that day, for any
                # remaining candidate." Any candidate still watching (not
                # yet done) has nothing left it could do -- mark it done
                # so the tick loop above also stops touching it, but keep
                # the process itself alive (still need to watch any OPEN
                # position's stop/target/squareoff through end of day).
                for t in trackers:
                    if t.position_id is None and not t.done:
                        t.done = True
                        idb.mark_candidate_status(t.date, t.symbol, "day_slots_filled")

            time.sleep(CHECK_INTERVAL_SECONDS)

        print(f"{squareoff_str} -- squaring off any remaining open positions "
             "(ahead of Zerodha's 15:25 MIS auto-square-off)...")
        _squareoff_open()
    except Exception as e:  # noqa: BLE001 -- safety net, re-raised below
        # Anything the loop didn't handle: don't leave positions unmanaged
        # and the day's P&L unbooked. Square off what's open NOW, book the
        # day, alert, then re-raise so the job still reports a failure.
        crash = e
        traceback.print_exc()
        _push(f"KK Trading — ⚠️ intraday engine error ({mode})",
             f"{type(e).__name__}: {str(e)[:150]} -- squaring off open positions and "
             f"stopping for today.")
        try:
            _squareoff_open()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    finally:
        ticker.stop()
        try:
            recheck_pool.shutdown(wait=False, cancel_futures=True)
        except NameError:
            pass

    # Sum every leg closed today (target/stop legs closed earlier in the
    # loop, plus the squareoff legs just above) straight from the DB --
    # a single source of truth, no separate running total to keep in sync.
    all_legs_today = idb.get_legs(date=date_str, mode=mode)
    total_day_pnl = float(all_legs_today["net_pnl"].sum()) if not all_legs_today.empty else 0.0
    new_capital = idb.apply_day_pnl(mode, total_day_pnl)
    print(f"\nDay done. Net P&L: Rs.{total_day_pnl:+,.2f}  New capital: Rs.{new_capital:,.2f}")
    _push(f"KK Trading — intraday day done ({mode})",
         f"Net P&L ₹{total_day_pnl:+,.2f} -- new capital ₹{new_capital:,.2f}")
    if crash is not None:
        raise crash


if __name__ == "__main__":
    import sys
    # config.STRATEGY["intraday_live_enabled"] (Admin page checkbox) is the
    # single source of truth for which mode a plain, no-flags invocation
    # runs in -- this is what makes "check the box, save" alone enough:
    # a scheduled daily launch runs this exact same command every trading
    # day with no flags, so whichever mode it trades in is decided
    # entirely by whatever's saved in Admin, not by a human remembering to
    # type --live that morning (or forgetting to remove it).
    #
    # --paper forces paper regardless (a deliberate manual safety valve,
    # e.g. testing on a day live is otherwise enabled). --live is accepted
    # for explicit intent/backward compatibility but can NOT bypass the
    # config gate if it's off -- there is no command-line way to place a
    # real order without first opting in from the Admin page.
    live_enabled = config.STRATEGY.get("intraday_live_enabled", False)
    if "--paper" in sys.argv:
        _mode = "paper"
    else:
        _mode = "live" if live_enabled else "paper"
        if "--live" in sys.argv and not live_enabled:
            print("intraday_live_enabled is off in config.STRATEGY -- refusing --live, "
                 "running paper mode instead.")
    run_live(mode=_mode)
