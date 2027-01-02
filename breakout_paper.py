"""Breakout portfolio: NIFTY 500 stocks that close above a peak at least two years old and not passed since.

Places no orders. momentum_paper.update() calls evening() with the day's prices; everything is kept in
cache/breakout/. Each trading day is processed once, in order, using only data up to that day.

Rules (strategies/N500_Momentum_Portfolio_Spec.md):
  watch    close above an old peak for the first time in 3 months. A peak is the highest price of the 63 trading
           days on both sides; an even older, higher peak may exist
  signal   within 60 trading days: a close above that peak and above the day before, over the
           200-day average, on 1.5 to 5 times the usual volume
  buy      next open, if at most 15% above the peak and the fundamental score is 65+; strongest momentum
           first; valid 21 days
  sell     next open after a close 8% below the old peak in the first 20 days; after 125 days when up less
           than 10%; and, once up 20%, after a close 20% below the best close
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pickle
import time

import numpy as np
import pandas as pd
import requests

DIR = os.path.join("cache", "breakout")
POSITIONS = 10
SKIP, QUIET = 63, 62                   # bars on each side of a peak, bars without a close above it
MIN_AGE = 2.0                          # years
VOLUME, MAX_VOLUME, SIGNAL_DAYS, VALID_DAYS, REBUY_DAYS = 1.5, 5.0, 60, 21, 60
MAX_ABOVE, MIN_SCORE, MIN_PRICE, MIN_TURNOVER = 1.15, 65.0, 20.0, 10e7
FALSE_DROP, FALSE_DAYS = 0.08, 20
SLOW_DAYS, SLOW_GAIN = 125, 0.10        # sold then when up less than this
TRAIL_FROM, TRAIL = 0.20, 0.20         # once up this much: sold this far below the best close
COST = 0.0020
PRACTICE = 100_000.0
NEAR = 0.90                            # waiting list: at least this share of the old peak
WHY = {"false": "False breakout", "slow": "Too slow after 6 months", "trail": "Fell 20% from its best"}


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


def new_state(day: str) -> dict:
    """day = last day already covered by the saved old highs."""
    return dict(upto=day, n=0, highs={}, anchor={}, cross={}, cands={}, signals=[], books={})


def new_book(start, money=0.0) -> dict:
    return dict(start=str(start), cash=float(money), flows={str(start): float(money)} if money else {}, pos={}, sold={},
                orders=[], fills=[], curve=[])


class Data:
    """Matrices over the price window, each row using only that day and earlier."""

    def __init__(self, C, H, V, O, turn=None, raw=None, scores=None, members=None):
        self.D, self.cols = C.index, list(C.columns)
        self.ix = {s: j for j, s in enumerate(self.cols)}
        F = C.ffill()
        self.C, self.H, self.F = C.values, H.values, F.values
        self.O = O.where(O.notna(), F.shift(1)).values
        e200 = F.ewm(span=200, adjust=False, min_periods=200).mean()
        self.up = (C > e200).values
        self.vx = (V / V.rolling(50, min_periods=40).mean().shift(1)).values
        self.rc = C.rolling(QUIET, min_periods=40).max().shift(1).values
        vol = np.log(C / C.shift(1)).rolling(252, min_periods=200).std() * np.sqrt(252)
        self.mom = ((C / C.shift(252) - 1) / vol).values       # one-year return for the size of its daily moves
        self.turn = ((C * V).rolling(60, min_periods=50).median() if turn is None else turn).values
        self.raw = self.C if raw is None else raw.values
        self.scores = (pd.DataFrame(index=pd.DatetimeIndex([])) if scores is None else scores).reindex(columns=C.columns)
        self.lists = sorted((pd.Timestamp(k), frozenset(v)) for k, v in (members or {}).items())

    @classmethod
    def from_prices(cls, prices, days, scores, members):
        mat = lambda c: pd.DataFrame({s: d[c].reindex(days) for s, d in prices.items()}).astype(float)
        return cls(mat("close"), mat("high"), mat("volume"), mat("open"), scores=scores, members=members)

    def members(self, i):
        out = frozenset()
        for day, m in self.lists:
            if day > self.D[i]:
                break
            out = m
        return out or self.lists[0][1]

    def score(self, i, s):
        r = self.scores.index.searchsorted(self.D[i], side="right") - 1
        return float(self.scores.iat[r, self.ix[s]]) if r >= 0 else float("nan")


def add_peaks(peaks: list, H: np.ndarray, D, a: int, b: int) -> None:
    """Works through bars a to b-1: a higher price removes the peaks it passes, and a bar that is the highest
    of SKIP bars on both sides becomes a peak. So peaks are always listed oldest and highest first."""
    for k in range(a, b):
        p = H[k]
        if not np.isfinite(p):
            continue
        while peaks and peaks[-1][1] <= p:
            peaks.pop()
        w = H[max(0, k - SKIP):k + SKIP + 1]
        if np.isfinite(w).sum() > SKIP and p == np.nanmax(w):
            peaks.append([str(D[k].date()), float(p)])


def fold_highs(h: dict, x: Data, j: int, i: int) -> None:
    """Brings a stock's list of peaks forward to the bar SKIP days before bar i."""
    a, b = x.D.searchsorted(pd.Timestamp(h["to"]), side="right"), i - SKIP + 1
    if b > a:
        add_peaks(h["peaks"], x.H[:, j], x.D, a, b)
        h["to"] = str(x.D[b - 1].date())


def age(peak, day) -> float:
    return (pd.Timestamp(day) - pd.Timestamp(peak[0])).days / 365.25


def crossed(h: dict, day, quiet: float, close: float):
    """The highest old peak that today's close passes for the first time in QUIET bars, or None."""
    top = next((p for p in h["peaks"] if p[1] < close), None)
    return top if top and top[1] >= quiet and age(top, day) >= MIN_AGE else None


def value(book, x, i) -> float:
    return book["cash"] + sum(p["qty"] * x.F[i, x.ix[s]] for s, p in book["pos"].items())


def _fill(book, x, i, n) -> None:
    day = str(x.D[i].date())
    for o in sorted(book["orders"], key=lambda o: o["action"] == "BUY"):
        s, p = o["symbol"], float(x.O[i, x.ix[o["symbol"]]])
        if o["action"] == "SELL":
            q = book["pos"].pop(s)["qty"]
            book["cash"] += q * p * (1 - COST) - 15.34
            book["sold"][s] = n
        else:
            q = min(o["qty"], int(max(book["cash"], 0) // (p * (1 + COST)))) if np.isfinite(p) else 0
            if q < 1:
                continue
            book["cash"] -= q * p * (1 + COST)
            book["pos"][s] = dict(qty=q, px=p, entry=day, level=o["level"], days=-1, age=o["age"], best=p)
        book["fills"].append(dict(date=day, action=o["action"], symbol=s, qty=q, price=p, reason=o["reason"]))
    book["orders"] = []
    for p in book["pos"].values():
        p["days"] += 1


def buyable(c: dict, x: Data, i: int, s: str) -> str:
    """Empty when the signal can be bought at the next open, otherwise why not."""
    j = x.ix.get(s)
    if j is None or s not in x.members(i) or not np.isfinite(x.C[i, j]):
        return "Not in the NIFTY 500 or not traded"
    f = x.F[i, j]
    if f <= c["level"]:
        return "Back below the old peak"
    if f > c["level"] * MAX_ABOVE:
        return "More than 15% above the old peak"
    if not x.turn[i, j] >= MIN_TURNOVER or not x.raw[i, j] >= MIN_PRICE:
        return "Too little trading"
    sc = x.score(i, s)
    return "" if sc >= MIN_SCORE else ("No fundamental score" if np.isnan(sc) else f"Fundamental score {sc:.0f}, needs 65")


def sell_reason(p: dict, close: float) -> str:
    if p["days"] < FALSE_DAYS and close < p["level"] * (1 - FALSE_DROP):
        return "false"
    if p["days"] == SLOW_DAYS and close / p["px"] - 1 < SLOW_GAIN:
        return "slow"
    return "trail" if running(p) and close < p["best"] * (1 - TRAIL) else ""


def running(p: dict) -> bool:
    return p["best"] / p["px"] - 1 >= TRAIL_FROM


def plan(book: dict, st: dict, x: Data, i: int, may_buy=True) -> None:
    """Orders for the next open. Can be worked out again any number of times."""
    sells = []
    for s, p in book["pos"].items():
        why = sell_reason(p, x.F[i, x.ix[s]])
        if why:
            sells.append(dict(action="SELL", symbol=s, qty=p["qty"], reason=WHY[why]))
    free = POSITIONS - len(book["pos"]) + len(sells)
    buys, v = [], value(book, x, i)
    cash = book["cash"] + sum(o["qty"] * x.F[i, x.ix[o["symbol"]]] for o in sells) * (1 - COST)
    if may_buy and free > 0:
        ok = [s for s, c in st["cands"].items() if s not in book["pos"]
              and st["n"] - book["sold"].get(s, -999) > REBUY_DAYS and not buyable(c, x, i, s)]
        ok.sort(key=lambda s: (-np.nan_to_num(x.mom[i, x.ix[s]], nan=-9.0), s))
        for s in ok[:free]:
            f, c = float(x.F[i, x.ix[s]]), st["cands"][s]
            m = min(v / POSITIONS, cash / (1 + COST))
            q = int(m // f) if m > v / POSITIONS * 0.3 else 0
            if q:
                buys.append(dict(action="BUY", symbol=s, qty=q, reason=f"Breakout, {c['volume']:.1f}x volume", level=c["level"],
                                 age=c["age"]))
                cash -= q * f * (1 + COST)
    book["orders"] = sells + buys


def step(st: dict, x: Data, i: int, may_buy=None) -> None:
    """One trading day: yesterday's orders fill at the open, then the close is read."""
    st["n"] += 1
    n, day, mem = st["n"], str(x.D[i].date()), x.members(i)
    for b in st["books"].values():
        if day >= b["start"]:
            _fill(b, x, i, n)
    for s in sorted(mem):       # fixed order, so that equal scores are always settled the same way
        j, h = x.ix.get(s), st["highs"].get(s)
        if j is None or not h:
            continue
        fold_highs(h, x, j, i)
        top = crossed(h, day, x.rc[i, j], x.C[i, j])
        if top:
            st["cross"].setdefault(s, []).append(dict(n=n, date=day, level=top[1], high_date=top[0], age=age(top, day), best=0.0))
    for s, l in list(st["cross"].items()):
        j, keep = x.ix.get(s), []
        for k in l:
            if j is not None and np.isfinite(x.C[i, j]) and x.F[i, j] > k["level"] and x.F[i, j] > x.F[i - 1, j]:
                if x.up[i, j] and VOLUME <= x.vx[i, j] <= MAX_VOLUME:
                    c = dict(n=n, date=day, level=k["level"], high_date=k["high_date"], age=k["age"], crossed=k["date"],
                             volume=float(x.vx[i, j]), close=float(x.C[i, j]))
                    if st["cands"].get(s, c)["n"] == n:        # two peaks passed on one strong day: the later crossing counts
                        st["cands"][s] = c
                    st["signals"].append(dict(symbol=s, **c))
                    continue
                if np.isfinite(x.vx[i, j]):
                    k["best"] = max(k["best"], float(x.vx[i, j]))
            if n - k["n"] < SIGNAL_DAYS:
                keep.append(k)
        if keep:
            st["cross"][s] = keep
        else:
            del st["cross"][s]
    for s in [s for s, c in st["cands"].items() if n - c["n"] > VALID_DAYS]:
        del st["cands"][s]
    for name, b in st["books"].items():
        for s, p in b["pos"].items():
            p["best"] = max(p["best"], float(x.F[i, x.ix[s]]))
        plan(b, st, x, i, (may_buy or {}).get(name, True))
        if day >= b["start"]:
            b["curve"].append([day, value(b, x, i)])
    st["upto"] = day


def rescale(st: dict, x: Data) -> list[str]:
    """A split or bonus changes all earlier prices of a stock: bring the saved levels along."""
    notes = []
    for s, (day, old) in st["anchor"].items():
        j, t = x.ix.get(s), pd.Timestamp(day)
        if j is None or t not in x.D:
            continue
        f = x.F[x.D.get_loc(t), j] / old
        if not np.isfinite(f) or abs(f - 1) < 0.005:
            continue
        if st["highs"].get(s):
            for k in st["highs"][s]["peaks"]:
                k[1] *= f
        for k in st["cross"].get(s, []) + [st["cands"][s] for _ in [0] if s in st["cands"]]:
            k["level"] *= f
        for b in st["books"].values():
            p = b["pos"].get(s)
            if p:
                p.update(qty=max(1, round(p["qty"] / f)), px=p["px"] * f, level=p["level"] * f, best=p["best"] * f)
                notes.append(f"{s}: its price scale changed x{f:.3f} (split, bonus or demerger). Please check.")
            for o in b["orders"]:
                if o["symbol"] == s:
                    o["qty"] = max(1, round(o["qty"] / f))
                    if "level" in o:
                        o["level"] *= f
    return list(dict.fromkeys(notes))


# ---------------------------------------------------------------- old peaks of stocks new to the list

FRACTIONS = np.array([2 / 3, .6, .5, .4, 1 / 3, .25, .2, 1 / 6, .125, .1, .05, .02, .01])


def yahoo_before_2012(symbol: str, own: pd.Series) -> tuple[pd.Series | None, str]:
    """Highs before our own prices begin (2012), on our price scale. (None, why) when there are none."""
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(symbol)}.NS",
                     params=dict(period1=631152000, period2=1420070400, interval="1d"),
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    if r.status_code in (400, 404):
        return None, "no old data"
    r.raise_for_status()
    res = (r.json()["chart"]["result"] or [{}])[0]
    if not res.get("timestamp"):
        return None, "no old data"
    q = res["indicators"]["quote"][0]
    d = pd.DataFrame(dict(h=q["high"], c=q["close"]), dtype=float,
                     index=(pd.to_datetime(res["timestamp"], unit="s") + pd.Timedelta("5h30min")).normalize()).dropna()
    d = d[~d.index.duplicated() & (d.c > 0)]
    d = d[(d.c / d.c.rolling(5, center=True, min_periods=1).median()).between(.6, 1.6)]   # wrong single prints
    drop, f = d.c / d.c.shift(1), pd.Series(1.0, index=d.index)
    for day, k in drop[drop < .72].items():     # splits and bonuses left in the old prices
        a = d.index.get_loc(day)
        if d.c.iloc[a:a + 5].median() / d.c.iloc[max(0, a - 5):a].median() < .75:
            z = FRACTIONS[np.argmin(abs(np.log(FRACTIONS / k)))]
            f[day] = z if abs(np.log(z / k)) < .15 else k
    d = d.mul(f[::-1].cumprod()[::-1].shift(-1).fillna(1.0), axis=0)
    d["h"] = np.minimum(d.h, d.c.rolling(3, center=True, min_periods=1).max() * 1.25)
    if not (d.index < "2012-01-02").any():
        return None, "listed later"
    scale = (own / d.c).dropna().loc["2012":"2014"]
    if len(scale) < 60:
        return None, "no overlap"
    scale = scale.iloc[:120]
    if scale.std() / scale.mean() > .1:
        return None, "mismatch"
    return d.h[d.index < "2012-01-02"] * scale.median(), "ok"


def own_history(d: pd.DataFrame) -> pd.DataFrame:
    """Leaves out an earlier company that used the same symbol: a year without trading, or a price 5 times higher overnight."""
    new = (d.index.to_series().diff().dt.days > 365) | (d["open"] / d["close"].shift(1) > 5)
    return d.loc[new[new].index[-1]:] if new.any() else d


def read_peaks(kite, token: int, symbol: str, window: pd.Series, to) -> dict:
    """The peaks not passed by day `to`, from the stock's whole price history. Before 2012 only the highest price is used."""
    from momentum_paper import fix_gaps
    rows, a, end = [], dt.date(2012, 1, 1), pd.Timestamp(window.index[-1]).date()
    while a <= end:
        b = min(a + dt.timedelta(days=1990), end)
        time.sleep(0.34)
        rows += kite.historical_data(token, a, b, "day")
        a = b + dt.timedelta(days=1)
    d = pd.DataFrame(rows)
    d.index = pd.to_datetime([t.date() for t in d.pop("date")])
    d = own_history(d[~d.index.duplicated() & (d.index.dayofweek < 5)])
    d, _ = fix_gaps(d)
    k = (window / d["close"]).dropna()
    d["high"] *= k.median()
    h, peaks = d["high"], []
    if d.index[0] <= pd.Timestamp("2012-02-01"):
        try:
            old, _ = yahoo_before_2012(symbol, d["close"] * k.median())
        except (requests.RequestException, KeyError, ValueError):
            old = None
        if old is not None:
            peaks = [[str(old.idxmax().date()), float(old.max())]]
    add_peaks(peaks, h.values, h.index, 0, h.index.searchsorted(pd.Timestamp(to), side="right"))
    return dict(peaks=peaks, to=str(pd.Timestamp(to).date()))


def add_missing(st: dict, x: Data, kite, i: int, notes: list) -> None:
    """Reads the old peaks of stocks that are new to the NIFTY 500, or were away too long."""
    need = [s for s in sorted(x.members(i)) if s in x.ix and np.isfinite(x.C[i, x.ix[s]])
            and (not st["highs"].get(s) or pd.Timestamp(st["highs"][s]["to"]) < x.D[0] - pd.Timedelta(days=7))]
    if not need or kite is None:
        return
    try:
        tokens = {r["tradingsymbol"]: r["instrument_token"] for r in kite.instruments("NSE")}
    except Exception as e:
        notes.append(f"The old prices of {len(need)} new stocks could not be read ({type(e).__name__}). Tried again tomorrow.")
        return
    first = x.D.searchsorted(pd.Timestamp(st["upto"]), side="right")      # first day not yet processed
    for s in need[:60]:
        try:
            win = pd.Series(x.C[:, x.ix[s]], index=x.D).dropna()
            st["highs"][s] = read_peaks(kite, tokens.get(s) or tokens[s + "-BE"], s, win, x.D[max(0, first - SKIP - 1)])
        except Exception as e:
            notes.append(f"{s}: its old prices could not be read ({type(e).__name__}). Tried again tomorrow.")


# ---------------------------------------------------------------- the evening run

def book_view(b: dict, x: Data, i: int, nxt, bench) -> dict:
    """One portfolio as plain values, with the same field names the Momentum 500 page and orders use."""
    v, held = value(b, x, i), []
    for s, p in b["pos"].items():
        f = float(x.F[i, x.ix[s]])
        stop = p["best"] * (1 - TRAIL) if running(p) else 0.0
        if p["days"] < FALSE_DAYS:
            stop = max(stop, p["level"] * (1 - FALSE_DROP))
        held.append(dict(symbol=s, qty=p["qty"], entry_date=p["entry"], entry=p["px"], price=f, value=p["qty"] * f,
                         weight_pct=p["qty"] * f / v * 100, pnl=p["qty"] * (f - p["px"]), pnl_pct=(f / p["px"] - 1) * 100,
                         old_high=p["level"], sell_below=stop or None,
                         check_in=SLOW_DAYS - p["days"] if p["days"] <= SLOW_DAYS else None))
    px = lambda s: float(x.F[i, x.ix[s]])
    orders = [dict(action=o["action"], symbol=o["symbol"], qty=o["qty"], price=px(o["symbol"]), amount=o["qty"] * px(o["symbol"]),
                   reason=o["reason"]) for o in b["orders"]]
    targets = {s: p["qty"] for s, p in b["pos"].items()}
    for o in b["orders"]:
        targets[o["symbol"]] = 0 if o["action"] == "SELL" else o["qty"]
    targets = {s: q for s, q in targets.items() if q}
    level = {**{s: p["level"] for s, p in b["pos"].items()}, **{o["symbol"]: o["level"] for o in b["orders"] if "level" in o}}
    flows = pd.Series(b["flows"], dtype=float)
    curve = []
    for day, w in b["curve"]:
        paid = float(flows[flows.index <= day].sum())
        mine = None
        if bench is not None and len(flows):
            at = lambda d: bench.asof(pd.Timestamp(d) - pd.Timedelta(days=1))    # the close before the money counts
            mine = float(sum(a / at(d) for d, a in flows.items() if d <= day) * bench.asof(pd.Timestamp(day)))
        curve.append(dict(date=day, value=w, paid=paid, benchmark=mine))
    return dict(start=b["start"], value=v, base=v, cash=b["cash"], paid=float(flows.sum()), holdings=sorted(held, key=lambda h: -h["value"]),
                orders=orders, targets=targets, ours=sorted({f["symbol"] for f in b["fills"]}),
                stops={**{s: level[s] * (1 - FALSE_DROP) for s in targets}, **{h["symbol"]: h["sell_below"] for h in held
                                                                               if h["sell_below"] and h["symbol"] in targets}}, prices={s: px(s) for s in set(targets) | set(b["pos"])},
                fills=[dict(f, amount=f["qty"] * f["price"]) for f in b["fills"]][::-1], curve=curve,
                benchmark=curve[-1]["benchmark"] + float(flows[flows.index > curve[-1]["date"]].sum())
                if curve and curve[-1]["benchmark"] is not None else None,     # money not invested yet counts as cash
                deposits=[dict(date=d, amount=a) for d, a in sorted(b["flows"].items(), reverse=True)])


def view(st: dict, x: Data, i: int, nxt, notes, bench=None, now=None) -> dict:
    f = lambda s: float(x.F[i, x.ix[s]])
    mem, n = x.members(i), st["n"]
    mom = lambda s: float(x.mom[i, x.ix[s]])
    mine = (st["books"].get("real") or {}).get("pos", {})
    signals = [dict(symbol=s, date=c["date"], price=f(s), old_high=c["level"], high_date=c["high_date"][:7], age=c["age"],
                    above_pct=(f(s) / c["level"] - 1) * 100, volume=c["volume"], score=x.score(i, s), momentum=mom(s),
                    days_left=VALID_DAYS - (n - c["n"]), status="Held" if s in mine else buyable(c, x, i, s) or "Can be bought")
               for s, c in st["cands"].items() if s in x.ix]
    watch = [dict(symbol=s, crossed=k["date"], price=f(s), old_high=k["level"], high_date=k["high_date"][:7], age=k["age"],
                  above_pct=(f(s) / k["level"] - 1) * 100, best_volume=k["best"], score=x.score(i, s), momentum=mom(s),
                  days_left=SIGNAL_DAYS - (n - k["n"]))
             for s, l in st["cross"].items() if s in x.ix for k in l[-1:] if s not in st["cands"]]
    near = []
    for s in mem:
        h, j = st["highs"].get(s), x.ix.get(s)
        if j is None or not h or not np.isfinite(x.C[i, j]) or s in st["cross"] or s in st["cands"]:
            continue
        top = next((p for p in reversed(h["peaks"]) if p[1] >= x.C[i, j] and age(p, x.D[i]) >= MIN_AGE), None)
        if top and x.C[i, j] >= NEAR * top[1] and x.rc[i, j] <= top[1] \
                and x.score(i, s) >= MIN_SCORE and x.turn[i, j] >= MIN_TURNOVER:
            near.append(dict(symbol=s, price=f(s), old_high=top[1], high_date=top[0][:7], age=age(top, x.D[i]),
                             to_go_pct=(top[1] / f(s) - 1) * 100, score=x.score(i, s), momentum=mom(s)))
    books = {k: book_view(b, x, i, nxt, bench) for k, b in st["books"].items()}
    real = books.get("real") or book_view(new_book(nxt), x, i, nxt, None)
    return dict(run=(now or dt.datetime.now()).isoformat(timespec="seconds"), data_to=str(x.D[i].date()), next_open=str(nxt),
                notes=notes, signals=sorted(signals, key=lambda r: (r["status"] not in ("Can be bought", "Held"), -np.nan_to_num(r["momentum"], nan=-9.0))),
                watch=sorted(watch, key=lambda r: r["days_left"]), near=sorted(near, key=lambda r: r["to_go_pct"]),
                practice=books.get("practice"), has_money="real" in books, **real)


def save_view(v: dict) -> None:
    clean = json.loads(json.dumps(v), parse_constant=lambda _: None)    # NaN is not valid JSON
    with open(_path("view.tmp"), "w", encoding="utf-8") as f:
        json.dump(clean, f)
    os.replace(_path("view.tmp"), _path("view.json"))


def evening(n500: dict, prices: dict, last, nxt, kite=None, enabled=False, bench=None, now=None, progress_cb=None) -> dict:
    """Works through every trading day since the last run. n500 = Momentum 500's state (members, scores and
    the money given to this portfolio). Saves and returns the view."""
    st, notes = load_state(), []
    days = prices["NIFTY MIDCAP 150"].index
    days = days[(days.dayofweek < 5) & (days <= last)]
    stocks = {s: d for s, d in prices.items() if not s.startswith("NIFTY ")}
    x = Data.from_prices(stocks, days, n500["scores"], n500["members"])
    lost = [s for b in st["books"].values() for s in set(b["pos"]) | {o["symbol"] for o in b["orders"]} if s not in x.ix]
    if lost:
        raise RuntimeError(f"No prices for stocks held: {', '.join(sorted(set(lost)))}. Nothing saved.")
    notes += rescale(st, x)
    i = len(days) - 1
    if progress_cb:
        progress_cb("Checking breakouts", 0.97)
    add_missing(st, x, kite, i, notes)
    st["books"].setdefault("practice", new_book(nxt, PRACTICE))
    money = round(sum((n500.get("breakout_deposits") or {}).values()), 2)
    may = {"real": enabled, "practice": True}
    for k in range(days.searchsorted(pd.Timestamp(st["upto"]), side="right"), i + 1):
        step(st, x, k, may)
    real = st["books"].get("real")
    extra = round(money - (sum(real["flows"].values()) if real else 0.0), 2)
    if extra:
        if real is None:
            real = st["books"]["real"] = new_book(nxt)
        real["flows"][str(nxt)] = real["flows"].get(str(nxt), 0.0) + extra
        real["cash"] += extra
    for name, b in st["books"].items():
        plan(b, st, x, i, may[name])
    st["anchor"] = {s: (str(days[i].date()), float(x.F[i, x.ix[s]])) for s in st["highs"] if s in x.ix and np.isfinite(x.F[i, x.ix[s]])} \
        | {s: a for s, a in st["anchor"].items() if s not in x.ix}
    st["signals"] = st["signals"][-400:]
    save_state(st)
    v = view(st, x, i, nxt, notes, bench, now)
    v["new_money"] = extra
    import momentum_paper as mp
    mp.gain_is_profit(v, n500, "breakout", bench)
    save_view(v)
    return v


def symbols_needed() -> set[str]:
    """Stocks whose prices are needed even after they left the NIFTY 500."""
    try:
        st = load_state()
    except FileNotFoundError:
        return set()
    return {s for b in st["books"].values() for s in set(b["pos"]) | {o["symbol"] for o in b["orders"]}}


def alert(v: dict, auto: bool) -> tuple[str, str] | None:
    """(title, body) for the phone, or None when there is nothing to tell."""
    day = lambda s: f"{dt.date.fromisoformat(s):%a %d %b}"
    lines = [f"{o['action']} {o['symbol']} {o['qty']} ~Rs.{o['price']:,.0f} ({o['reason']})" for o in v["orders"]]
    if lines:
        title = f"Breakout: {len(lines)} order{'s' * (len(lines) > 1)} for {day(v['next_open'])}"
        if auto:
            lines.append("These run by themselves in the morning once you have logged in to Zerodha.")
    elif v.get("new_money"):
        title = "Breakout: money " + ("added" if v["new_money"] > 0 else "moved out")
    else:
        return None
    if v.get("new_money"):
        lines.append(f"Rs.{abs(v['new_money']):,.0f} {'added. It is used for the next breakouts' if v['new_money'] > 0 else 'moved out'}.")
    return title, "\n".join(lines + [n for n in v["notes"] if "Check" in n or "check" in n])
