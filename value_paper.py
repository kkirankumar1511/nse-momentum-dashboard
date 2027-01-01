"""Value portfolio: NIFTY 500 stocks that are cheap for their sector and already rising, held until a wide stop.

Places no orders. momentum_paper.update() calls evening() with the day's prices; everything is kept in
cache/value/. The trades come from the same engine as Momentum 500 (momentum_portfolio.simulate), with the
fundamental score replaced by a cheapness rank.

Rules (strategies/N500_Momentum_Portfolio_Spec.md):
  cheap    price/earnings and price/book, each ranked inside the stock's own sector; top 40% count as cheap.
           Worked out at each month's last close and then never changed
  buy      monthly, next open: cheap, above the 200-day average, within 15% of the 52-week high, strongest
           6 and 12-month risers first, 20 equal stocks
  sell     a close 6 x ATR below the highest close since buying, or the market check. Cheapness and rank are
           never looked at again after buying
"""
from __future__ import annotations

import copy
import csv
import datetime as dt
import io
import json
import os
import pickle

import numpy as np
import pandas as pd
import requests

import momentum_paper as mp

DIR = os.path.join("cache", "value")
CHEAP_MIN = 60.0                       # cheapest 40% of the sector
SOUND_MIN = 65.0                       # fundamental score asked for in the comparison
RULES = {**mp.RULES, "weights": "equal", "fund_min": CHEAP_MIN, "atr_trail": 6.0, "drift": 99.0, "sip_topup": False,
         "hold_until_stop": True}
MONTHLY = {**RULES, "atr_trail": 4.0, "drift": 0.25, "hold_until_stop": False}    # the comparison: cheapness checked every month, sound companies only
PRACTICE = 500_000.0
FILING_DAYS = 550                      # older results do not count
BOOK_DAYS = 740                        # a missing book value may come from results up to two years before
FACE_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
LENDERS = "banking"
MIN_VALUED = 250                       # fewer means the filings are broken: keep last month's list
PLANNING = ("In the backtest over ten years (December 2016 to December 2026) this made about 17% a year before tax, but 13% in the last five years, "
            "with a worst fall of 24%. It was behind the NIFTY 500 from December 2016 to June 2019, and the rules were chosen on later years, "
            "so plan on 10 to 14% a year and a fall of 22 to 28%. The comparison version made about 18% in both spans.")


def _path(name):
    return os.path.join(DIR, name)


def load_state() -> dict:
    with open(_path("state.pkl"), "rb") as f:
        return pickle.load(f)


def save_state(s: dict) -> None:
    os.makedirs(DIR, exist_ok=True)
    with open(_path("state.tmp"), "wb") as f:
        pickle.dump(s, f)
    os.replace(_path("state.tmp"), _path("state.pkl"))


def new_state() -> dict:
    """splits {symbol: [(day, factor)]}: what earlier prices were multiplied with. face {bank: [(from day, face value)]}.
    cheap: one row per month end, 0-100 per symbol (100 = cheapest of its sector)."""
    return dict(splits={}, face={}, cheap=pd.DataFrame(dtype=float), anchor={}, books={})


# ---------------------------------------------------------------- cheapness

def _num(y: dict, k: str) -> float:
    v = y.get(k)
    return float("nan") if v is None else float(v)


def per_share(filing: dict, day, splits=(), face=()) -> tuple[float, float]:
    """(earnings, book value) per share on today's price scale, from the results known before `day`."""
    day = pd.Timestamp(day)
    rows = [y for y in filing.get("bs_years", []) if y.get("known_as_of") and pd.Timestamp(y["known_as_of"]).normalize() < day]
    if not rows:
        return np.nan, np.nan
    a = max(rows, key=lambda y: (y["period_end"], pd.Timestamp(y["known_as_of"])))
    if day >= pd.Timestamp(a["period_end"]) + pd.Timedelta(days=FILING_DAYS):
        return np.nan, np.nan
    known = pd.Timestamp(a["known_as_of"])
    pat, eps = _num(a, "pat"), _num(a, "eps_basic")
    if filing.get("taxonomy") == LENDERS and not np.isfinite(eps):       # banks do not report it in the filing: profit / (capital / face value)
        fv = [v for d, v in face if pd.Timestamp(d) <= known]
        cap = _num(a, "bank_capital")
        eps = pat * fv[-1] / cap if fv and cap > 0 else np.nan
    if not np.isfinite(eps) or eps == 0:
        return np.nan, np.nan
    for d, f in splits:
        if pd.Timestamp(d) > known.normalize():
            eps *= f
    eq = _num(a, "total_equity")
    if not eq > 0:
        since = pd.Timestamp(a["period_end"]) - pd.Timedelta(days=BOOK_DAYS)
        old = [y for y in sorted(rows, key=lambda y: pd.Timestamp(y["known_as_of"]))
               if _num(y, "total_equity") > 0 and pd.Timestamp(y["period_end"]) >= since]
        eq = _num(old[-1], "total_equity") if old else np.nan
    return eps, (eps * eq / pat if pat and eq > 0 else np.nan)


def ratios(filings: dict, prices: pd.Series, members, day, splits: dict, face: dict) -> pd.DataFrame:
    """Earnings and book value over price for every member with results."""
    out = {}
    for s in members:
        p = prices.get(s, np.nan)
        if s in filings and np.isfinite(p) and p > 0:
            e, b = per_share(filings[s], day, splits.get(s, ()), face.get(s, ()))
            out[s] = (e / p if abs(e / p) <= 1 else np.nan, b / p if b / p <= 10 else np.nan)
    return pd.DataFrame.from_dict(out, orient="index", columns=["ey", "by"], dtype=float)


def cheapness(r: pd.DataFrame, sector: dict) -> pd.Series:
    """0-100 inside the sector, 100 = cheapest. Loss makers and tiny sectors get none."""
    sec = pd.Series({s: sector.get(s) or "?" for s in r.index}, dtype=object)
    a, b = (r[c].groupby(sec).rank(pct=True) for c in ("ey", "by"))
    v = ((a + b) / 2).where(b.notna(), a)
    return (v * 100).where((r["ey"] > 0) & (sec.map(sec.value_counts()) > 4))


def month_ends(days: pd.DatetimeIndex) -> list:
    """Last trading days of the months in `days`; the newest month only when it is over."""
    out = list(pd.Series(days, index=days).groupby([days.year, days.month]).max())
    if out and mp.month_check(out[-1].date()) != out[-1].date():
        out.pop()
    return out


def refresh_face(st: dict, banks, day) -> str | None:
    """Face values of banks, which change with a split. Read once a month."""
    try:
        r = requests.get(FACE_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        r.raise_for_status()
        now = {x["SYMBOL"].strip(): float(x[" FACE VALUE"]) for x in csv.DictReader(io.StringIO(r.text))}
    except Exception as e:
        return f"Face values of banks could not be read ({type(e).__name__}); using the saved ones."
    for s in banks:
        h = st["face"].setdefault(s, [])
        if s in now and (not h or h[-1][1] != now[s]):
            h.append((str(day) if h else "2000-01-01", now[s]))
    return None


def track_splits(st: dict, close: pd.DataFrame, last) -> None:
    """A split or bonus rescales all earlier prices. Results filed before it must follow."""
    for s, (day, old) in st["anchor"].items():
        if s in close and pd.Timestamp(day) in close.index:
            f = close.at[pd.Timestamp(day), s] / old
            if np.isfinite(f) and abs(f - 1) >= 0.005:
                st["splits"].setdefault(s, []).append((str(pd.Timestamp(last).date()), float(f)))
    c = close.loc[last]
    st["anchor"].update({s: (str(pd.Timestamp(last).date()), float(p)) for s, p in c.items() if np.isfinite(p)})


def add_months(st: dict, n500: dict, close: pd.DataFrame, notes: list) -> None:
    """One cheapness row per finished month. Saved rows are never changed."""
    todo = [d for d in month_ends(close.index) if d not in st["cheap"].index and (st["cheap"].empty or d > st["cheap"].index[-1])]
    if st["cheap"].empty:
        todo = todo[-1:]
    if not todo:
        return
    notes.append(refresh_face(st, [s for s, h in n500["filings"].items() if h.get("taxonomy") == LENDERS], todo[-1].date()))
    F = close.ffill()
    for d in todo:
        lists = [k for k in sorted(n500["members"]) if k <= str(d.date())]
        mem = n500["members"][lists[-1] if lists else min(n500["members"])]
        r = ratios(n500["filings"], F.loc[d], mem, d, st["splits"], st["face"])
        row = cheapness(r, n500.get("sector") or {})
        if row.notna().sum() < MIN_VALUED:
            raise RuntimeError(f"Only {int(row.notna().sum())} companies could be valued for {d.date()}; nothing saved.")
        st["cheap"] = pd.concat([st["cheap"], row.to_frame(d).T]).sort_index()


def sound_only(cheap: pd.DataFrame, scores: pd.DataFrame | None, least=SOUND_MIN) -> pd.DataFrame:
    """Cheapness rows with 0 for companies whose fundamental score of that day is too low or missing."""
    if scores is None or scores.empty:
        return cheap
    out = {}
    for d, row in cheap.iterrows():
        k = scores.index.searchsorted(d, side="right") - 1
        s = scores.iloc[max(k, 0)].reindex(row.index)       # before the first saved score: the first one
        out[d] = row.where((s >= least) | row.isna(), 0.0)
    return pd.DataFrame(out).T


# ---------------------------------------------------------------- the evening run

def _book(n500: dict, st: dict, b: dict) -> dict:
    """The state the shared engine expects, for one portfolio."""
    return dict(members=n500["members"], sector=n500.get("sector"), shares=n500["shares"], scores=st["cheap"],
                start=b["start"], capital=b["capital"], deposits=b["deposits"], fills=b["fills"])


def symbols_needed() -> set[str]:
    try:
        st = load_state()
    except FileNotFoundError:
        return set()
    return {s for b in st["books"].values() for s in b.get("held", [])}


def evening(n500: dict, prices: dict, last, nxt, bench=None, now=None, enabled=True) -> dict:
    """Values the stocks at month ends, replays each portfolio and saves the view. n500 = Momentum 500's
    state (members, filings, sectors and the money given to this portfolio). Money given while it is switched
    off waits as cash: the portfolio starts at the first evening it is on, with everything given until then."""
    st, notes = load_state(), []
    days = prices["NIFTY MIDCAP 150"].index
    days = days[(days.dayofweek < 5) & (days <= last)]
    close = pd.DataFrame({s: d["close"].reindex(days) for s, d in prices.items() if not s.startswith("NIFTY ")}).astype(float)
    track_splits(st, close, last)
    add_months(st, n500, close, notes)
    st["books"].setdefault("practice", dict(start=nxt, capital=PRACTICE, deposits={}, fills=[], held=[]))
    given = {d: a for d, a in sorted((n500.get("value_deposits") or {}).items()) if a}
    extra = 0.0
    parked = round(sum(given.values()), 2)
    if given:
        extra = round(given.get(str(nxt), 0.0), 2)
        if "real" not in st["books"] and enabled and parked > 0:
            st["books"]["real"] = dict(start=nxt, capital=parked, deposits={}, fills=[], held=[])
        if "real" in st["books"]:
            b, parked = st["books"]["real"], 0.0
            b["capital"] = round(sum(a for d, a in given.items() if d <= str(b["start"])), 2)
            b["deposits"] = {d: a for d, a in given.items() if d > str(b["start"])}
    lost = {s for b in st["books"].values() for s in b["held"]} - set(close)
    if lost:
        raise RuntimeError(f"No prices for stocks held: {', '.join(sorted(lost))}. Nothing saved.")
    shared = dict(n500, scores=st["cheap"])
    today, ahead = mp.build(shared, prices), mp.build(shared, prices, nxt)
    views = {}
    for name, b in st["books"].items():
        s = _book(n500, st, b)
        res = mp.run(s, prices, b["start"], b["capital"], rules=RULES, built=today) if last.date() >= b["start"] else None
        plan = mp.run(s, prices, b["start"], b["capital"], nxt, RULES, ahead)
        if res:
            new = mp.fill_keys(res[2]["fills"])
            if new[:len(b["fills"])] != b["fills"]:
                notes.append("Earlier trades changed when worked out again (revised prices or a split?). Please check.")
            b["fills"], b["held"] = new, sorted(res[2]["holdings"])
        orders = [f for f in plan[2]["fills"] if f["date"] == pd.Timestamp(nxt)]
        views[name] = mp.view(s, res, plan, orders, nxt, last, [], bench, now, RULES)
    p = st["books"]["practice"]
    other = p["capital"]
    if last.date() >= p["start"]:
        scored = copy.copy(today[0])
        scored.fund = sound_only(st["cheap"], n500.get("scores"))
        other = mp.run(_book(n500, st, p), prices, p["start"], p["capital"], rules=MONTHLY, built=(scored, *today[1:]))[2]["worth"].iloc[-1]
    save_state(st)
    r = ratios(n500["filings"], close.ffill().loc[last], n500["members"][max(n500["members"])], last + pd.Timedelta(days=1),
               st["splits"], st["face"])
    v = views.get("real") or dict(views["practice"], value=0.0, base=0.0, cash=0.0, paid=0.0, capital=0.0, holdings=[], orders=[], targets={},
                                  ours=[], stops={}, prices={}, fills=[], curve=[], benchmark=None, deposits=[], waiting_money=0.0, moved=0.0)
    if parked > 0:
        here = round(sum(a for d, a in given.items() if d <= str(last.date())), 2)
        v.update(base=parked, value=here, cash=here, paid=here)
    if "real" in views or parked > 0:
        v["deposits"] = [dict(date=d, amount=a) for d, a in sorted(given.items(), reverse=True)]
        if "real" in views and not last.date() >= st["books"]["real"]["start"]:      # the money counts from the next trading day
            v.update(value=0.0, cash=0.0, paid=0.0, benchmark=None, curve=[])
    picks = [{**{k: p_[k] for k in ("rank", "symbol", "price", "ret_6m", "ret_12m", "below_high", "sector")}, "cheap": p_["fundamentals"],
              "pe": 1 / r["ey"].get(p_["symbol"], np.nan), "pb": 1 / r["by"].get(p_["symbol"], np.nan)} for p_ in views["practice"]["picks"]]
    v.update(has_money="real" in views or parked > 0, notes=[n for n in notes if n], new_money=extra, picks=picks, priced_on=str(st["cheap"].index[-1].date()),
             valued=int(st["cheap"].iloc[-1].notna().sum()), practice=views["practice"], practice_monthly=float(other))
    mp.gain_is_profit(v, n500, "value", bench)
    save_view(v)
    return v


def save_view(v: dict) -> None:
    clean = json.loads(json.dumps(v), parse_constant=lambda _: None)    # NaN is not valid JSON
    with open(_path("view.tmp"), "w", encoding="utf-8") as f:
        json.dump(clean, f)
    os.replace(_path("view.tmp"), _path("view.json"))


def alert(v: dict, auto: bool) -> tuple[str, str] | None:
    """(title, body) for the phone, or None when there is nothing to tell."""
    lines = [f"{o['action']} {o['symbol']} {o['qty']} ~Rs.{o['price']:,.0f} ({o['reason']})" for o in v["orders"]]
    if lines:
        title = f"Value: {len(lines)} order{'s' * (len(lines) > 1)} for {dt.date.fromisoformat(v['next_open']):%a %d %b}"
        if auto:
            lines.append("These run by themselves in the morning once you have logged in to Zerodha.")
    elif v.get("new_money"):
        title = "Value: money " + ("added" if v["new_money"] > 0 else "moved out")
    else:
        return None
    if v.get("new_money"):
        lines.append(f"Rs.{abs(v['new_money']):,.0f} {'added. It is used at the next buying' if v['new_money'] > 0 else 'moved out'}.")
    return title, "\n".join(lines + [n for n in v["notes"] if "check" in n.lower()])
