"""Real-order logic against a fake broker and a throwaway database.
Run: python tests/test_momentum_live.py"""
import datetime as dt
import os
import sys
import tempfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import state_db

TMP = tempfile.mkdtemp()
state_db.DB_PATH = os.path.join(TMP, "state.db")
import config
import kite_client
import live_rebalance as lr
import momentum_live as ml
import momentum_paper as mp

assert state_db.get_conn().execute("PRAGMA database_list").fetchone()[2].startswith(os.path.realpath(TMP)[:3])
mp.DIR = TMP
config.STRATEGY.update(cash_sweep_enabled=True, cash_sweep_symbol="LIQUIDCASE", intraday_live_enabled=False,
                       dp_charge_per_scrip=15.34)
lr.CASH_WAIT_TIMEOUT_S = 0.1
lr.CASH_WAIT_POLL_S = 0.01


class Broker:
    def __init__(self, cash, hold, px, gtts=(), reject=()):
        self.cash, self.hold, self.px, self.gtt, self.reject = cash, dict(hold), px, set(gtts), set(reject)
        self.sent, self.book, self.stuck = [], [], set()

    def order(self, s, q, side, **_):
        if s in self.reject:
            raise Exception("Insufficient funds")
        self.sent.append((side, s, q))
        oid = str(len(self.sent))
        st = "OPEN" if s in self.stuck else "COMPLETE"
        if st == "COMPLETE":
            sign = 1 if side == "BUY" else -1
            assert sign > 0 or self.hold.get(s, 0) >= q, ("oversold", s)
            self.hold[s] = self.hold.get(s, 0) + sign * q
            self.cash -= sign * q * self.px[s]
            assert self.cash > -1, ("overspent", s, self.cash)
        self.book.append(dict(order_id=oid, tradingsymbol=s, product="CNC", status=st, transaction_type=side,
                              average_price=self.px[s], filled_quantity=q if st == "COMPLETE" else 0))
        return oid

    def install(self):
        k = kite_client
        k.place_order = self.order
        k.get_holdings = lambda: pd.DataFrame([dict(tradingsymbol=s, quantity=q - (q // 2), t1_quantity=q // 2, average_price=1.0,
                                                    last_price=self.px[s]) for s, q in self.hold.items()])
        k.get_positions = lambda: pd.DataFrame()
        k.get_orders = lambda: pd.DataFrame(self.book)
        k.get_margins = lambda: {"equity": {"available": {"live_balance": self.cash}}}
        k.get_ltp = lambda ss: {s: self.px[s] for s in ss}
        ml.prices = lambda ss: {s: self.px[s] for s in ss if s in self.px}
        k.order_status = lambda oid: self.book[int(oid) - 1]["status"]
        k.get_active_gtts = lambda: pd.DataFrame([dict(id=i, status="active", condition=dict(tradingsymbol=s))
                                                  for i, s in enumerate(sorted(self.gtt))])
        k.delete_gtt = lambda i: self.gtt.discard(sorted(self.gtt)[i])
        return self


DAY = dt.datetime(2027, 1, 4, 9, 20)


def view(targets, orders=(), px=None, ours=(), nxt="2027-01-04"):
    return dict(targets=targets, ours=list(ours), holdings=[], next_open=nxt, stops={s: 1.0 for s in targets},
                orders=[dict(action="BUY", symbol=s, qty=q, price=(px or {}).get(s, 100.0), reason="New pick") for s, q in orders])


def go(v, others=False):
    return ml.execute(v, ml.proposal(v, others)["rows"], others, now=DAY)


PX = {"AAA": 100.0, "BBB": 50.0, "OLD": 200.0, "LIQUIDCASE": 100.0, "CCC": 1000.0}

# 1. Switches and times.
b = Broker(20000, {}, PX).install()
v = view({"AAA": 10}, [("AAA", 10)])
assert any("switched off" in x for x in ml.blockers(v, DAY))
try:
    go(v)
    raise SystemExit("placed orders while switched off")
except RuntimeError:
    assert not b.sent
state_db.update_strategy_config({"auto_execute_trades": True})
try:
    ml.set_enabled(True)
    raise SystemExit("allowed next to the old strategy")
except ValueError:
    pass
state_db.update_strategy_config({"auto_execute_trades": False})
ml.set_enabled(True)
assert ml.blockers(v, DAY) == []
for t in (DAY.replace(hour=9, minute=14), DAY.replace(hour=15, minute=21), DAY.replace(day=5), DAY.replace(day=1)):
    assert ml.blockers(v, t), t

# 2. Buys, then a second click does nothing. Leftover cash goes to the cash fund.
go(v)
assert b.sent[0] == ("BUY", "AAA", 10) and b.hold["AAA"] == 10 and b.hold["LIQUIDCASE"] == 180, (b.sent, b.hold)
n = len(b.sent)
assert ml.proposal(v)["rows"] == []
go(v)
assert [x for x in b.sent[n:] if x[1] != "LIQUIDCASE"] == []
assert state_db.get_open_positions()["AAA"]["qty"] == 10

# 3. Month end: part sale of AAA, new BBB paid for by releasing the cash fund.
v3 = view({"AAA": 4, "BBB": 200}, [("BBB", 200)], {"BBB": 50.0}, ours=["AAA"])
go(v3)
assert b.hold["AAA"] == 4 and b.hold["BBB"] == 200, b.hold
con = state_db.get_conn()
assert [tuple(r) for r in con.execute("SELECT qty, status FROM trades WHERE symbol='AAA' ORDER BY qty")] == [(4, "open"), (6, "closed")]
assert state_db.get_open_positions()["AAA"]["qty"] == 4

# 4. Old strategy's stocks: only sold when asked, and their stop order goes first.
b = Broker(1000, {"OLD": 3, "AAA": 4, "BBB": 200}, PX, gtts=["OLD", "AAA"]).install()
p = ml.proposal(v3)
assert p["others"] == {"OLD": 3} and p["rows"] == [] and p["old_stops"] == ["AAA"]
go(v3)
assert b.hold["OLD"] == 3 and b.gtt == {"OLD"}, (b.hold, b.gtt)
go(v3, others=True)
assert b.hold["OLD"] == 0 and not b.gtt and b.hold["AAA"] == 4

# 5. Too little cash: biggest buy first, cut to fit, never overspent.
b = Broker(5600, {}, PX).install()
v5 = view({"CCC": 5, "AAA": 20}, [("CCC", 5), ("AAA", 20)], {"CCC": 1000.0})
rows = ml.proposal(v5)["rows"]
assert [(r["symbol"], r["qty"]) for r in rows] == [("CCC", 5), ("AAA", 5)] and "Only enough cash" in rows[1]["note"], rows
go(v5)
assert b.hold["CCC"] == 5 and b.cash >= 0

# 6. A price 20% away from the plan is not traded.
b = Broker(50000, {}, {**PX, "AAA": 50.0}).install()
r = ml.proposal(v)["rows"][0]
assert r["qty"] == 0 and "split" in r["note"]

# 7. Rejected and unfinished orders are reported, not booked; open orders block a repeat.
for s in list(state_db.get_open_positions()):
    state_db.close_position(s, 1.0)
b = Broker(50000, {}, PX, reject=["AAA"]).install()
b.stuck = {"BBB"}
v7 = view({"AAA": 10, "BBB": 10}, [("AAA", 10), ("BBB", 10)], {"BBB": 50.0})
wait, lr._fetch_order_fills = lr._fetch_order_fills, lambda ids, wait_s=0: {
    o["order_id"]: dict(status=o["status"], avg_price=o["average_price"], filled_qty=o["filled_quantity"]) for o in b.book}
log = {e["symbol"]: e["status"] for e in go(v7)}
assert log == {"AAA": "FAILED", "BBB": "OPEN"}, log
assert not state_db.get_open_positions()
try:
    go(v7)
    raise SystemExit("ordered again on top of an open order")
except RuntimeError as e:
    assert "still open" in str(e)

# 8. The account changed after the user looked: stop, place nothing.
b = Broker(50000, {}, PX).install()
seen = ml.proposal(v)["rows"]
try:
    ml.execute(view({"AAA": 20}, [("AAA", 20)]), seen, now=DAY)
    raise SystemExit("bought more than was approved")
except RuntimeError as e:
    assert "changed" in str(e) and not b.sent

# 9. A failed sale must not fund a buy.
b = Broker(0, {"AAA": 10}, PX, reject=["AAA"]).install()
v9 = view({"BBB": 10}, [("BBB", 10)], {"BBB": 50.0}, ours=["AAA"])
assert {e["symbol"]: e["status"] for e in go(v9)} == {"AAA": "FAILED", "BBB": "SKIPPED"} and not b.sent

# 10. The old strategy's scheduled jobs stand down.
lr.nse_holidays.is_trading_day = lambda d: True
lr.propose_rebalance = lr.check_gap_down_stops = lambda *a, **k: 1 / 0
state_db.post_due_recurring_charges = lambda: []
lr.main()
lr.main_gap_check()

# 11. Monthly amount: a change leaves earlier months alone.
start = dt.date(2026, 12, 31)
mp.save_state(dict(start=start, sip=20000.0))
mp.set_sip(5000, dt.date(2027, 3, 10))
mp.set_sip(7000, dt.date(2027, 3, 10))
s = mp.sip_plan(mp.load_state())
assert [s.asof(pd.Timestamp(d)) for d in ("2027-01-01", "2027-03-10", "2027-03-11")] == [20000, 20000, 7000]

# 12. Phone alert wording.
base = dict(orders=[], next_open="2027-01-04", data_to="2027-01-01", in_cash=True, instalment_due=False, instalment=0,
            market_score=0.0, markets=[dict(name="NIFTY NEXT 50", gap_pct=-.2)])
assert "weekly market check" in mp.alert(base)[0] and "Stay in cash" in mp.alert(base)[1]
assert mp.alert({**base, "data_to": "2027-01-05"}) is None
assert "Rs.20,000" in mp.alert({**base, "data_to": "2027-01-05", "instalment_due": True, "instalment": 20000.0})[1]
assert "1 order for" in mp.alert({**base, "orders": [dict(action="BUY", symbol="A", qty=1, price=5.0, reason="x")]})[0]
print("all momentum_live checks passed")
