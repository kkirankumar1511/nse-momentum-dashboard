"""
NSE F&O (derivatives-eligible) universe.

Source: https://www.nseindia.com/api/underlying-information
        -> data.UnderlyingList[].symbol

The NSE API rejects bare requests: it needs a browser-like User-Agent plus
cookies obtained by first hitting the homepage. This module handles that,
caches the list to disk (it only changes when NSE revises F&O eligibility,
roughly twice a year), and falls back to a bundled snapshot if the network
or NSE is unavailable — so the dashboard never dies because NSE is down.

Why restrict to F&O names for this strategy:
  * They are the most liquid stocks on NSE -> minimal slippage, which matters
    because slippage is what kills momentum edges in live trading.
  * They can be hedged or exited via options/futures if a position goes wrong.
  * NSE's F&O eligibility rules themselves screen for market cap, median
    quarter-sigma order size and market-wide position limits, so the list is
    a decent liquidity filter maintained by the exchange for free.
"""

from __future__ import annotations

import datetime as dt
import json
import os

import requests

CACHE_PATH = os.path.join("cache", "fno_universe.json")
CACHE_MAX_AGE_DAYS = 7

NSE_HOME = "https://www.nseindia.com"
NSE_API = "https://www.nseindia.com/api/underlying-information"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/125.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/market-data/equity-derivatives-watch",
}

# Bundled snapshot (fetched 2026-07-15, 210 symbols). Used only if the live
# API is unreachable. Refresh with: python fno_universe.py --refresh
FALLBACK_FNO = [
    "360ONE", "ABB", "APLAPOLLO", "AUBANK", "ADANIENSOL", "ADANIENT",
    "ADANIGREEN", "ADANIPORTS", "ADANIPOWER", "ABCAPITAL", "ALKEM", "AMBER",
    "AMBUJACEM", "ANGELONE", "APOLLOHOSP", "ASHOKLEY", "ASIANPAINT", "ASTRAL",
    "AUROPHARMA", "DMART", "AXISBANK", "BSE", "BAJAJ-AUTO", "BAJFINANCE",
    "BAJAJFINSV", "BAJAJHLDNG", "BANDHANBNK", "BANKBARODA", "BANKINDIA",
    "BDL", "BEL", "BHARATFORG", "BHEL", "BPCL", "BHARTIARTL", "BIOCON",
    "BLUESTARCO", "BOSCHLTD", "BRITANNIA", "CGPOWER", "CANBK", "CDSL",
    "CHOLAFIN", "CIPLA", "COALINDIA", "COCHINSHIP", "COFORGE", "COLPAL",
    "CAMS", "CONCOR", "CROMPTON", "CUMMINSIND", "DLF", "DABUR", "DALBHARAT",
    "DELHIVERY", "DIVISLAB", "DIXON", "DRREDDY", "ETERNAL", "EICHERMOT",
    "EXIDEIND", "FORCEMOT", "NYKAA", "FORTIS", "GAIL", "GVT&D", "GMRAIRPORT",
    "GLENMARK", "GODFRYPHLP", "GODREJCP", "GODREJPROP", "GRASIM", "HCLTECH",
    "HDFCAMC", "HDFCBANK", "HDFCLIFE", "HAVELLS", "HEROMOTOCO", "HINDALCO",
    "HAL", "HINDPETRO", "HINDUNILVR", "HINDZINC", "POWERINDIA", "HYUNDAI",
    "ICICIBANK", "ICICIGI", "ICICIPRULI", "IDFCFIRSTB", "ITC", "INDIANB",
    "IEX", "IOC", "IRFC", "IREDA", "INDUSTOWER", "INDUSINDBK", "NAUKRI",
    "INFY", "INOXWIND", "INDIGO", "JINDALSTEL", "JSWENERGY", "JSWSTEEL",
    "JIOFIN", "JUBLFOOD", "KEI", "KPITTECH", "KALYANKJIL", "KAYNES",
    "KFINTECH", "KOTAKBANK", "LTF", "LICHSGFIN", "LTM", "LT", "LAURUSLABS",
    "LICI", "LODHA", "LUPIN", "M&M", "MANAPPURAM", "MANKIND", "MARICO",
    "MARUTI", "MFSL", "MAXHEALTH", "MAZDOCK", "MOTILALOFS", "MPHASIS", "MCX",
    "MUTHOOTFIN", "NBCC", "NHPC", "NMDC", "NTPC", "NATIONALUM", "NESTLEIND",
    "NAM-INDIA", "NUVAMA", "OBEROIRLTY", "ONGC", "OIL", "PAYTM", "OFSS",
    "POLICYBZR", "PGEL", "PIIND", "PNBHOUSING", "PAGEIND", "PATANJALI",
    "PERSISTENT", "PETRONET", "PIDILITIND", "POLYCAB", "PFC", "POWERGRID",
    "PREMIERENE", "PRESTIGE", "PNB", "RBLBANK", "RECLTD", "RADICO", "RVNL",
    "RELIANCE", "SBICARD", "SBILIFE", "SHREECEM", "SRF", "MOTHERSON",
    "SHRIRAMFIN", "SIEMENS", "SOLARINDS", "SONACOMS", "SBIN", "SAIL",
    "SUNPHARMA", "SUPREMEIND", "SUZLON", "SWIGGY", "TATACONSUM", "TVSMOTOR",
    "TCS", "TATAELXSI", "TMPV", "TATAPOWER", "TATASTEEL", "TECHM",
    "FEDERALBNK", "INDHOTEL", "PHOENIXLTD", "TITAN", "TORNTPHARM", "TRENT",
    "TIINDIA", "UNOMINDA", "UPL", "ULTRACEMCO", "UNIONBANK", "UNITDSPR",
    "VBL", "VEDL", "VMM", "IDEA", "VOLTAS", "WAAREEENER", "WIPRO", "YESBANK",
    "ZYDUSLIFE",
]


def fetch_fno_symbols_live(timeout: int = 15) -> list[str]:
    """Hit the NSE API with a warmed-up session. Raises on failure."""
    s = requests.Session()
    s.headers.update(HEADERS)
    s.get(NSE_HOME, timeout=timeout)          # sets cookies
    r = s.get(NSE_API, timeout=timeout)
    r.raise_for_status()
    payload = r.json()
    underlying = payload["data"]["UnderlyingList"]
    return sorted({row["symbol"].strip() for row in underlying if row.get("symbol")})


def _cache_age_days() -> float:
    if not os.path.exists(CACHE_PATH):
        return 1e9
    mtime = dt.datetime.fromtimestamp(os.path.getmtime(CACHE_PATH))
    return (dt.datetime.now() - mtime).total_seconds() / 86400


def get_fno_universe(force_refresh: bool = False,
                     verbose: bool = True) -> list[str]:
    """F&O symbols, preferring cache, then live API, then bundled fallback."""
    if not force_refresh and _cache_age_days() < CACHE_MAX_AGE_DAYS:
        with open(CACHE_PATH) as f:
            data = json.load(f)
        return data["symbols"]

    try:
        symbols = fetch_fno_symbols_live()
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        with open(CACHE_PATH, "w") as f:
            json.dump({"fetched": dt.datetime.now().isoformat(),
                       "symbols": symbols}, f, indent=1)
        if verbose:
            print(f"[fno] fetched {len(symbols)} F&O symbols from NSE")
        return symbols
    except Exception as e:
        if verbose:
            print(f"[fno] live fetch failed ({e})")
        if os.path.exists(CACHE_PATH):
            with open(CACHE_PATH) as f:
                symbols = json.load(f)["symbols"]
            if verbose:
                print(f"[fno] using stale cache ({len(symbols)} symbols, "
                      f"{_cache_age_days():.0f}d old)")
            return symbols
        if verbose:
            print(f"[fno] using bundled fallback ({len(FALLBACK_FNO)} symbols)")
        return list(FALLBACK_FNO)


def tradable_on_kite(symbols: list[str]) -> list[str]:
    """Drop any F&O symbol that has no NSE equity instrument on Kite
    (index underlyings, renamed/merged tickers)."""
    try:
        import kite_client
        valid = kite_client.instrument_map()
        return [s for s in symbols if s in valid]
    except Exception:
        return symbols


# ---------------------------------------------------------------------------
# Point-in-time F&O membership, for backtests
# ---------------------------------------------------------------------------
# The live engines use today's F&O list, which is right for today. A
# backtest that also uses today's list for every PAST day trades stocks
# that weren't in F&O yet and misses ones that have since been dropped
# (Nov 2026: IEX and IREDA were F&O stocks, dropped by 7 Dec; the backtest
# never saw them and its trades diverged from live's).
#
# Source: NSE's daily F&O bhavcopy -- every stock with a futures contract
# that day. One snapshot per week (the week's first trading day) is kept;
# NSE changes the list at most once a month, at a series rollover. Old
# symbols are mapped to today's names via NSE's symbol-change file so they
# line up with Kite's candle data (ZOMATO -> ETERNAL, AMIORG -> ACUTAAS).

HISTORY_PATH = os.path.join("cache", "fno_universe_history.json")
ARCHIVES = "https://nsearchives.nseindia.com"
_UDIFF_FROM = dt.date(2024, 7, 8)   # NSE switched the bhavcopy format here
SYMBOL_CHANGE_URL = f"{ARCHIVES}/content/equities/symbolchange.csv"

_history_cache: dict | None = None


def _bhavcopy_url(d: dt.date) -> str:
    if d >= _UDIFF_FROM:
        return f"{ARCHIVES}/content/fo/BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"
    mon = d.strftime("%b").upper()
    return (f"{ARCHIVES}/content/historical/DERIVATIVES/{d:%Y}/{mon}/"
            f"fo{d:%d}{mon}{d:%Y}bhav.csv.zip")


def _stock_futures_on(sess: requests.Session, d: dt.date, timeout: int = 30) -> set[str] | None:
    """Symbols with a stock-futures contract in that day's F&O bhavcopy,
    or None when there's no file for that day (holiday) or it failed."""
    import csv
    import io
    import zipfile
    try:
        r = sess.get(_bhavcopy_url(d), timeout=timeout)
        if r.status_code != 200 or not r.content.startswith(b"PK"):
            return None
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            text = z.read(z.namelist()[0]).decode("utf-8", "replace")
    except Exception:
        return None
    rows = csv.DictReader(io.StringIO(text))
    if d >= _UDIFF_FROM:
        syms = {row["TckrSymb"].strip() for row in rows if row.get("FinInstrmTp") == "STF"}
    else:
        syms = {row["SYMBOL"].strip() for row in rows if row.get("INSTRUMENT") == "FUTSTK"}
    return syms or None


def _symbol_renames(sess: requests.Session) -> dict[str, str]:
    """old symbol -> today's symbol, following chains (LTI -> LTIM -> LTM)."""
    import csv
    import io
    r = sess.get(SYMBOL_CHANGE_URL, timeout=30)
    r.raise_for_status()
    direct = {}
    for row in csv.reader(io.StringIO(r.text)):
        if len(row) >= 3 and row[1].strip() and row[2].strip() and row[1] != "OLD SYMBOL":
            direct[row[1].strip()] = row[2].strip()
    resolved = {}
    for old in direct:
        cur, seen = old, set()
        while cur in direct and cur not in seen:
            seen.add(cur)
            cur = direct[cur]
        resolved[old] = cur
    return resolved


def _load_history() -> dict:
    global _history_cache
    if _history_cache is None:
        if os.path.exists(HISTORY_PATH):
            with open(HISTORY_PATH) as f:
                _history_cache = json.load(f)
        else:
            _history_cache = {"snapshots": {}}
    return _history_cache


def build_history(start: dt.date, end: dt.date | None = None,
                  verbose: bool = True) -> int:
    """Downloads one F&O bhavcopy per ISO week in [start, end] that isn't
    already stored, and saves each week's stock-futures list (renamed to
    today's symbols) to HISTORY_PATH. Returns how many weeks were added.
    Safe to re-run: only missing weeks are fetched."""
    global _history_cache
    end = end or dt.date.today()
    hist = _load_history()
    snaps: dict[str, list[str]] = hist.setdefault("snapshots", {})
    have_weeks = {dt.date.fromisoformat(k).isocalendar()[:2] for k in snaps}
    sess = requests.Session()
    sess.headers.update(HEADERS)
    renames = _symbol_renames(sess)
    added = 0
    monday = start - dt.timedelta(days=start.weekday())
    while monday <= end:
        if monday.isocalendar()[:2] not in have_weeks:
            for d in (monday + dt.timedelta(days=i) for i in range(5)):
                if d < start or d > end:
                    continue
                syms = _stock_futures_on(sess, d)
                if syms:
                    snaps[d.isoformat()] = sorted({renames.get(s, s) for s in syms})
                    added += 1
                    if verbose:
                        print(f"[fno-history] {d}: {len(syms)} stocks")
                    break
        monday += dt.timedelta(days=7)
    hist["snapshots"] = dict(sorted(snaps.items()))
    hist["built"] = dt.datetime.now().isoformat(timespec="seconds")
    os.makedirs(os.path.dirname(HISTORY_PATH), exist_ok=True)
    with open(HISTORY_PATH, "w") as f:
        json.dump(hist, f, separators=(",", ":"))
    _history_cache = hist
    return added


def members_asof(d: dt.date) -> set[str] | None:
    """F&O stocks as of date d: the latest weekly snapshot on or before d.
    None when the history doesn't cover d (not built, or d is before its
    first snapshot, or its latest snapshot is over 10 days older than d)
    -- callers then fall back to today's list."""
    snaps = _load_history().get("snapshots", {})
    if not snaps:
        return None
    key = d.isoformat() if isinstance(d, dt.date) else str(d)[:10]
    best = None
    for k in snaps:  # sorted ascending
        if k <= key:
            best = k
        else:
            break
    if best is None or (dt.date.fromisoformat(key) - dt.date.fromisoformat(best)).days > 10:
        return None
    return set(snaps[best])


def members_between(start: dt.date, end: dt.date) -> set[str]:
    """Every stock that was in F&O at some snapshot in [start, end] (plus
    the snapshot in force at start) -- what a backtest over that range
    needs candle data for."""
    out = set(members_asof(start) or ())
    for k, syms in _load_history().get("snapshots", {}).items():
        if start.isoformat() <= k <= end.isoformat():
            out.update(syms)
    return out


def backtest_symbols(base: list[str], start: dt.date, end: dt.date,
                     exclude: set[str] | frozenset = frozenset()) -> list[str]:
    """`base` (today's list) plus every stock that was in F&O during
    [start, end], minus `exclude` (e.g. the positional skip list), limited
    to symbols Kite has candles for."""
    extra = members_between(start, end) - set(base) - set(exclude)
    return list(base) + sorted(tradable_on_kite(sorted(extra)))


if __name__ == "__main__":
    import sys
    if "--build-history" in sys.argv:
        start = dt.date.fromisoformat(sys.argv[sys.argv.index("--build-history") + 1])
        n = build_history(start)
        print(f"added {n} weekly snapshot(s) -> {HISTORY_PATH}")
        sys.exit(0)
    syms = get_fno_universe(force_refresh="--refresh" in sys.argv)
    print(f"{len(syms)} F&O underlyings")
    print(", ".join(syms))
