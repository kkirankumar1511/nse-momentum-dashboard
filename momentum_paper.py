"""Paper portfolio for the NIFTY 500 momentum strategy (30/70 market score).

Places no orders and touches no live state: everything lives in cache/n500_paper/.
Rules come only from momentum_portfolio.simulate(), the engine the backtest used.
Decisions use a day's close; fills are at the next trading day's open.

    python momentum_paper.py                          update and report
    python momentum_paper.py --scheduled              the same as a scheduled job: skips holidays,
                                                      retries, logs the run and sends a phone alert
    python momentum_paper.py --filings                re-read company filings if a month old (slow)

Run any time after 15:45. If days were missed, they are worked out in order from
the prices of those days, so a late run gives the same trades.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import pickle
import time

import numpy as np
import pandas as pd
import requests

import nse_holidays
from momentum_portfolio import Market, simulate

DIR = os.path.join("cache", "n500_paper")
LIST_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"
RULES = dict(score="M", positions=20, weights="mcap", rebalance="M", keep=2.0, fund_min=65,
             atr_trail=4.0, hi52_buy=0.85, cost=0.0020, next_open=True)
INDEX_WEIGHTS = {"NIFTY NEXT 50": 0.3, "NIFTY MIDCAP 150": 0.7}
BENCHMARK = "NIFTY 50"   # comparison only, never used in a decision
INDEX_EMA = 100
SELL_FEE = 15.34      # depository charge per stock sold per day
HISTORY_DAYS = 1000   # calendar days: enough for the 200-day average to settle
CLOSE_READY = dt.time(15, 45)
FILINGS_MAX_AGE = 25  # days


def _path(name):
    return os.path.join(DIR, name)


def load_state() -> dict:
    with open(_path("state.pkl"), "rb") as f:
        return pickle.load(f)


def save_state(state: dict) -> None:
    os.makedirs(DIR, exist_ok=True)
    tmp = _path("state.tmp")
    with open(tmp, "wb") as f:
        pickle.dump(state, f)
    os.replace(tmp, _path("state.pkl"))


def refresh_members(state: dict, day: dt.date) -> str | None:
    """Saves today's official list if it changed. Past lists are never edited."""
    last = state["members"][max(state["members"])]
    try:
        r = requests.get(LIST_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        r.raise_for_status()
        new = sorted({x["Symbol"].strip() for x in csv.DictReader(io.StringIO(r.text))
                      if x.get("Symbol") and not x["Symbol"].startswith("DUMMY")})
    except Exception as e:
        return f"Could not read the NIFTY 500 list ({type(e).__name__}); using the last saved one."
    if not 480 <= len(new) <= 520:
        return f"NIFTY 500 list looks wrong ({len(new)} stocks); using the last saved one."
    if set(new) != set(last):
        state["members"][str(day)] = new
        return f"NIFTY 500 list changed: {len(set(new) - set(last))} in, {len(set(last) - set(new))} out."
    return None


def fetch_prices(kite, symbols, end: dt.date, progress_cb=None) -> tuple[dict, list[str]]:
    tokens = {x["tradingsymbol"]: x["instrument_token"] for x in kite.instruments("NSE")}
    out, missing = {}, []
    for i, s in enumerate(symbols):
        if progress_cb and i % 5 == 0:
            progress_cb(f"Reading prices {i + 1} of {len(symbols)}", 0.95 * i / len(symbols))
        t = tokens.get(s) or tokens.get(s + "-BE")
        rows = None
        for attempt in range(4):
            if not t:
                break
            try:
                time.sleep(0.34)
                rows = kite.historical_data(t, end - dt.timedelta(days=HISTORY_DAYS), end, "day")
                break
            except Exception as e:
                if "api_key" in str(e) or "access_token" in str(e):
                    raise
                time.sleep(1.5 * (attempt + 1))
        if not rows:
            missing.append(s)
            continue
        d = pd.DataFrame(rows)
        d.index = pd.to_datetime([x.date() for x in d.pop("date")])
        out[s] = d[~d.index.duplicated()]
    return out, missing


def fix_gaps(d: pd.DataFrame) -> tuple[pd.DataFrame, list]:
    """An overnight gap beyond -21% / +25% is a demerger or unadjusted action: scale
    earlier prices so holders neither lose nor gain from it (same rule as the backtest)."""
    d, found = d.astype({c: float for c in ("open", "high", "low", "close", "volume")}), []
    gap = d["open"] / d["close"].shift(1)
    for day in d.index[(gap < 0.79) | (gap > 1.25)]:
        f, before = gap[day], d.index < day
        d.loc[before, ["open", "high", "low", "close"]] *= f
        d.loc[before, "volume"] /= f
        found.append((str(day.date()), round(float(f), 3)))
    return d, found


def next_trading_day(day: dt.date) -> dt.date:
    day += dt.timedelta(days=1)
    while not nse_holidays.is_trading_day(day):
        day += dt.timedelta(days=1)
    return day


def build(state, prices, add_day=None):
    """(Market, exposure). add_day appends a copy of the last close as a stand-in next
    session, only to list the orders due at that open."""
    prices = {s: d.copy() for s, d in prices.items()}
    if add_day is not None:
        t = pd.Timestamp(add_day)
        last = max(d.index[-1] for d in prices.values())
        for s, d in prices.items():
            if d.index[-1] == last:
                c = d["close"].iloc[-1]
                d.loc[t] = {**{k: np.nan for k in d.columns}, "open": c, "high": c, "low": c, "close": c, "volume": 0}
    idx = {n: prices.pop(n)["close"] for n in INDEX_WEIGHTS}
    # Weekend special sessions are left out, as in the backtest: counting them would
    # move every look-back by a day.
    days = idx["NIFTY MIDCAP 150"].index
    days = days[days.dayofweek < 5]
    idx = {n: c.reindex(days).ffill() for n, c in idx.items()}
    mat = lambda c: pd.DataFrame({s: d[c].reindex(days) for s, d in prices.items()}).astype(float)
    C = mat("close")
    shares = pd.Series(state["shares"]).reindex(C.columns)
    exposure = sum(w * (idx[n] >= idx[n].ewm(
        span=INDEX_EMA, adjust=False, min_periods=INDEX_EMA).mean()).astype(float) for n, w in INDEX_WEIGHTS.items())
    mk = Market(C, mat("high"), mat("low"), mat("volume"), state["members"], idx["NIFTY MIDCAP 150"],
                fund=state["scores"], mcap=C.ffill() * shares, sector=state.get("sector"), open_=mat("open"))
    return mk, exposure, idx


def deposits(state) -> pd.Series | None:
    """Money added to (+) or taken out of (-) the real account, by the day it counts from."""
    d = state.get("deposits") or {}
    return pd.Series({pd.Timestamp(k): float(a) for k, a in d.items()}).sort_index() if d else None


def month_check(day: dt.date) -> dt.date:
    """Last trading day of the month that contains `day`: its close decides the monthly buying."""
    end = (day.replace(day=1) + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    while end > day and not nse_holidays.is_trading_day(end):
        end -= dt.timedelta(days=1)
    return end


def run(state, prices, start, capital, planned_for=None, rules=RULES, built=None):
    mk, exposure, idx = built or build(state, prices, planned_for)
    e, trades, s = simulate(mk, str(start), str(mk.C.index[-1].date()), exposure=exposure,
                            capital=capital, start_flat=True, deposits=deposits(state),
                            sell_fee=SELL_FEE, **{"sip_topup": True, **rules})
    return e, trades, s, mk, exposure, idx


def fill_keys(fills):
    return [(str(f["date"].date()), f["symbol"], int(f["qty"])) for f in fills]


def read_filings(state, members, day):
    """Re-reads company filings. A failed company keeps its earlier filings."""
    import fundamentals_agent as fa
    new = fa.build_fundamentals_history(members, n_years=10, include_quarterly=False, pause=0.3)
    good = {s: h for s, h in new.items() if h.get("bs_years")}
    had = sum(bool(state["filings"].get(s, {}).get("bs_years")) for s in members)
    if len(good) < 0.9 * had:
        raise RuntimeError(f"Only {len(good)} companies could be read (had {had}); nothing saved.")
    state["filings"].update(good)
    for s, h in new.items():
        state["filings"].setdefault(s, h)
    state["filings_read"] = str(day)


def refresh_scores(state, members, day, refetch=False):
    """Adds one score row per month. Saved rows are never changed."""
    import fundamentals_agent as fa
    if refetch:
        read_filings(state, members, day)
    row = pd.Timestamp(day) + pd.Timedelta(days=1)   # usable from the next day
    s = state["scores"]
    if refetch or not ((s.index.year == row.year) & (s.index.month == row.month)).any():
        state["scores"] = pd.concat([s[s.index != row], fa.score_asof(state["filings"], day)[["total_score"]]
                                    .astype(float).T.set_axis([row])]).sort_index()


WHY = {"rank": "Fell out of the top 40", "stop": "Trailing stop hit", "weak market": "Market turned weak",
       "no more prices": "No longer traded", "trim": "Reduce to target"}


def week_check(day: dt.date) -> dt.date:
    """Last trading day of the week that contains `day`: when the market score is read."""
    end = day + dt.timedelta(days=4 - day.weekday())
    while end > day and not nse_holidays.is_trading_day(end):
        end -= dt.timedelta(days=1)
    return end


class NotReady(RuntimeError):
    """Today's closing prices are not published yet."""


def view(state, result, plan, orders, nxt, last, notes, bench=None, now=None, rules=RULES) -> dict:
    """Everything the dashboard page shows, as plain values."""
    _, _, s2, mk, exposure, idx = plan
    s = result[2] if result else dict(holdings={}, flows={}, fills=[], cash=float(state["capital"]))
    worth = s["worth"] if result else pd.Series({last: float(state["capital"])})
    value = float(worth.iloc[-1])
    markets = []
    for n, w in INDEX_WEIGHTS.items():
        c = idx[n].loc[:last]
        a = c.ewm(span=INDEX_EMA, adjust=False, min_periods=INDEX_EMA).mean().iloc[-1]
        markets.append(dict(name=n, weight=w, level=float(c.iloc[-1]), average=float(a),
                            gap_pct=float(c.iloc[-1] / a - 1) * 100, above=bool(c.iloc[-1] >= a)))
    held = []
    for sym, h in s["holdings"].items():
        p = float(mk.F.at[last, sym])
        stop = max(h["peak"], p) - rules["atr_trail"] * float(mk.atr.at[last, sym])
        held.append(dict(symbol=sym, qty=round(h["qty"]), entry_date=str(h["entry"].date()), entry=float(h["px"]),
                         price=p, value=h["qty"] * p, weight_pct=h["qty"] * p / value * 100,
                         pnl=h["qty"] * (p - h["px"]), pnl_pct=(p / h["px"] - 1) * 100,
                         stop=stop, stop_gap_pct=(p / stop - 1) * 100))
    before = {h["symbol"] for h in held}
    todo = [dict(action="BUY" if f["qty"] > 0 else "SELL", symbol=f["symbol"], qty=round(abs(f["qty"])),
                 price=float(f["price"]), amount=float(abs(f["qty"]) * f["price"]),
                 reason=WHY.get(f["reason"], "Top-up" if f["symbol"] in before else "New pick")) for f in orders]
    r = mk.ranked(last, {"score": "M", "fund_min": rules["fund_min"], "min_price": 20.0, "min_turnover": 10e7,
                         "sector_min": None, "sector_blend": 0.0, "hi52_blend": 0.0})
    fund = state["scores"].loc[:last].iloc[-1] if len(state["scores"].loc[:last]) else pd.Series(dtype=float)
    top = [x for x in r.index if mk.hi52.at[last, x] >= rules["hi52_buy"]][:rules["positions"]]
    picks = [dict(rank=i + 1, symbol=x, price=float(mk.F.at[last, x]), ret_6m=float(mk.r6.at[last, x]) * 100,
                  ret_12m=float(mk.r12.at[last, x]) * 100, below_high=(1 - float(mk.hi52.at[last, x])) * 100,
                  fundamentals=float(fund.get(x, np.nan)), sector=(state.get("sector") or {}).get(x, ""))
             for i, x in enumerate(top)]
    first = worth.index[0]
    paid = pd.Series(s["flows"], dtype=float).reindex(worth.index).fillna(0.0).cumsum() + float(state["capital"])
    b = None
    if bench is not None and first in bench.index:
        b = bench.reindex(worth.index).ffill()
        units = float(state["capital"]) / b.iloc[0] + (paid.diff().fillna(0.0) / b).cumsum()
        b = units * b
    check = week_check(nxt)
    dep = state.get("deposits") or {}
    moved = round(sum(m["moved"] * (1 if m["to"] == "momentum500" else -1) for m in state.get("moves_done", [])
                      if m["date"] == str(nxt) and "momentum500" in (m["to"], m.get("from", "momentum500"))), 2)
    bought = next_trading_day(nxt.replace(day=1) - dt.timedelta(days=1))   # this month's buying day
    return dict(
        run=(now or dt.datetime.now()).isoformat(timespec="seconds"), data_to=str(last.date()),
        next_open=str(nxt), next_check=str(check), next_check_trade=str(next_trading_day(check)),
        market_score=float(exposure.loc[last]), markets=markets, in_cash=not held,
        capital=float(state["capital"]), new_money=round(float(dep.get(str(nxt), 0.0)) - moved, 2), moved=moved,
        waiting_money=max(0.0, sum(a for d, a in dep.items() if str(bought) < d <= str(nxt))) if held else 0.0,
        deposits=[dict(date=d, amount=float(a)) for d, a in sorted(dep.items(), reverse=True)],
        next_month_check=str(month_check(nxt)), base=value + float(s2["flows"].get(pd.Timestamp(nxt), 0.0)),
        targets={x: round(h["qty"]) for x, h in s2["holdings"].items()},
        ours=sorted({f["symbol"] for f in s2["fills"]}),
        stops={x: float(mk.F.at[last, x] - rules["atr_trail"] * mk.atr.at[last, x]) for x in s2["holdings"]}, start=str(state["start"]),
        prices={o["symbol"]: o["price"] for o in todo} | {h["symbol"]: h["price"] for h in held}
        | {x: float(mk.F.at[last, x]) for x in s2["holdings"]},
        value=value, paid=float(paid.iloc[-1]), cash=float(s["cash"]),
        benchmark=float(b.iloc[-1]) if b is not None else None,
        holdings=sorted(held, key=lambda h: -h["value"]), orders=todo, picks=picks, qualify=len(r),
        curve=[dict(date=str(d.date()), value=float(worth[d]), paid=float(paid[d]),
                    benchmark=float(b[d]) if b is not None else None) for d in worth.index],
        fills=[dict(date=str(f["date"].date()), action="BUY" if f["qty"] > 0 else "SELL", symbol=f["symbol"],
                    qty=round(abs(f["qty"])), price=float(f["price"]), amount=float(abs(f["qty"]) * f["price"]),
                    reason=WHY.get(f["reason"], "Bought")) for f in s["fills"]][::-1],
        notes=notes)


def gain_is_profit(v: dict, state: dict, sid: str, bench=None) -> None:
    """The cash fund's gains reach a portfolio like deposits. Takes them out of the money put in, the list of
    additions and the Nifty comparison, so that they show as profit."""
    gains = {d: a for d, a in sorted((state.get("fund_gain") or {}).get(sid, {}).items()) if a}
    v["fund_gain"] = round(sum(gains.values()), 2)
    if not gains:
        return
    def less(row, day):
        row["paid"] -= sum(a for d, a in gains.items() if d <= day)
        if row.get("benchmark") is not None and bench is not None:
            at = lambda d: float(bench.asof(pd.Timestamp(d)))
            row["benchmark"] -= sum(a * at(day) / at(d) for d, a in gains.items() if d <= day)
    for c in v["curve"]:
        less(c, c["date"])
    if v["paid"]:
        less(v, v["next_open"] if sid == "breakout" else v["data_to"])      # Breakout counts money from the evening it is found
    rows = {r["date"]: r["amount"] for r in v["deposits"]}
    v["deposits"] = [dict(date=d, amount=round(a - gains.get(d, 0.0), 2)) for d, a in rows.items() if abs(a - gains.get(d, 0.0)) >= 0.01]
    tonight = gains.get(v["next_open"], 0.0)
    v["new_money"] = round(v["new_money"] - tonight, 2)
    v["late_gain"] = tonight if v["base"] != v["value"] else 0.0       # in base already, in value from the next trading day
    if v.get("waiting_money"):
        bought = next_trading_day(dt.date.fromisoformat(v["next_open"]).replace(day=1) - dt.timedelta(days=1))
        v["waiting_money"] = max(0.0, v["waiting_money"] - sum(a for d, a in gains.items() if str(bought) < d <= v["next_open"]))


def size_classes(mk, members, day) -> dict[str, str]:
    """{symbol: large, mid or small} by the value of freely traded shares: ranks 1-100 and 101-250 of the NIFTY 500
    members, then the rest. A stock outside the index is placed by the same two cut-offs."""
    cap = mk.mcap.loc[day].dropna()
    own = cap.reindex(members).dropna().sort_values(ascending=False)
    if len(own) < 250:
        return {}
    a, b = own.iloc[99], own.iloc[249]
    return {s: "large" if c >= a else "mid" if c >= b else "small" for s, c in cap.items()}


def save_view(v: dict) -> None:
    tmp = _path("view.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(v, f)
    os.replace(tmp, _path("view.json"))


def update(kite, refetch=False, now=None, progress_cb=None):
    now = now or dt.datetime.now()
    state, notes = load_state(), []
    day = now.date() if now.time() >= CLOSE_READY else now.date() - dt.timedelta(days=1)
    kite.profile()   # an expired login must stop here, never give half-empty data
    notes.append(refresh_members(state, day))
    members = state["members"][max(state["members"])]
    held = set(state.get("held", []))
    import breakout_paper
    import momentum_live
    import value_paper
    prices, missing = fetch_prices(kite, sorted(set(members) | held | breakout_paper.symbols_needed() | value_paper.symbols_needed())
                                   + list(INDEX_WEIGHTS) + [BENCHMARK], day,
                                   progress_cb)
    bench = prices.pop(BENCHMARK, None)
    if len(missing) > 10 or any(n in missing for n in INDEX_WEIGHTS) or held & set(missing):
        raise RuntimeError(f"Prices missing for {len(missing)} symbols, nothing saved: {missing[:15]}")
    if missing:
        notes.append(f"No prices for: {', '.join(missing)}")
    last = prices["NIFTY MIDCAP 150"].index
    last = last[last.dayofweek < 5][-1]
    # A missing earlier day was a holiday; a missing today means the prices are not out yet.
    if day == now.date() and nse_holidays.is_trading_day(day) and last.date() != day:
        raise NotReady(f"Prices for {day} are not out yet (latest {last.date()}).")
    stale = [s for s, d in prices.items() if d.index[-1] < last]
    if len(stale) > 25:
        raise RuntimeError(f"{len(stale)} symbols have no candle for {last.date()}, nothing saved.")
    for s in prices:
        prices[s], g = fix_gaps(prices[s])
        for when, f in g:
            if pd.Timestamp(when) >= last - pd.Timedelta(days=10):
                notes.append(f"{s}: price gap x{f} on {when} treated as a corporate action. Please check.")
    refresh_scores(state, members, last.date(), refetch)
    age = (last.date() - dt.date.fromisoformat(state["filings_read"])).days
    if age > 35:
        notes.append(f"Company filings were last read {age} days ago. The Saturday filings job should renew them.")

    nxt = next_trading_day(max(last.date(), day))
    try:
        notes.append(momentum_live.find_new_money(state, nxt, now))
        notes += momentum_live.apply_moves(state, nxt, now)
    except Exception as e:   # the plan must still be worked out
        notes.append(f"Could not check for new money today ({type(e).__name__}). It is checked again at the next update.")
    started = last.date() >= state["start"]
    result = None
    if started:
        result = run(state, prices, state["start"], state["capital"])
        old, new = state.get("fills", []), fill_keys(result[2]["fills"])
        if new[:len(old)] != old:
            notes.append("WARNING: earlier paper trades changed when recalculated (revised prices?). "
                         "Saved copy kept in history.jsonl.")
        state["fills"], state["held"] = new, sorted(result[2]["holdings"])
    plan = run(state, prices, state["start"], state["capital"], planned_for=nxt)
    orders = [f for f in plan[2]["fills"] if f["date"] == pd.Timestamp(nxt)]
    save_state(state)
    with open(_path("history.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(dict(run=str(now), data_to=str(last.date()), fills=state.get("fills", []),
                                value=float(result[2]["worth"].iloc[-1]) if result else state["capital"])) + "\n")
    notes = [n for n in notes if n]
    bench = bench["close"] if bench is not None else None
    v = view(state, result, plan, orders, nxt, last, notes, bench, now)
    v["sizes"] = size_classes(plan[3], members, last)
    gain_is_profit(v, state, "momentum500", bench)
    save_view(v)
    state["breakout_error"] = None
    try:    # a problem here must never stop Momentum 500
        breakout_paper.evening(state, prices, last, nxt, kite, momentum_live.enabled(momentum_live.BRK), bench, now, progress_cb)
    except Exception as e:
        state["breakout_error"] = f"{type(e).__name__}: {e}"
        print(f"Breakout update failed: {state['breakout_error']}", flush=True)
    state["value_error"] = None
    try:
        value_paper.evening(state, prices, last, nxt, bench, now, momentum_live.enabled(momentum_live.VAL))
    except Exception as e:
        state["value_error"] = f"{type(e).__name__}: {e}"
        print(f"Value update failed: {state['value_error']}", flush=True)
    return state, result, plan, orders, nxt, last, notes


def report(state, result, plan, orders, nxt, last, notes) -> str:
    _, _, _, mk, exposure, idx = plan
    L = [f"NIFTY 500 momentum, 30/70 PAPER portfolio. Prices to {last.date()}."]
    for n in INDEX_WEIGHTS:
        c = idx[n].loc[:last]
        a = c.ewm(span=INDEX_EMA, adjust=False, min_periods=INDEX_EMA).mean().iloc[-1]
        L.append(f"  {n}: {c.iloc[-1]:,.0f} vs {INDEX_EMA}-day average {a:,.0f} ({(c.iloc[-1] / a - 1) * 100:+.1f}%)")
    L.append(f"  Market score: {exposure.loc[last] * 100:.0f}% invested")
    if result:
        e, trades, s = result[:3]
        value, paid = s["worth"].iloc[-1], state["capital"] + sum(s["flows"].values())
        L.append(f"  Value: Rs.{value:,.0f}  money put in Rs.{paid:,.0f}  gain Rs.{value - paid:+,.0f}")
        L.append(f"  Cash Rs.{s['cash']:,.0f}  closed trades {len(trades)}")
        for sym, h in sorted(s["holdings"].items()):
            p = mk.F.at[last, sym]
            L.append(f"    {sym:<12} {h['qty']:>6.0f} @ {h['px']:>9,.1f}  now {p:>9,.1f}  {(p / h['px'] - 1) * 100:+.1f}%")
        if not s["holdings"]:
            L.append("    No holdings, all cash")
    else:
        L.append(f"  Starts {state['start']} with Rs.{state['capital']:,.0f}, in cash")
    if pd.Timestamp(nxt) in plan[2]["flows"]:
        L.append(f"  New money Rs.{plan[2]['flows'][pd.Timestamp(nxt)]:+,.0f} counts from {nxt}")
    L.append(f"  Orders due at the open on {nxt}: " + ("none" if not orders else ""))
    for f in orders:
        L.append(f"    {'BUY ' if f['qty'] > 0 else 'SELL'} {f['symbol']:<12} {abs(f['qty']):>6.0f} about Rs.{f['price']:,.1f}  ({f['reason']})")
    r = mk.ranked(last, {"score": "M", "fund_min": RULES["fund_min"], "min_price": 20.0, "min_turnover": 10e7,
                         "sector_min": None, "sector_blend": 0.0, "hi52_blend": 0.0})
    top = [x for x in r.index if mk.hi52.at[last, x] >= RULES["hi52_buy"]][:20]
    L.append(f"  Today's top 20 ({len(r)} qualify): {', '.join(top)}")
    return "\n".join(L + [f"  NOTE: {n}" for n in notes])


def alert(v: dict) -> tuple[str, str] | None:
    """(title, body) for the phone, or None when there is nothing to tell."""
    day = lambda s: f"{dt.date.fromisoformat(s):%a %d %b}"
    lines = []
    if v["orders"]:
        title = f"Momentum 500: {len(v['orders'])} order{'s' * (len(v['orders']) > 1)} for {day(v['next_open'])}"
        lines += [f"{o['action']} {o['symbol']} {o['qty']} ~Rs.{o['price']:,.0f} ({o['reason']})" for o in v["orders"]]
    elif v["data_to"] == str(week_check(dt.date.fromisoformat(v["data_to"]))):
        title = "Momentum 500: weekly market check"
        lines.append("Stay in cash." if v["in_cash"] else "Keep holding, nothing to do.")
    elif v["new_money"]:
        title = "Momentum 500: " + ("new money found" if v["new_money"] > 0 else "money taken out")
    elif v["next_open"] == v["next_month_check"]:
        title = "Momentum 500: monthly buying is near"
    else:
        return None
    lines.append(f"Market score {v['market_score'] * 100:.0f}%: " + ", ".join(
        f"{m['name'].replace('NIFTY ', '').title()} {m['gap_pct']:+.1f}%" for m in v["markets"]))
    if v["new_money"] > 0:
        lines.append(f"Rs.{v['new_money']:,.0f} new money found and saved in the ledger. " + (
            "It is part of these orders." if v["orders"] and not v["waiting_money"] else
            "It is invested when the market check passes." if v["in_cash"] else
            f"It is invested after the close on {day(v['next_month_check'])}."))
    elif v["new_money"] < 0:
        lines.append(f"Rs.{-v['new_money']:,.0f} left the account; the plan is smaller now.")
    if v.get("moved"):
        lines.append(f"Rs.{abs(v['moved']):,.0f} was moved {'into' if v['moved'] > 0 else 'out of'} Momentum 500.")
    if v["next_open"] == v["next_month_check"]:
        lines.append(f"Adding money this month? Have it in Zerodha by 3:30 pm on {day(v['next_month_check'])}. Any amount works.")
    if v["orders"]:
        import momentum_live
        if momentum_live.auto_on():
            lines.append("These run by themselves in the morning once you have logged in to Zerodha.")
    return title, "\n".join(lines)


def push(title: str, body: str) -> None:
    import notify
    import state_db
    for dead in notify.send_webpush_all(state_db.get_push_subscriptions(), title, body, notify.DASHBOARD_URL):
        state_db.delete_push_subscription(dead)


def scheduled_job(tries=4, wait=600):
    """Evening run on the server."""
    if not nse_holidays.is_trading_day(dt.date.today()):
        print(f"{dt.datetime.now():%d %b %Y %H:%M:%S} Skipping: holiday or weekend.")
        return
    import kite_client
    import state_db
    with state_db.job_run("momentum_500", "scheduled") as jr:
        for i in range(tries):
            try:
                out = update(kite_client.get_kite())
                break
            except (NotReady, requests.RequestException) as e:
                print(f"Try {i + 1} of {tries}: {e}", flush=True)
                if i == tries - 1:
                    raise
                time.sleep(wait)
        text = report(*out)
        print(text)
        with open(_path("report.txt"), "w", encoding="utf-8") as f:
            f.write(text)
        with open(_path("view.json"), encoding="utf-8") as f:
            v = json.load(f)
        jr["summary"] = f"{len(v['orders'])} orders for {v['next_open']}, market score {v['market_score'] * 100:.0f}%"
        import breakout_paper
        import momentum_live
        import value_paper
        told, brk, val = [alert(v)], momentum_live.BRK, momentum_live.VAL
        if out[0]["breakout_error"]:
            jr["summary"] += "; Breakout update FAILED"
            if momentum_live.enabled(brk):
                told.append(("Breakout: update failed", out[0]["breakout_error"][:300]))
        else:
            b = momentum_live._view(brk)
            jr["summary"] += f"; Breakout {len(b['orders'])} orders, {len(b['signals'])} signals"
            if momentum_live.enabled(brk):
                told.append(breakout_paper.alert(b, momentum_live.auto_on(brk)))
        if out[0]["value_error"]:
            jr["summary"] += "; Value update FAILED"
            if momentum_live.enabled(val):
                told.append(("Value: update failed", out[0]["value_error"][:300]))
        else:
            b = momentum_live._view(val)
            jr["summary"] += f"; Value {len(b['orders'])} orders"
            if momentum_live.enabled(val):
                told.append(value_paper.alert(b, momentum_live.auto_on(val)))
        for a in filter(None, told):
            try:
                push(*a)
            except Exception as e:   # results are saved; a failed alert must not fail the run
                print(f"Alert not sent: {e}")


def filings_job():
    """Renews company filings about once a month, from NSE only (no Kite login needed)."""
    import state_db
    state, today = load_state(), dt.date.today()
    age = (today - dt.date.fromisoformat(state["filings_read"])).days
    if age < FILINGS_MAX_AGE:
        print(f"Filings are {age} days old, nothing to do.")
        return
    with state_db.job_run("momentum_500_filings", "scheduled") as jr:
        members = state["members"][max(state["members"])]
        read_filings(state, members, today)
        fresh = load_state()     # an update may have run in the meantime
        fresh["filings"], fresh["filings_read"] = state["filings"], state["filings_read"]
        save_state(fresh)
        jr["summary"] = f"{len(members)} companies read"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--refresh-fundamentals", action="store_true")
    ap.add_argument("--scheduled", action="store_true")
    ap.add_argument("--filings", action="store_true")
    a = ap.parse_args()
    if a.filings:
        return filings_job()
    if a.scheduled:
        return scheduled_job()
    import kite_client
    text = report(*update(kite_client.get_kite(), a.refresh_fundamentals))
    print(text)
    with open(_path("report.txt"), "w", encoding="utf-8") as f:
        f.write(text)


if __name__ == "__main__":
    main()
