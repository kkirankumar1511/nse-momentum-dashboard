"""Hand-checkable cases for momentum_portfolio. Run: python tests/test_momentum_portfolio.py"""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import momentum_portfolio as mp

D = pd.bdate_range("2019-01-01", "2021-12-31")


def market(growth, seed=0, members=None):
    """Prices with a set daily growth and a little noise; all liquid."""
    rng = np.random.default_rng(seed)
    c = pd.DataFrame({s: 100 * np.cumprod(1 + g + rng.normal(0, .002, len(D))) for s, g in growth.items()}, index=D)
    v = pd.DataFrame(1e8, index=D, columns=c.columns)
    return mp.Market(c, c * 1.001, c * .999, v, members or {"2018-01-01": list(growth)}, c.mean(axis=1))


G = {"A": .002, "B": .0015, "C": .001, "D": .0005, "E": .0002, "F": -.001}
mk = market(G)

# 1. Two positions, no costs: must equal buy and hold of A and B, half each.
e, t, s = mp.simulate(mk, "2020-06-01", "2021-12-31", positions=2, cost=0.0, drift=9.0)
buy = pd.Timestamp("2020-06-30")
want = (mk.C.loc[D[-1], ["A", "B"]] / mk.C.loc[buy, ["A", "B"]]).mean()
assert abs(e.iloc[-1] - want) < 1e-9 and not t, (e.iloc[-1], want)

# 2. Costs: one buy of the full portfolio costs about 0.2%.
e2, _, _ = mp.simulate(mk, "2020-06-01", "2021-12-31", positions=2, cost=0.002, drift=9.0)
assert 0.9970 < e2.iloc[-1] / e.iloc[-1] < 0.9985, e2.iloc[-1] / e.iloc[-1]

# 3. Membership: A leaves the index in 2021 and must be sold for C.
mk3 = market(G, members={"2018-01-01": list(G), "2021-01-01": ["B", "C", "D", "E", "F"]})
_, t3, _ = mp.simulate(mk3, "2020-06-01", "2021-12-31", positions=2, cost=0.0, keep=1.0)
assert [x[0] for x in t3] == ["A"] and t3[0][2] == pd.Timestamp("2021-01-29"), t3

# 4. No look-ahead: changing every price after a day cannot change the equity up to it.
cut = pd.Timestamp("2021-03-31")
c = mk.C.copy()
c.loc[c.index > cut] *= np.linspace(1, 3, len(c.columns))
mk4 = mp.Market(c, c * 1.001, c * .999, pd.DataFrame(1e8, index=D, columns=c.columns), mk.members, c.mean(axis=1))
e4, _, _ = mp.simulate(mk4, "2020-06-01", "2021-12-31", positions=3)
e5, _, _ = mp.simulate(mk, "2020-06-01", "2021-12-31", positions=3)
assert np.allclose(e4.loc[:cut], e5.loc[:cut])

# 5. Weak market: flat while weak, back in afterwards.
weak = pd.Series(False, index=D)
weak.loc["2021-02-01":"2021-04-30"] = True
e6, t6, _ = mp.simulate(mk, "2020-06-01", "2021-12-31", weak=weak, weak_exit=True, positions=2)
f = e6.loc["2021-02-08":"2021-04-30"]
assert f.max() == f.min() and {x[4] for x in t6} == {"weak market"} and e6.iloc[-1] > e6.loc["2021-05-14"]

# 6. Weights: capped, sum to the filled share, cheaper-risk stock gets more.
mk.mcap = pd.DataFrame({s: 10.0 ** i for i, s in enumerate(G)}, index=D)
sc = pd.Series(1.0, index=list(G))
for w in ("equal", "mcap", "invvol"):
    x = mk.weights(D[-1], list(G), sc, {**mp.DEFAULTS, "positions": 6, "weights": w})
    assert abs(x.sum() - 1) < 1e-9 and x.max() <= 2 / 6 + 1e-9, (w, x)
x = mk.weights(D[-1], ["A", "B", "C"], sc, {**mp.DEFAULTS, "positions": 6})
assert abs(x.sum() - .5) < 1e-9

# 7. A stock whose prices stop is sold at its last price.
c7 = mk.C.copy()
c7.loc["2021-06-01":, "A"] = np.nan
mk7 = mp.Market(c7, c7, c7, pd.DataFrame(1e8, index=D, columns=c7.columns), mk.members, c7.mean(axis=1))
_, t7, _ = mp.simulate(mk7, "2020-06-01", "2021-12-31", positions=2, cost=0.0)
assert t7[0][0] == "A" and t7[0][4] == "no more prices", t7

# 8. Sector score: strongest sector 100, weakest 0, unknown 50; the cap and filter hold.
g8 = {f"{k}{i}": base - i * 1e-5 for k, base in (("X", .002), ("Y", .0012), ("Z", .0006)) for i in range(6)}
m8 = market({**g8, "Q": .0011})
m8.sector = {s: s[0] for s in g8}
sc8 = m8.sector_scores(pd.Series({**g8, "Q": .0011}))
assert sc8["X0"] == 100 and sc8["Y3"] == 50 and sc8["Z1"] == 0 and sc8["Q"] == 50, sc8
_, t8, _ = mp.simulate(m8, "2020-06-01", "2021-12-31", positions=5, cost=0.0, sector_cap=2, weak_exit=True,
                       weak=pd.Series(D >= "2021-12-20", index=D))
held = [x[0] for x in t8 if x[4] == "weak market"]  # what was held together at the end
assert max(sum(h[0] == k for h in held) for k in "XYZ") == 2 and len(held) == 5, held
r8 = m8.ranked(D[-1], {**mp.DEFAULTS, "sector_min": 75})
assert set(r8.index) == {s for s in g8 if s[0] == "X"}, r8

# 9. High filters block new buys only: F always falls and A stands 20% below an old peak.
c9 = mk.C.copy()
c9.loc[:"2019-06-28", "A"] *= 4.0
m9 = mp.Market(c9, c9, c9, pd.DataFrame(1e8, index=D, columns=c9.columns), mk.members, c9.mean(axis=1))
day = pd.Timestamp("2020-12-31")
assert m9.hi52.at[day, "A"] > .95 > .9 > m9.ath.at[day, "A"], (m9.hi52.at[day, "A"], m9.ath.at[day, "A"])
for rule, has_a in ((dict(hi52_buy=.9), True), (dict(ath_buy=.9), False)):
    _, t9, _ = mp.simulate(m9, "2020-12-01", "2021-03-31", positions=2, cost=0.0, weak_exit=True,
                           weak=pd.Series(D >= "2021-03-22", index=D), **rule)
    assert ("A" in [x[0] for x in t9]) == has_a and len(t9) == 2, (rule, t9)

# 10. Exposure: 0/1 must equal the weak-market rule; 0.5 holds about half in cash.
ea, ta, _ = mp.simulate(mk, "2020-06-01", "2021-12-31", weak=weak, weak_exit=True, positions=2)
eb, tb, _ = mp.simulate(mk, "2020-06-01", "2021-12-31", exposure=1.0 - weak.astype(float), positions=2)
assert np.allclose(ea, eb) and ta == tb
half = pd.Series(1.0, index=D)
half.loc["2021-02-01":] = 0.5
full, _, _ = mp.simulate(mk, "2020-06-01", "2021-12-31", positions=2, cost=0.0)
part, _, _ = mp.simulate(mk, "2020-06-01", "2021-12-31", positions=2, cost=0.0, exposure=half)
gain = lambda e: e.loc["2021-02-25"] / e.loc["2021-02-05"] - 1
assert abs(gain(part) / gain(full) - .5) < .02, gain(part) / gain(full)

# 11. Instalments: money added is not return, and all of it is accounted for.
_, _, s0 = mp.simulate(mk, "2020-06-01", "2021-12-31", positions=2, cost=0.0)
es, _, ss = mp.simulate(mk, "2020-06-01", "2021-12-31", positions=2, cost=0.0, sip=0.5, sip_topup=True)
assert len(ss["flows"]) == 19 and set(ss["flows"].values()) == {0.5}, ss["flows"]
held = sum(h["qty"] * mk.C.at[D[-1], x] for x, h in ss["holdings"].items())
spent = sum(x["qty"] * x["price"] for x in ss["fills"])
assert abs(ss["worth"].iloc[-1] - held - ss["cash"]) < 1e-9 and abs(1 + 19 * .5 - spent - ss["cash"]) < 1e-9
assert ss["cash"] < 0.01 * ss["worth"].iloc[-1] and abs(ss["cagr"] - s0["cagr"]) < 1.5, (ss["cagr"], s0["cagr"])

# 12. Deposits of any size on any date: all counted once, a weekend one on the next trading day.
dep = pd.Series({pd.Timestamp("2020-06-20"): 0.3, pd.Timestamp("2020-09-15"): 1.1, pd.Timestamp("2021-03-10"): -0.2})
ed, _, sd = mp.simulate(mk, "2020-06-01", "2021-12-31", positions=2, cost=0.0, deposits=dep, sip_topup=True)
assert {str(k.date()): round(x, 9) for k, x in sd["flows"].items()} == {"2020-06-22": .3, "2020-09-15": 1.1, "2021-03-10": -.2}, sd["flows"]
spent = sum(x["qty"] * x["price"] for x in sd["fills"])
assert abs(1 + 1.2 - spent - sd["cash"]) < 1e-9 and abs(sd["cagr"] - s0["cagr"]) < 3, (sd["cagr"], s0["cagr"])
bought = {f["date"] for f in sd["fills"] if f["date"] > pd.Timestamp("2020-09-01")}
assert pd.Timestamp("2020-09-15") not in bought   # waits for the monthly selection
as_dep = pd.Series(ss["flows"])     # the same money on the same days gives the same trades as the tested monthly amount
twin = mp.simulate(mk, "2020-06-01", "2021-12-31", positions=2, cost=0.0, deposits=as_dep, sip_topup=True)[2]
assert twin["fills"] == ss["fills"] and twin["cash"] == ss["cash"]
same = mp.simulate(mk, "2020-06-01", "2021-12-31", positions=2, cost=0.0, deposits=None)[0]
assert np.allclose(same, mp.simulate(mk, "2020-06-01", "2021-12-31", positions=2, cost=0.0)[0])

print("all momentum_portfolio checks passed")
