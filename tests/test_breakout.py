"""Breakout engine, its money and its orders next to Momentum 500, with a fake broker and a throwaway database.
Run: python tests/test_breakout.py"""
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np
import pandas as pd
import test_momentum_live as t      # its fake broker, clock and database (also runs its checks)
from test_momentum_live import PX, Broker, config, lr, ml, mp, state_db

bp, BRK, M500 = ml.bp, ml.BRK, ml.M500


# ---------------------------------------------------------------- engine
def market(n=720, **stocks):
    """Flat prices at 100 (old peak 120, an even older one at 300), then per stock {day: (close, volume)}."""
    D = pd.bdate_range("2024-01-01", periods=n)
    C = pd.DataFrame(100.0, D, sorted(stocks))
    C.iloc[:300] = np.linspace(80, 100, 300)[:, None]
    V = pd.DataFrame(2e6, D, C.columns)
    H = C * 1.001
    H.iloc[20] = 120.0
    for s, moves in stocks.items():
        for d, (c, v) in sorted(moves.items()):
            C.loc[D[d:], s] = c
            H.loc[D[d:], s] = c * 1.001
            V.loc[D[d], s] = v
    score = pd.DataFrame(80.0, [D[0]], C.columns)
    return D, C, H, V, score


def play(D, C, H, V, score, upto=None, money=100000.0, may=True):
    x = bp.Data(C, H, V, C.copy(), scores=score, members={str(D[0].date()): list(C.columns)})
    st = bp.new_state(str(D[639].date()))
    for s in C.columns:
        st["highs"][s] = dict(peaks=[["2015-02-10", 300.0], ["2018-05-10", 120.0]], to=str(D[500].date()))
    st["books"]["real"] = bp.new_book(str(D[640].date()), money)
    for i in range(640, upto or len(D)):
        bp.step(st, x, i, {"real": may})
    return st, x


# A crosses on normal volume, its strong day comes 2 days later. B crosses but never gets volume. C is too far up. D fails.
# F has far too much volume.
mk = market(A={645: (121.0, 2e6), 647: (123.0, 4e6)}, B={645: (121.0, 2e6)}, C={645: (150.0, 5e6)},
            D={645: (121.0, 4e6), 655: (110.0, 2e6)}, E={},
            F={645: (121.0, 13e6)})
st, x = play(*mk, upto=648)
b = st["books"]["real"]
assert [o["symbol"] for o in b["orders"]] == ["A"] and list(b["pos"]) == ["D"], (b["orders"], b["pos"])
assert b["orders"][0]["qty"] == int(bp.value(b, x, 647) / 10 // 123) and st["cands"]["A"]["level"] == 120.0
assert "B" in st["cross"] and "F" in st["cross"] and bp.buyable(st["cands"]["C"], x, 647, "C") == "More than 15% above the old peak"
st, x = play(*mk)
b = st["books"]["real"]
f = [(r["action"], r["symbol"], r["reason"]) for r in b["fills"]]
assert f[0][:2] == ("BUY", "D") and ("SELL", "D", "False breakout") in f and "A" in b["pos"] and "B" not in st["cross"], f
assert abs(b["cash"] + sum(p["qty"] * x.F[-1, x.ix[s]] for s, p in b["pos"].items()) - b["curve"][-1][1]) < 1e-6
# The cash fund's gain is in the value, not in the money put in.
b["flows"]["2026-07-01"] = 40.0
v = dict(bp.book_view(b, x, x.C.shape[0] - 1, dt.date(2026, 12, 31), None), next_open="2026-12-31", data_to="2026-12-30", new_money=0.0)
mp.gain_is_profit(v, {"fund_gain": {"breakout": {"2026-07-01": 40.0}}}, "breakout")
assert v["paid"] == 100000 and len(v["deposits"]) == 1 and v["curve"][-1]["paid"] == 100000 and v["late_gain"] == 0, v["paid"]
# Switched off: nothing is bought. Low score: nothing is bought.
assert not play(*mk, may=False)[0]["books"]["real"]["fills"]
D, C, H, V, score = mk
assert not play(D, C, H, V, score * 0.5)[0]["books"]["real"]["fills"]
# Up less than 10% after 125 trading days: sold at the next open.
mk = market(950, A={645: (121.0, 4e6)})
f = play(*mk)[0]["books"]["real"]["fills"]
assert [r["reason"] for r in f][1:] == [bp.WHY["slow"]], f
assert mk[0].get_loc(f[1]["date"]) - mk[0].get_loc(f[0]["date"]) == 126, f
# A winner has no time limit. It is sold 20% below its best close, and not on a smaller fall.
mk = market(1100, A={645: (121.0, 4e6), 700: (150.0, 2e6), 760: (200.0, 2e6), 800: (161.0, 2e6), 1050: (159.0, 2e6)})
st, x = play(*mk, upto=1040)
p_ = st["books"]["real"]["pos"]["A"]
h = bp.book_view(st["books"]["real"], x, 1039, "2029-01-01", None)
assert p_["days"] > 380 and p_["best"] == 200 and h["holdings"][0]["sell_below"] == h["stops"]["A"] == 160 and h["holdings"][0]["check_in"] is None
f = play(*mk)[0]["books"]["real"]["fills"]
assert [r["reason"] for r in f][1:] == [bp.WHY["trail"]] and mk[0].get_loc(f[1]["date"]) == 1051, f
# The strongest momentum is bought first, whatever the score.
mk = market(**{s: {645: (121.0, 4e6)} for s in "ABCDEFGHIJKL"})
mk[1].loc[:mk[0][500], "L"] = mk[1].loc[:mk[0][500], "L"] * .7
mk[4].loc[:, "L"] = 66.0
got = [r["symbol"] for r in play(*mk, upto=650)[0]["books"]["real"]["fills"]]
assert len(got) == 10 and got[0] == "L", got
# The list of peaks: same as looking back over every bar.
rng = np.random.default_rng(3)
D_, H_ = pd.bdate_range("2015-01-01", periods=1500), 100 * np.exp(np.cumsum(rng.normal(-.002, .02, 1500)))
peaks, half = [], []
bp.add_peaks(peaks, H_, D_, 0, 1400)
bp.add_peaks(half, H_, D_, 0, 700)
bp.add_peaks(half, H_, D_, 700, 1400)
brute = [[str(D_[k].date()), float(H_[k])] for k in range(1400) if H_[k] == H_[max(0, k - 63):k + 64].max() and H_[k] >= H_[k:1400].max()]
assert peaks == half == brute and len(peaks) > 1, (peaks, brute)
# The future changes nothing in the past.
D, C, H, V, score = market(A={645: (121.0, 4e6)}, B={650: (122.0, 5e6)}, D={645: (121.0, 4e6), 655: (110.0, 2e6)})
one = play(D, C, H, V, score, upto=660)[0]
rng = np.random.default_rng(1)
C2, H2, V2 = C.copy(), H.copy(), V.copy()
for m in (C2, H2, V2):
    m.iloc[660:] *= rng.uniform(.3, 3, m.iloc[660:].shape)
assert one == play(D, C2, H2, V2, score, upto=660)[0]
# A split: saved levels follow, shares double.
st, x = play(D, C, H, V, score, upto=650)
st["anchor"] = {"A": (str(D[649].date()), 242.0)}      # yesterday's saved close, before prices were halved
best = st["books"]["real"]["pos"]["A"]["best"]
q, lvl = st["books"]["real"]["pos"]["A"]["qty"], st["books"]["real"]["pos"]["A"]["level"]
assert "A: " in bp.rescale(st, x)[0]
p_ = st["books"]["real"]["pos"]["A"]
assert p_["qty"] == q * 2 and p_["level"] == lvl / 2 and p_["best"] == best / 2 and st["highs"]["A"]["peaks"][1][1] == 60.0
# A symbol used by another company before: only the present company's prices count.
d = pd.DataFrame(dict(open=10.0, close=10.0), D[:300])
assert len(bp.own_history(d)) == 300 and len(bp.own_history(d.drop(D[20:290]))) == 10
d.loc[D[200]:] = 500.0
assert len(bp.own_history(d)) == 100

# ---------------------------------------------------------------- money and orders
ml.dt = dt
config.STRATEGY["cash_sweep_enabled"] = False


def fresh(cash, hold, given=0.0):
    t.clean()
    bp.DIR = mp.DIR + "_b"
    os.makedirs(bp.DIR)
    state_db.update_strategy_config({ml.MOVES: [], BRK.share: 0})
    mp.save_state({"breakout_deposits": {"2027-01-04": given}} if given else {})
    return Broker(cash, hold, PX).install()


DAY = t.DAY
ml.set_enabled(False, BRK)
v = t.view({"AAA": 10}, [("AAA", 10)])
# Off and without money: Momentum 500 sees all the cash, Breakout none, and Breakout cannot order.
b = fresh(20000, {})
assert ml.money_for(M500) == 20000 and ml.money_for(BRK) == 0 and ml.keep_free() == 0
try:
    ml.execute(v, None, now=DAY, st=BRK)
    raise SystemExit("Breakout ordered while switched off")
except RuntimeError:
    assert not b.sent
ml.set_enabled(True, BRK)
ml.execute(v, None, now=DAY, st=BRK)
assert not b.sent      # switched on, but no money given

# The cash fund leaves the money for today's open orders alone, and only that.
b = fresh(20000, {}, given=5000)
json.dump(t.view({"CCC": 2, "AAA": 5}, [], {"CCC": 1000.0}), open(BRK.path("view.json"), "w"))
assert abs(ml.keep_free(DAY.date()) - 2500 * 1.03) < 1 and ml.keep_free(dt.date(2027, 1, 5)) == 0
state_db.set_strategy_holding("breakout", "CCC", 2)
b.hold["CCC"] = 2
assert abs(ml.keep_free(DAY.date()) - 500 * 1.03) < 1
state_db.set_strategy_holding("breakout", "CCC", 0)

# Each can spend only its own money.
b = fresh(20000, {}, given=3000)
assert ml.money_for(M500) == 17000 and ml.money_for(BRK) == 3000
r = ml.execute(t.view({"AAA": 50}, [("AAA", 50)]), None, now=DAY, st=BRK)
assert b.hold["AAA"] == 29 and state_db.get_strategy_holdings("breakout") == {"AAA": 29}, b.hold
assert ml.side_cash(BRK) < 100 and abs(ml.money_for(M500) - 17000) < 10
# Both own AAA: Momentum 500 buys and sells only its own shares.
ml.execute(t.view({"AAA": 20}, [("AAA", 20)]), None, now=DAY)
assert b.hold["AAA"] == 49 and ml.own_quantities(M500) == {"AAA": 20} and ml.own_quantities(BRK) == {"AAA": 29}
assert ml.booked_quantities(M500)["AAA"] == 20 and ml.booked_quantities(BRK)["AAA"] == 29
assert state_db.get_open_positions()["AAA"]["qty"] == 49
ml.execute(t.view({}, [], ours=["AAA"]), None, sell_others=True, now=DAY)
assert b.hold["AAA"] == 29 and ml.proposal(t.view({}, []), True)["rows"] == []      # "sell others" leaves Breakout's stock alone
ml.execute(t.view({}, [], ours=["AAA"]), None, now=DAY, st=BRK)
assert b.hold["AAA"] == 0 and not state_db.get_strategy_holdings("breakout") and not state_db.get_open_positions()
assert 2950 < ml.side_cash(BRK) < 3000      # charges only

# A split while both hold it: neither trades it by itself until the user confirms.
b = fresh(20000, {}, given=3000)
ml.execute(t.view({"AAA": 10}, [("AAA", 10)]), None, now=DAY, st=BRK)
ml.execute(t.view({"AAA": 20}, [("AAA", 20)]), None, now=DAY)
b.hold["AAA"] = 60
for s, have in ((M500, 50), (BRK, 10)):
    held = []
    pick = ml.auto_select(t.view({}, [], ours=["AAA"]), ml.booked_quantities(s), {("SELL", "AAA"): have}, held)
    assert pick([dict(action="SELL", symbol="AAA", qty=have, target=0)], ml.own_quantities(s)) == [] and held, s
lr.detect_corporate_actions()
lr.apply_corporate_action_adjustment(int(state_db.get_corporate_action_flags().iloc[0]["id"]))
assert ml.own_quantities(BRK) == {"AAA": 20} and ml.own_quantities(M500) == {"AAA": 40}

# New money: all to Momentum 500, or split as chosen. Breakout's own trades are not new money.
b = fresh(20000, {}, given=3000)
state = mp.load_state()
eve = lambda d: (dt.date(2027, 1, d + 1), dt.datetime(2027, 1, d, 16, 5))
ml.find_new_money(state, *eve(4))
b.cash += 10000
ml.find_new_money(state, *eve(5))
assert state["deposits"] == {"2027-01-06": 10000.0} and sum(state["breakout_deposits"].values()) == 3000
ml.execute(t.view({"AAA": 20}, [("AAA", 20)], nxt="2027-01-06"), None, now=dt.datetime(2027, 1, 6, 9, 25), st=BRK)
state_db.update_strategy_config({BRK.share: 20})
b.cash += 5000
ml.find_new_money(state, *eve(6))
assert abs(state["deposits"]["2027-01-07"] - 4000) < 5 and abs(state["breakout_deposits"]["2027-01-07"] - 1000) < 5, state
ml.set_enabled(False, BRK)
b.cash += 5000
ml.find_new_money(state, *eve(7))
assert abs(state["deposits"]["2027-01-08"] - 4000) < 5 and abs(state["breakout_deposits"]["2027-01-08"] - 1000) < 5      # off: its part waits
ml.set_enabled(True, BRK)

# Moving money: once, only free cash, in both directions, and the total never changes.
b = fresh(20000, {})
state = mp.load_state()
ml.plan_move(BRK, 15000)
assert ml.apply_moves(state, dt.date(2027, 1, 6), dt.datetime(2027, 1, 5, 11, 0)) == [] and "deposits" not in state     # not before the close
assert ml.apply_moves(state, *eve(5)) == [] and ml.apply_moves(state, *eve(5)) == []
assert state["deposits"] == {"2027-01-06": -15000.0} and state["breakout_deposits"] == {"2027-01-06": 15000.0} and not ml.planned_moves(state)
ml.plan_move(BRK, 9000, state)
assert "Only Rs.5,000" in ml.apply_moves(state, *eve(6))[0] and ml.side_cash(BRK, state) == 20000
ml.plan_move(M500, 12000, state)
ml.apply_moves(state, *eve(7))
assert ml.side_cash(BRK, state) == 8000 and abs(sum(state["deposits"].values()) + sum(state["breakout_deposits"].values())) < 1e-6

# The morning job for Breakout uses its own list, log and name.
b = fresh(20000, {}, given=5000)
ml.dt = t.types.SimpleNamespace(**{k: getattr(dt, k) for k in ("date", "time", "timedelta")}, datetime=t.FakeNow)
c = t.Clock(dt.datetime(2027, 1, 4, 9, 20))
c.on = []
t.NOW[0] = c.now
with open(BRK.path("view.json"), "w") as f:
    json.dump(t.view({"CCC": 1}, [("CCC", 1)], {"CCC": 1000.0}), f)
assert not ml.auto_on(BRK)
ml.auto_run(c.now, c.wait, BRK)
assert not b.sent
ml.set_auto(True, BRK)
t.said.clear()
out = ml.auto_run(c.now, c.wait, BRK)
assert out.startswith("1 of 1") and b.hold["CCC"] == 1 and t.said[0][0].startswith("Breakout: 1 of 1") and not ml.order_log(), (out, t.said)
assert state_db.get_open_positions()["CCC"]["qty"] == 1

# Old strategy hidden: its scan and gap check do nothing even when Momentum 500 is off.
state_db.update_strategy_config({"old_strategy_shown": False, "auto_execute_trades": True})
ml.set_enabled(False)
assert not ml.old_auto_on()
lr.nse_holidays.is_trading_day = lambda d: True
lr.main()
lr.main_gap_check()

# Phone alert wording.
a = dict(orders=[], next_open="2027-01-05", notes=[], new_money=0)
assert bp.alert(a, True) is None
assert "money added" in bp.alert({**a, "new_money": 5000.0}, True)[0]
title, text = bp.alert({**a, "orders": [dict(action="BUY", symbol="HAL", qty=2, price=5000.0, reason="Breakout, 2.0x volume")]}, True)
assert title == "Breakout: 1 order for Tue 05 Jan" and "run by themselves" in text
print("all breakout checks passed")
