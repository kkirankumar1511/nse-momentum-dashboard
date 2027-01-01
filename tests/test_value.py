"""Value portfolio: cheapness, holding rules, evening runs, and its money next to the other two portfolios.
Run: python tests/test_value.py"""
import datetime as dt
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np
import pandas as pd
import test_momentum_live as t      # its fake broker, clock and database (also runs its checks)
from test_momentum_live import PX, Broker, config, ml, mp, state_db

vp, VAL, BRK, M500 = ml.vp, ml.VAL, ml.BRK, ml.M500
vp.DIR, ml.bp.DIR = mp.DIR + "_v", mp.DIR + "_b"
vp.refresh_face = lambda *a: None       # no internet in tests


# ---------------------------------------------------------------- results per share
def year(end, known, pat=100.0, eps=10.0, equity=500.0, **kw):
    return dict(period_end=end, known_as_of=pd.Timestamp(known), pat=pat, eps_basic=eps, total_equity=equity, **kw)


f = dict(taxonomy="general", bs_years=[year("2026-03-31", "2026-05-10 18:00"), year("2025-03-31", "2025-05-12 18:00", eps=8.0, equity=None),
                                       year("2024-03-31", "2024-05-12 18:00", eps=6.0, equity=300.0)])
assert vp.per_share(f, "2026-05-31") == (10.0, 50.0)
assert vp.per_share(f, "2026-05-10") == (8.0, 24.0)          # published that evening: not known at that day's close. Equity from the year before
assert vp.per_share(f, "2026-05-31", [("2026-08-01", 0.5)]) == (5.0, 25.0)        # a split after the filing
assert vp.per_share(f, "2026-05-31", [("2026-05-01", 0.5)]) == (10.0, 50.0)       # a split before it
assert np.isnan(vp.per_share(f, "2028-01-01")[0]) and np.isnan(vp.per_share(f, "2020-01-01")[0])      # too old, none yet
late = dict(taxonomy="general", bs_years=[year("2026-03-31", "2026-05-10", equity=None), year("2023-03-31", "2023-05-10", equity=300.0)])
assert vp.per_share(late, "2026-05-31")[0] == 10.0 and np.isnan(vp.per_share(late, "2026-05-31")[1])      # a book value three years old is not used
bank = dict(taxonomy="banking", bs_years=[dict(period_end="2026-03-31", known_as_of=pd.Timestamp("2026-05-01"), pat=200.0, bank_capital=20.0, total_equity=1000.0)])
assert vp.per_share(bank, "2026-06-01", face=[("2000-01-01", 2.0), ("2026-06-15", 1.0)]) == (20.0, 100.0)
r = pd.DataFrame(dict(ey=[.10, .05, .02, -.01, .03, .2], by=[.5, .4, np.nan, .9, .1, 1]), index=list("ABCDEZ"))
c = vp.cheapness(r, dict.fromkeys("ABCDE", "x") | {"Z": "y"})
assert c["A"] > c["B"] > c["C"] and np.isnan(c["D"]) and np.isnan(c["Z"]), c     # loss maker, one-company sector


# ---------------------------------------------------------------- a small market, evening by evening
D = pd.DatetimeIndex([d for d in pd.bdate_range("2024-06-03", "2027-04-09") if mp.nse_holidays.is_trading_day(d.date())])
S = [f"S{i:03d}" for i in range(120)]        # the engine uses the cheapness filter from 100 valued companies up
rng = np.random.default_rng(3)


def market(crash=(), weak_from=None, seed=3):
    g = np.random.default_rng(seed)
    C = pd.DataFrame(100 * np.exp(np.cumsum(0.0008 + 0.00001 * np.arange(120) + g.normal(0, .008, (len(D), 120)), axis=0)), D, S)
    for s, day in crash:
        C.loc[day:, s] *= 0.82
    out = {s: pd.DataFrame(dict(open=C[s].shift(1).fillna(100.0), high=C[s] * 1.01, low=C[s] * .99, close=C[s], volume=5e6), D) for s in S}
    for n in mp.INDEX_WEIGHTS:
        x = pd.Series(1000 * np.exp(.0005 * np.arange(len(D))), D)
        if weak_from:
            x[weak_from:] *= 0.7
        out[n] = pd.DataFrame(dict(open=x, high=x, low=x, close=x, volume=1.0), D)
    return out


PRICES = market()
filings = {s: dict(taxonomy="general", bs_years=[year("2026-03-31", "2026-05-10", eps=4.0 + (7 * i) % 30, equity=400.0 + 3 * i)]) for i, s in enumerate(S)}
vp.MIN_VALUED = 100


def n500(**kw):
    return dict(members={"2024-01-01": S}, filings=filings, sector={s: "ABC"[i % 3] for i, s in enumerate(S)}, shares=dict.fromkeys(S, 1e7), **kw)


def evenings(first, last, prices=PRICES, state=None, new=True, on=True):
    """Runs every evening from first to last. Returns the last view."""
    if new:
        shutil.rmtree(vp.DIR, ignore_errors=True)
        vp.save_state(vp.new_state())
    for d in D[(D >= first) & (D <= last)]:
        v = vp.evening(state or n500(), {s: x[:d].copy() for s, x in prices.items()}, d, mp.next_trading_day(d.date()), now=dt.datetime(2027, 1, 1), enabled=on)
    return v


v = evenings("2026-12-31", "2027-01-01")
st = vp.load_state()
assert list(st["cheap"].index) == [pd.Timestamp("2026-12-31")] and st["books"]["practice"]["start"] == dt.date(2027, 1, 1)
assert not v["has_money"] and v["orders"] == [] and v["value"] == 0 and v["paid"] == 0 and v["practice"]["value"] == vp.PRACTICE
assert v["picks"] and all(p["cheap"] >= 60 and p["pe"] > 0 and p["pb"] > 0 for p in v["picks"]) and len({p["symbol"] for p in v["picks"]}) == len(v["picks"])
v = evenings("2026-12-31", "2027-03-31")
st = vp.load_state()
assert [str(d.date()) for d in st["cheap"].index] == ["2026-12-31", "2027-01-29", "2027-02-26", "2027-03-31"], st["cheap"].index
held = {h["symbol"] for h in v["practice"]["holdings"]}
assert held and not v["has_money"] and not any("changed" in n for n in v["notes"]), v["notes"]

# Bought only if cheap at that month end; once bought, never sold for being expensive and never cut back.
flip = {s: dict(h, bs_years=h["bs_years"] + [year("2026-12-31", "2027-01-20", eps=0.05, equity=5.0)]) if s in held else h for s, h in filings.items()}
v2 = evenings("2026-12-31", "2027-03-31", state=dict(n500(), filings=flip))
row = vp.load_state()["cheap"].iloc[-1]
assert held & {h["symbol"] for h in v2["practice"]["holdings"]} == held and (row[sorted(held)].fillna(0) < 60).any()
assert {f["reason"] for f in v2["practice"]["fills"] if f["action"] == "SELL"} <= {"Trailing stop hit"}, v2["practice"]["fills"]

# A deep fall sells at the next open. A weak market sells everything at the week's end.
s = sorted(held)[0]
v2 = evenings("2026-12-31", "2027-03-31", market(crash=[(s, "2027-03-16")]))
assert [(f["date"], f["reason"]) for f in v2["practice"]["fills"] if f["symbol"] == s and f["action"] == "SELL"] == [("2027-03-17", "Trailing stop hit")]
v2 = evenings("2026-12-31", "2027-03-31", market(weak_from="2027-03-09"))
assert not v2["practice"]["holdings"] and {f["reason"] for f in v2["practice"]["fills"] if f["date"] == "2027-03-15"} == {"Market turned weak"}, v2["practice"]["fills"][:3]

# The future changes nothing in the past.
one = evenings("2026-12-31", "2027-02-26")
mixed = {s: x.copy() for s, x in PRICES.items()}
for x in mixed.values():
    x.loc["2027-03-01":] *= rng.uniform(.3, 3, x.loc["2027-03-01":].shape)
assert json.dumps({**one, "run": 0}) == json.dumps({**evenings("2026-12-31", "2027-02-26", mixed), "run": 0})

# A split: earlier prices are halved, results per share follow, no trade is changed.
evenings("2026-12-31", "2027-02-26")
halved = {s: x.copy() for s, x in PRICES.items()}
halved[s].loc[:, ["open", "high", "low", "close"]] *= .5
v2 = evenings("2027-03-01", "2027-03-01", halved, new=False)
assert [round(f, 3) for _, f in vp.load_state()["splits"][s]] == [0.5] and list(vp.load_state()["splits"]) == [s]

# Real money: counts from the next day, later money is added, and both are reported once.
given = n500(value_deposits={"2027-01-05": 200000.0})
v = evenings("2026-12-31", "2027-01-01")
v = evenings("2027-01-04", "2027-01-04", state=given, new=False)
assert v["has_money"] and v["value"] == 0 and v["base"] == 200000 and v["new_money"] == 200000 and v["benchmark"] is None
v = evenings("2027-01-05", "2027-01-29", state=given, new=False)
assert v["new_money"] == 0 and abs(v["paid"] - 200000) < 1e-6 and v["holdings"] and v["targets"]
given["value_deposits"]["2027-02-01"] = 100000.0
v = evenings("2027-02-01", "2027-02-26", state=given, new=False)
assert v["paid"] == 300000 and {d["amount"] for d in v["deposits"]} == {200000.0, 100000.0} and v["value"] > 250000
assert vp.symbols_needed() >= {h["symbol"] for h in v["holdings"]}
json.dumps(v, allow_nan=True)
# Money given while it is switched off only waits. Switched on, it starts with all of it and today's list.
wait = n500(value_deposits={"2027-01-05": 30000.0, "2027-02-01": 20000.0})
v = evenings("2026-12-31", "2027-02-10", state=n500(value_deposits={"2027-01-05": 30000.0}), on=False)
v = evenings("2027-02-11", "2027-02-11", state=wait, new=False, on=False)
assert "real" not in vp.load_state()["books"] and not v["holdings"] and not v["orders"] and not v["targets"] and not v["fills"]
assert v["has_money"] and v["base"] == v["value"] == v["cash"] == v["paid"] == 50000 and len(v["deposits"]) == 2
v = evenings("2027-02-12", "2027-02-12", state=wait, new=False)
b_ = vp.load_state()["books"]["real"]
assert b_["capital"] == 50000 and not b_["deposits"] and b_["start"] > dt.date(2027, 2, 12) and v["base"] == 50000 and not v["fills"]
wait["value_deposits"]["2027-03-01"] = 5000.0
v = evenings("2027-02-15", "2027-03-31", state=wait, new=False)
assert v["paid"] == 55000 and v["holdings"] and all(h["entry_date"] > "2027-02-12" for h in v["holdings"])
# The comparison version leaves out companies with a low or missing score; the main one does not look at it.
ch = pd.DataFrame([[90.0, 90.0, 90.0, np.nan]], [pd.Timestamp("2026-12-31")], list("ABCD"))
sc = pd.DataFrame([[70.0, 60.0, 80.0], [60.0, 90.0, 90.0]], [pd.Timestamp("2026-12-01"), pd.Timestamp("2027-01-01")], list("ABD"))
assert vp.sound_only(ch, sc).iloc[0].fillna(-1).tolist() == [90.0, 0.0, 0.0, -1.0]
low = evenings("2026-12-31", "2027-02-26", state=n500(scores=pd.DataFrame(10.0, [pd.Timestamp("2026-12-01")], S)))
assert low["practice_monthly"] == vp.PRACTICE and low["practice"]["holdings"]
# Size classes: by rank among the members, with a stock outside the index placed by the same cut-offs.
import types
caps = pd.Series({f"M{i}": 1000.0 - i for i in range(300)} | {"OUT": 950.5, "NEW": np.nan})
z = mp.size_classes(types.SimpleNamespace(mcap=pd.DataFrame([caps], [D[0]])), [f"M{i}" for i in range(300)], D[0])
assert (z["M0"], z["M99"], z["M100"], z["M249"], z["M250"], z["OUT"]) == ("large", "large", "mid", "mid", "small", "large") and "NEW" not in z
assert mp.size_classes(types.SimpleNamespace(mcap=pd.DataFrame([caps], [D[0]])), ["M1"], D[0]) == {}
# Broken filings: nothing is saved for that month.
try:
    evenings("2026-12-31", "2027-01-01", state=dict(n500(), filings={s: filings[s] for s in S[:4]}))
    raise SystemExit("worked with 4 companies")
except RuntimeError as e:
    assert "could be valued" in str(e) and vp.load_state()["cheap"].empty

# ---------------------------------------------------------------- money and orders of three portfolios
ml.dt = dt      # the real clock again
config.STRATEGY["cash_sweep_enabled"] = False
DAY = t.DAY


def fresh(cash, hold, **given):
    t.clean()
    for m in (vp, ml.bp):
        shutil.rmtree(m.DIR, ignore_errors=True)
        os.makedirs(m.DIR)
    state_db.update_strategy_config({ml.MOVES: [], BRK.share: 0, VAL.share: 0})
    mp.save_state({f"{k}_deposits": {"2027-01-04": a} for k, a in given.items()})
    return Broker(cash, hold, PX).install()


assert not ml.enabled(VAL) and not ml.auto_on(VAL) and config.STRATEGY["value_new_money_pct"] == 0      # off and without money from the start
b = fresh(20000, {})
assert ml.money_for(VAL) == 0 and ml.money_for(M500) == 20000
try:
    ml.execute(t.view({"AAA": 10}, [("AAA", 10)]), None, now=DAY, st=VAL)
    raise SystemExit("Value ordered while switched off")
except RuntimeError:
    assert not b.sent
ml.set_enabled(True, VAL)
ml.set_enabled(True, BRK)
# Each spends its own money and sells its own shares, even of the same stock.
b = fresh(20000, {}, breakout=3000, value=5000)
assert [ml.money_for(s) for s in ml.ALL] == [12000, 3000, 5000]
ml.execute(t.view({"AAA": 99}, [("AAA", 99)]), None, now=DAY, st=VAL)
ml.execute(t.view({"AAA": 99}, [("AAA", 99)]), None, now=DAY, st=BRK)
ml.execute(t.view({"AAA": 20}, [("AAA", 20)]), None, now=DAY)
own = [ml.own_quantities(s)["AAA"] for s in ml.ALL]
assert own == [20, 29, 49] and b.hold["AAA"] == 98 and [ml.booked_quantities(s)["AAA"] for s in ml.ALL] == own, own
assert abs(sum(ml.money_for(s) for s in ml.ALL) - b.cash) < 1
ml.execute(t.view({}, [], ours=["AAA"]), None, sell_others=True, now=DAY)
ml.execute(t.view({}, [], ours=["AAA"]), None, now=DAY, st=VAL)
assert b.hold["AAA"] == 29 and ml.own_quantities(BRK) == {"AAA": 29} and not ml.own_quantities(VAL) and not ml.own_quantities(M500)

# New money is split by the shares, never above 100 in all; off means no share.
b = fresh(20000, {})
state = mp.load_state()
eve = lambda d: (dt.date(2027, 1, d + 1), dt.datetime(2027, 1, d, 16, 5))
ml.find_new_money(state, *eve(4))
state_db.update_strategy_config({BRK.share: 20, VAL.share: 30})
b.cash += 10000
ml.find_new_money(state, *eve(5))
assert (state["deposits"], state["breakout_deposits"], state["value_deposits"]) == ({"2027-01-06": 5000.0}, {"2027-01-06": 2000.0}, {"2027-01-06": 3000.0})
state_db.update_strategy_config({BRK.share: 80, VAL.share: 50})
assert ml.new_money_shares() == {BRK: 80, VAL: 20}
ml.set_enabled(False, BRK)
assert ml.new_money_shares() == {BRK: 80, VAL: 20}      # its part waits as cash
ml.set_enabled(True, BRK)

# Money moves between any two; the total never changes, and only free cash moves.
b = fresh(20000, {})
state = mp.load_state()
ml.plan_move(VAL, 8000, state, M500)
ml.plan_move(BRK, 3000, state, VAL)
assert ml.free_to_move(M500, state) == 12000
assert ml.apply_moves(state, *eve(5)) == [] and not ml.planned_moves(state)
assert [ml.money_for(s, state) for s in ml.ALL] == [12000, 3000, 5000]
ml.plan_move(M500, 9000, state, VAL)
assert "Only Rs.5,000" in ml.apply_moves(state, *eve(6))[0] and [ml.money_for(s, state) for s in ml.ALL] == [17000, 3000, 0]
assert abs(sum(sum(state[s.deposits].values()) for s in ml.ALL)) < 1e-6
assert [ml.ends(m) for m in state["moves_done"]] == [(M500, VAL), (VAL, BRK), (VAL, M500)]
assert ml.ends(dict(to="breakout")) == (M500, BRK) and ml.ends(dict(to="momentum500")) == (BRK, M500)      # saved before Value existed

a = dict(orders=[], next_open="2027-01-05", notes=[], new_money=0)
assert vp.alert(a, True) is None and "money added" in vp.alert({**a, "new_money": 5000.0}, True)[0]
assert vp.alert({**a, "orders": [dict(action="BUY", symbol="ITC", qty=2, price=400.0, reason="New pick")]}, True)[0] == "Value: 1 order for Tue 05 Jan"
for m in (vp, ml.bp):
    shutil.rmtree(m.DIR, ignore_errors=True)
print("all value checks passed")

# The cash fund's gain is profit here too, waiting or invested.
g = n500(value_deposits={"2027-01-05": 30000.0, "2027-01-12": 50.0}, fund_gain={"value": {"2027-01-12": 50.0}})
v = evenings("2026-12-31", "2027-01-11", state=g, on=False)
assert v["new_money"] == 0 and v["base"] == 30050 and v["value"] == v["paid"] == 30000 and v["late_gain"] == 50, v["paid"]
v = evenings("2027-01-12", "2027-01-20", state=g, new=False, on=False)
assert v["value"] == v["base"] == 30050 and v["paid"] == 30000 and [d["amount"] for d in v["deposits"]] == [30000.0] and v["fund_gain"] == 50
v = evenings("2027-01-21", "2027-02-26", state=g, new=False)
assert v["paid"] == 30000 and all(c["paid"] == 30000 for c in v["curve"]) and len(v["deposits"]) == 1
print("value: cash fund gain checks passed")
