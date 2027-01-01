"""NIFTY 500 momentum portfolio backtest (research; see
strategies/N500_Momentum_Portfolio_Spec.md). Not wired into live trading.

Everything is a dates x symbols matrix. A decision on day t uses data up to and
including t's close and trades at that close, like the live 15:10 rebalance."""

from __future__ import annotations

import bisect

import numpy as np
import pandas as pd

DEFAULTS = dict(
    score="M",            # E = live F&O score and gates, M = NSE 6m/12m risk-adjusted, MQ = M + quality
    fund_min=None,        # minimum fundamental score; None = filter off
    sector_min=None,      # minimum 0-100 sector score; None = off
    sector_entry_only=False,  # True: sector_min blocks new buys but does not force a sale
    sector_blend=0.0,     # share of the ranking taken from the sector score
    sector_cap=None,      # most holdings per sector when buying
    hi52_buy=None,        # new buys only: close / 52-week high at least this
    ath_buy=None,         # new buys only: close / highest price in the data at least this
    hi52_blend=0.0,       # share of the ranking taken from closeness to the 52-week high
    positions=20,
    weights="equal",      # equal | mcap | invvol
    max_weight=None,      # None = 2 / positions
    rebalance="M",        # W | M
    keep=2.0,             # hold until rank > keep x positions
    weak_exit=False,      # sell all while the weak index is below its average (weekly check)
    atr_trail=None,       # e.g. 4.0
    min_turnover=10e7,    # Rs, 60-day median
    min_price=20.0,
    cost=0.0020,          # per side
    next_open=False,      # decide on day t's close, trade at the next day's open
    circuits=False,       # cannot buy a stock closing locked up or sell one locked down
    capital=None,         # rupees: trade whole shares only (paper portfolio)
    start_flat=False,     # begin in cash and enter at the first strong week end
    reb_shift=0,          # make the monthly selection this many trading days after month end
    sip=0.0,              # money added at each monthly selection (same unit as capital),
                          # or a Series: amount in force from each date
    deposits=None,        # Series: money added (or taken out, negative) on exact dates
    sip_topup=False,      # also top kept holdings up to target, ignoring drift
    sell_fee=0.0,         # flat charge per sale (depository charge), same unit as capital
    drift=0.25,           # re-weight a kept holding only when this far off target
    hold_until_stop=False,  # filters and rank decide buys only; a holding leaves by its stop or a weak market
)


def _wilder(x: pd.DataFrame, n: int) -> pd.DataFrame:
    return x.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def _z(s: pd.Series) -> pd.Series:
    sd = s.std()
    return (s - s.mean()) / sd if sd and np.isfinite(sd) else s * 0.0


class Market:
    """Prices, membership and precomputed indicators."""

    def __init__(self, close, high, low, volume, members, index_close, fund=None, mcap=None, sector=None,
                 open_=None, raw_close=None, traded_value=None):
        self.C, self.members, self.fund = close, members, fund
        self.mdates = sorted(members)
        self.F = close.ffill()
        self.idx = index_close
        r = np.log(close / close.shift(1))
        self.vol = r.rolling(252, min_periods=200).std() * np.sqrt(252)
        self.r6, self.r12 = close / close.shift(126) - 1, close / close.shift(252) - 1
        self.m3, self.m6 = close.shift(5) / close.shift(68) - 1, close.shift(5) / close.shift(131) - 1
        self.hi52 = close / high.rolling(252, min_periods=200).max()
        self.ath = close / high.cummax()
        self.volx = volume.rolling(20).mean() / volume.rolling(63).mean()
        ema = lambda n: close.ewm(span=n, adjust=False, min_periods=n).mean()
        self.e21, self.e200 = ema(21), ema(200)
        self.e21_prev = self.e21.shift(5)
        d = close.diff()
        up, dn = _wilder(d.clip(lower=0), 14), _wilder(-d.clip(upper=0), 14)
        self.rsi = 100 - 100 / (1 + up / dn)
        pc = close.shift(1)
        tr = np.maximum(high - low, np.maximum((high - pc).abs(), (low - pc).abs()))
        self.atr = _wilder(tr, 14)
        # Filters use the prices and traded value people saw that day. Adjusted prices
        # would remove a stock today because of a split that happens years later.
        self.raw = close if raw_close is None else raw_close.ffill(limit=5)
        self.turn = (close * volume if traded_value is None else traded_value).rolling(60, min_periods=50).median()
        self.O = close if open_ is None else open_.where(open_ > 0)
        prev = self.F.shift(1)
        self.lock_up = (close >= high) & (close >= prev * 1.0475)
        self.lock_dn = (close <= low) & (close <= prev * 0.9525)
        self.last = {s: close[s].last_valid_index() for s in close}
        self.mcap = mcap
        self.sector = sector or {}

    def sector_scores(self, s, min_members=5):
        """0-100 per symbol: how its sector's median momentum score ranks among
        all sectors (100 = strongest). Unknown or tiny sectors get a neutral 50."""
        sec = pd.Series({x: self.sector.get(x) for x in s.index}, dtype=object)
        v = s.dropna()
        g = v.groupby(sec.reindex(v.index))
        med = g.median()[g.size() >= min_members]
        if len(med) < 2:
            return pd.Series(50.0, index=s.index)
        pct = (med.rank() - 1) / (len(med) - 1) * 100
        return sec.map(pct).astype(float).fillna(50.0)

    def ranked(self, d, p, drop=frozenset()):
        """Eligible symbols on day d, best first, with their scores."""
        i = bisect.bisect_right(self.mdates, str(d.date())) - 1
        if i < 0:
            return pd.Series(dtype=float)
        u = [s for s in self.members[self.mdates[i]] if s in self.C.columns and s not in drop]
        g = lambda m: m.loc[d, u]
        ok = (g(self.raw) >= p["min_price"]) & (g(self.turn) >= p["min_turnover"]) & g(self.r12).notna() \
            & g(self.vol).notna() & (g(self.C) > g(self.e200))
        q = None
        if self.fund is not None and (p["fund_min"] is not None or p["score"] == "MQ"):
            k = self.fund.index.searchsorted(d, side="right") - 1
            if k >= 0:
                q = self.fund.iloc[k].reindex(u)
        if p["fund_min"] is not None and q is not None and q.notna().sum() >= 100:
            ok &= (q >= p["fund_min"])
        if p["score"] == "E":
            rs = g(self.rsi)
            ok &= (g(self.C) > g(self.e21)) & (g(self.e21) > g(self.e21_prev)) \
                & (g(self.hi52) >= 0.75) & rs.between(45, 80)
        # z-scores over the liquid universe, not only the gate-passers
        s = pd.Series(0.0, index=u)
        if p["score"] == "E":
            for w, m in ((.40, self.m6), (.25, self.m3), (.20, self.hi52), (.15, self.volx)):
                s += w * _z(g(m)).fillna(0)
        else:
            s = (_z(g(self.r12) / g(self.vol)) + _z(g(self.r6) / g(self.vol))) / 2
            if p["score"] == "MQ" and q is not None and q.notna().sum() >= 100:
                s = (s + _z(q).fillna(-1.0)) / 2
        self.last_sector = None
        if p["sector_min"] is not None or p["sector_blend"]:
            sc = self.last_sector = self.sector_scores(s)
            if p["sector_min"] is not None and not p["sector_entry_only"]:
                ok &= sc >= p["sector_min"]
            if p["sector_blend"]:
                s = (1 - p["sector_blend"]) * s + p["sector_blend"] * _z(sc)
        if p["hi52_blend"]:
            s = (1 - p["hi52_blend"]) * s + p["hi52_blend"] * _z(g(self.hi52))
        return s[ok & s.notna()].sort_values(ascending=False)

    def weights(self, d, syms, score, p):
        cap = p["max_weight"] or 2 / p["positions"]
        if p["weights"] == "invvol":
            w = 1 / self.vol.loc[d, syms]
        elif p["weights"] == "mcap":
            z = score.reindex(syms).fillna(0)
            tilt = pd.Series(np.where(z >= 0, 1 + z, 1 / (1 - z)), index=syms)
            mc = self.mcap.loc[d, syms]
            w = mc.fillna(mc.median()) * tilt
        else:
            w = pd.Series(1.0, index=syms)
        # empty slots stay in cash
        total = len(syms) / p["positions"]
        w = w / w.sum() * total
        for _ in range(20):
            over = w > cap + 1e-12
            if not over.any():
                break
            spare = (w[over] - cap).sum()
            w[over] = cap
            room = w[w < cap - 1e-12]
            if room.empty:
                break
            w[room.index] += spare * room / room.sum()
        return w


def simulate(mk: Market, start, end, weak=None, drop=frozenset(), exposure=None, **over):
    """weak: bool Series by date (True = weak market). exposure: optional 0-1
    Series by date, the share of money to invest; replaces weak, acted on at week
    ends and monthly selections. Returns (equity, trades, stats)."""
    p = {**DEFAULTS, **over}
    n = p["positions"]
    dates = mk.C.loc[start:end].index
    wk = pd.Series(dates, index=dates).groupby([dates.isocalendar().year, dates.isocalendar().week]).max()
    week_end = set(wk)
    reb = set(week_end) if p["rebalance"] == "W" else \
        set(pd.Series(dates, index=dates).groupby([dates.year, dates.month]).max())
    if p["reb_shift"]:
        pos = {d: i for i, d in enumerate(dates)}
        reb = {dates[pos[d] + p["reb_shift"]] for d in reb if pos[d] + p["reb_shift"] < len(dates)}
    pending = {}
    cash, qty, info, eq, trades, traded, was_weak = 1.0, {}, {}, [], [], 0.0, False
    cash = float(p["capital"] or 1.0)
    was_weak = bool(p["start_flat"])
    fills, flows = [], {}
    level = 1.0  # share invested at the last change

    def trade(s, dq, px, d, why):
        nonlocal cash, traded
        if p["circuits"] and (mk.lock_up if dq > 0 else mk.lock_dn).at[d, s]:
            if dq < 0 and abs(qty[s] + dq) < 1e-12:
                pending[s] = why  # keep trying until it can be sold
            return
        if p["capital"]:
            # whole shares as they traded that day, before later splits
            k = mk.F.at[d, s] / mk.raw.at[d, s]
            k = k if np.isfinite(k) and k > 0 else 1.0
            if dq > 0:
                dq = np.floor(dq * k + 1e-9) / k
            elif qty[s] + dq > 1e-9:
                dq = -np.floor(-dq * k + 1e-9) / k
            if dq == 0:
                return
        v = dq * px
        cash -= v + abs(v) * p["cost"] + (p["sell_fee"] if dq < 0 else 0.0)
        fills.append(dict(date=d, symbol=s, qty=dq, price=px, reason=why or ("buy" if dq > 0 else "trim")))
        traded += abs(v) / max(value, 1e-9)
        qty[s] = qty.get(s, 0.0) + dq
        if dq > 0 and s not in info:
            info[s] = dict(entry=d, px=px, peak=px)
        if qty[s] <= 1e-12:
            e = info.pop(s)
            del qty[s]
            trades.append((s, e["entry"], d, px / e["px"] - 1, why))

    all_days = mk.C.index
    for today in dates:
        # d is the day whose close the decision uses; today is the day it trades
        d = today
        px = mk.F.loc[today]
        if p["next_open"]:
            d = all_days[all_days.get_loc(today) - 1]
            px = mk.O.loc[today].fillna(mk.F.loc[d])
        add = 0.0
        if d in reb and today != dates[0]:
            add = p["sip"]
            if isinstance(add, pd.Series):
                add = add.asof(today)
                add = 0.0 if pd.isna(add) else float(add)
        if p["deposits"] is not None:   # one dated on a day without trading counts on the next trading day
            when = p["deposits"].index
            add += float(p["deposits"][(when > all_days[all_days.get_loc(today) - 1] if today != dates[0] else when >= today) & (when <= today)].sum())
        if add:
            cash += add
            flows[today] = add
        value = cash + sum(q * px[s] for s, q in qty.items())
        for s, why in list(pending.items()):
            pending.pop(s)
            if s in qty:
                trade(s, -qty[s], px[s], today, why)
        for s in list(qty):
            if mk.last[s] < today:
                trade(s, -qty[s], px[s], today, "no more prices")
            elif p["atr_trail"]:
                info[s]["peak"] = max(info[s]["peak"], mk.F.at[d, s])
                if mk.F.at[d, s] < info[s]["peak"] - p["atr_trail"] * mk.atr.loc[d, s]:
                    trade(s, -qty[s], px[s], today, "stop")
        is_weak = bool(p["weak_exit"] and weak is not None and weak.asof(d))
        want = 1.0
        if exposure is not None:
            want = float(exposure.asof(d))
            is_weak = want <= 0
        if d in week_end and is_weak:
            for s in list(qty):
                trade(s, -qty[s], px[s], today, "weak market")
            was_weak = True
        elif (d in reb and not is_weak) or (d in week_end and was_weak and not is_weak):
            was_weak, level = False, want
            r = mk.ranked(d, p, drop)
            zone = set(qty) if p["hold_until_stop"] else set(r.index[:int(round(n * p["keep"]))])
            for s in list(qty):
                if s not in zone:
                    trade(s, -qty[s], px[s], today, "rank")
            pick = list(qty)
            count = {}
            for s in pick:
                count[mk.sector.get(s, s)] = count.get(mk.sector.get(s, s), 0) + 1
            for s in r.index:
                if len(pick) >= n:
                    break
                sec = mk.sector.get(s, s)
                if s in qty or (p["sector_cap"] and count.get(sec, 0) >= p["sector_cap"]) \
                        or (p["sector_min"] is not None and mk.last_sector[s] < p["sector_min"]) \
                        or (p["hi52_buy"] and not mk.hi52.at[d, s] >= p["hi52_buy"]) \
                        or (p["ath_buy"] and not mk.ath.at[d, s] >= p["ath_buy"]):
                    continue
                pick.append(s)
                count[sec] = count.get(sec, 0) + 1
            if pick:
                w = mk.weights(d, pick, r, p) * want
                plan = {s: w[s] * value / px[s] - qty.get(s, 0.0) for s in pick}
                plan = {s: q for s, q in plan.items()
                        if s not in qty or abs(q) > p["drift"] * w[s] * value / px[s]
                        or (p["sip_topup"] and q > 0)}
                for s, q in sorted(plan.items(), key=lambda kv: kv[1] * px[kv[0]]):
                    if q > 0:
                        q = min(q, max(cash, 0) / (px[s] * (1 + p["cost"])))
                    if abs(q) * px[s] > 1e-6:
                        trade(s, q, px[s], today, "")
        elif d in week_end and qty and abs(want - level) > 1e-9:
            for s in list(qty):
                dq = qty[s] * (want / level - 1)
                if dq > 0:
                    dq = min(dq, max(cash, 0) / (px[s] * (1 + p["cost"])))
                trade(s, dq, px[s], today, "")
            level = want
        eq.append(cash + sum(q * mk.F.at[today, s] for s, q in qty.items()))
    worth = pd.Series(eq, index=dates)  # money, including instalments
    e = worth / float(p["capital"] or 1.0)
    if flows:  # growth of one unit, so instalments do not count as return
        added = pd.Series(flows).reindex(dates).fillna(0.0)
        e = (worth / (worth.shift(1).fillna(float(p["capital"] or 1.0)) + added)).cumprod()
    yrs = (dates[-1] - dates[0]).days / 365.25
    y = e.groupby(e.index.year).last()
    stats = dict(cagr=(e.iloc[-1] ** (1 / yrs) - 1) * 100 if yrs else 0.0, dd=((e / e.cummax().clip(lower=1.0)) - 1).min() * 100,
                 yrs={int(k): round(float(v), 1) for k, v in ((y / y.shift(1).fillna(1.0) - 1) * 100).items()},
                 n=len(trades), win=float(np.mean([t[3] > 0 for t in trades]) * 100) if trades else 0.0,
                 turnover=traded / 2 / yrs if yrs else 0.0, cash=cash, fills=fills, worth=worth, flows=flows,
                 holdings={s: dict(qty=q, **info[s]) for s, q in qty.items()}, in_cash_rule=was_weak)
    return e, trades, stats
