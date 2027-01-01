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
mp.DIR = ml.bp.DIR = TMP + "/a"
ml.bp.DIR = TMP + "/b"
os.makedirs(mp.DIR), os.makedirs(ml.bp.DIR)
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
        k.get_holdings = lambda: pd.DataFrame([dict(tradingsymbol=s, quantity=q, t1_quantity=q // 2, average_price=1.0,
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
    return dict(targets=targets, ours=list(ours), notes=[], base=1e6, value=1e6, prices={**PX, **(px or {})}, holdings=[], next_open=nxt, stops={s: 1.0 for s in targets},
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
state_db.update_strategy_config({"auto_execute_trades": True, "old_strategy_shown": True})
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
is_open, lr.nse_holidays.is_trading_day = lr.nse_holidays.is_trading_day, lambda d: True
lr.propose_rebalance = lr.check_gap_down_stops = lambda *a, **k: 1 / 0
state_db.post_due_recurring_charges = lambda: []
lr.main()
lr.main_gap_check()
lr.nse_holidays.is_trading_day = is_open

# 11. Phone alert wording.
base = dict(orders=[], next_open="2027-01-04", data_to="2027-01-01", in_cash=True, new_money=0.0, waiting_money=0.0,
            next_month_check="2027-01-29", market_score=0.0, markets=[dict(name="NIFTY NEXT 50", gap_pct=-.2)])
assert "weekly market check" in mp.alert(base)[0] and "Stay in cash" in mp.alert(base)[1]
quiet = {**base, "data_to": "2027-01-05"}
assert mp.alert(quiet) is None
t = mp.alert({**quiet, "new_money": 13500.0})
assert "new money found" in t[0] and "Rs.13,500" in t[1] and "market check passes" in t[1], t
assert "29 Jan" in mp.alert({**quiet, "new_money": 13500.0, "waiting_money": 13500.0, "in_cash": False})[1]
assert "by 3:30 pm on Fri 29 Jan" in mp.alert({**quiet, "next_open": "2027-01-29"})[1]
assert "1 order for" in mp.alert({**base, "orders": [dict(action="BUY", symbol="A", qty=1, price=5.0, reason="x")]})[0]
assert [mp.month_check(dt.date(2027, m, 4)) for m in (1, 2)] == [dt.date(2027, 1, 29), dt.date(2027, 2, 26)]


def clean():
    """Empty log, no positions, no ledger."""
    mp.DIR = tempfile.mkdtemp()
    for x in list(state_db.get_open_positions()):
        state_db.close_position(x, 1.0)
    c = state_db.get_conn()
    c.execute("DELETE FROM cash_flows")
    c.commit()
    c.close()


# 12. New money: any amount, any day; trades, charges and late sale money are not new money.
lr._fetch_order_fills = wait
clean()
b = Broker(20000, {}, PX).install()
state = {}
eve = lambda d: dt.datetime(2027, 1, d, 16, 5)
look = lambda d: ml.find_new_money(state, mp.next_trading_day(dt.date(2027, 1, d)), eve(d))
assert look(4) is None and "deposits" not in state
b.cash += 13500
assert ml.find_new_money(state, dt.date(2027, 1, 6), dt.datetime(2027, 1, 5, 11, 0)) is None and "deposits" not in state
look(5)
assert state["deposits"] == {"2027-01-06": 13500.0}, state
look(5)     # a second update the same evening adds nothing
assert state["deposits"] == {"2027-01-06": 13500.0}
assert [a for _, a in state_db.get_capital_flows()] == [13500.0]
ml.execute(view({"AAA": 100}, [("AAA", 100)], nxt="2027-01-06"), None, now=dt.datetime(2027, 1, 6, 9, 20))
assert b.hold["AAA"] == 100
b.cash -= 15    # charges
look(6)
assert len(state["deposits"]) == 1
b.cash += 2500  # added on the same day as a sale
ml.execute(view({"AAA": 40}, [], ours=["AAA"], nxt="2027-01-07"), None, now=dt.datetime(2027, 1, 7, 9, 20))
look(7)
assert abs(state["deposits"]["2027-01-08"] - 2500) < 30, state["deposits"]
b.cash -= 4000   # sale money arriving late: gone for one evening, then back
assert "less cash" in look(8) and "less cash" in look(8)
b.cash += 4000
assert look(11) is None and len(state["deposits"]) == 2
b.cash -= 4000   # really taken out
assert look(12) and look(13) and look(14) is None and abs(state["deposits"]["2027-01-15"] + 4000) < 30, state["deposits"]
b.hold["AAA"] = 0   # sold by hand
b.cash += 4000
assert "fewer shares" in look(15) and len(state["deposits"]) == 3
b.hold["AAA"] = 40
b.cash += 6000
state_db.record_cash_flow("2027-01-18", 10000.0, "typed by hand")
look(18)
assert sum(abs(a - 10000) < 60 for _, a in state_db.get_capital_flows()) == 1, state_db.get_capital_flows()
ml.set_enabled(False)
b.cash += 9000
assert look(19) is None and len(state["deposits"]) == 4
ml.set_enabled(True)

# 13. The morning job.
said = []
mp.push = lambda t, x: said.append((t, x))


class Clock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t

    def wait(self, s):
        self.t += dt.timedelta(seconds=s)
        for f in list(self.on):
            if self.t.time() >= f[0]:
                self.on.remove(f)
                f[1]()

    on = []


logged_in = [True]


class Kite:
    def profile(self):
        if not logged_in[0]:
            raise Exception("TokenException")


kite_client.get_kite = lambda: Kite()
ml.FILL_WAIT = 0


real_dt = ml.dt.datetime
class FakeNow(real_dt):   # the log's own time stamps follow the fake day
    @classmethod
    def now(cls, tz=None):
        return NOW[0]()
NOW = [lambda: DAY]
import types
ml.dt = types.SimpleNamespace(**{k: getattr(dt, k) for k in ("date", "time", "timedelta")}, datetime=FakeNow)


def run(v, day=4, at=(9, 17), on=()):
    said.clear()
    mp.save_view(v)
    c = Clock(dt.datetime(2027, 1, day, *at))
    c.on = list(on)
    NOW[0] = c.now
    return ml.auto_run(c.now, c.wait), c


clean()
b = Broker(20000, {}, PX).install()
v = view({"AAA": 10, "CCC": 5}, [("AAA", 10), ("CCC", 5)], {"CCC": 1000.0})
assert not ml.auto_on()
run(v)
assert not b.sent                                   # off: nothing happens
ml.set_auto(True)
out, _ = run(v)
assert out.startswith("2 of 2") and b.hold["AAA"] == 10 and b.hold["CCC"] == 5 and "2 of 2" in said[0][0], (out, said)
n = len(b.sent)
run(v, at=(9, 40))
assert not [x for x in b.sent[n:] if x[1] != "LIQUIDCASE"] and not said     # again: nothing twice, no alert

# Login only at 11: one reminder, then the orders.
clean()
b = Broker(20000, {}, PX).install()
logged_in[0] = False
out, c = run(v, on=[(dt.time(11, 0), lambda: logged_in.__setitem__(0, True))])
assert [t for t, _ in said][0].endswith("login needed") and len(said) == 2 and b.hold["AAA"] == 10 and c.t.hour == 11, said

# No login all day: reported, nothing sent, caught up the next day although the plan lists no orders then.
clean()
b = Broker(20000, {}, PX).install()
logged_in[0] = False
out, _ = run(v)
assert out == "2 orders missed" and "NOT placed" in said[-1][0] and not b.sent
logged_in[0] = True
run(view({"AAA": 10, "CCC": 5}, [], nxt="2027-01-05"), day=5)
assert b.hold["AAA"] == 10 and b.hold["CCC"] == 5, b.hold

# A split (shares doubled) and a sale by hand set off no order; told once only.
b.hold["AAA"], b.hold["CCC"] = 20, 2
n = len(b.sent)
held = view({"AAA": 10, "CCC": 5}, [], nxt="2027-01-06")
run(held, day=6)
assert not [x for x in b.sent[n:] if x[1] != "LIQUIDCASE"] and len(said) == 1 and "AAA" in said[0][1] and "CCC" in said[0][1], said
run({**held, "next_open": "2027-01-07"}, day=7)
assert not said

# An unknown old stock is never touched.
clean()
b = Broker(5000, {"OLD": 3}, PX).install()
run(view({"AAA": 10}, [("AAA", 10)]))
assert b.hold["OLD"] == 3 and b.hold["AAA"] == 10

# An order that fills late is booked once; a buy far above the usual size is held back.
clean()
b = Broker(20000, {}, PX).install()
b.stuck = {"AAA"}


def fill():
    b.book[0].update(status="COMPLETE", filled_quantity=10)
    b.hold["AAA"] = 10


run(view({"AAA": 10}, [("AAA", 10)]), on=[(dt.time(9, 20), fill)])
assert state_db.get_open_positions()["AAA"]["qty"] == 10 and "1 of 1" in said[0][0], said
assert sum(x[1] == "AAA" for x in b.sent) == 1
clean()
b = Broker(20000, {}, PX).install()
run({**view({"CCC": 5}, [("CCC", 5)], {"CCC": 1000.0}), "base": 20000.0})
assert not any(x[1] == "CCC" for x in b.sent) and "15%" in said[0][1], said

# Sold at a stop; the whole holding goes, and a failed sale is tried again the next day.
clean()
b = Broker(20000, {}, PX).install()
run(view({"AAA": 10}, [("AAA", 10)]))
b.reject = {"AAA"}
sell = view({}, [], ours=["AAA"], nxt="2027-01-05")
sell["orders"] = [dict(action="SELL", symbol="AAA", qty=10, price=100.0, reason="Trailing stop hit")]
run(sell, day=5)
assert "0 of 1" in said[0][0] and "NOT DONE" in said[0][1], said
b.reject = set()
run({**view({}, [], ours=["AAA"], nxt="2027-01-06")}, day=6)
assert b.hold["AAA"] == 0 and "AAA" not in state_db.get_open_positions()

# Day before the weekly check's buys: spare cash stays free. Midweek it is parked.
assert ml.buying_may_follow(dt.date(2027, 1, 8)) and not ml.buying_may_follow(dt.date(2027, 1, 6))
assert ml.buying_may_follow(dt.date(2027, 3, 31))

# 20. What the cash fund earns is profit, not new money, and goes to the strategies whose cash was in it.
clean()
state_db.get_conn().execute("DELETE FROM cash_sweep_log").connection.commit()
px = dict(PX)
b = Broker(20000, {}, px).install()
ml.set_enabled(True)
state = {"capital": 15000.0, "breakout_deposits": {"2027-01-04": 2000.0}, "value_deposits": {"2027-01-04": 3000.0}}
mp.save_state(state)
flows0 = len(state_db.get_capital_flows())
look = lambda d: ml.find_new_money(state, mp.next_trading_day(dt.date(2027, 1, d)), eve(d))
look(4)
ml.park_cash(dt.datetime(2027, 1, 5, 9, 20))
assert b.hold["LIQUIDCASE"] == 190
look(5)
assert "fund_gain" not in state and "deposits" not in state      # bought at today's price: nothing earned yet
px["LIQUIDCASE"] = 101.0
look(6)
look(6)     # a second update the same evening adds nothing
assert state["fund_gain"] == {"breakout": {"2027-01-07": 19.0}, "value": {"2027-01-07": 28.5}, "momentum500": {"2027-01-07": 142.5}}, state
assert state["deposits"] == {"2027-01-07": 142.5} and ml.side_cash(ml.BRK, state) == 2019 and ml.side_cash(ml.VAL, state) == 3028.5
assert len(state_db.get_capital_flows()) == flows0
# Units sold during the day count at their sale price; new money on the same day is still found in full.
px["LIQUIDCASE"] = 101.5
q = b.hold["LIQUIDCASE"]
lr.ensure_cash_for_buys(11000)
sold = q - b.hold["LIQUIDCASE"]
assert sold > 0
b.cash += 5000
px["LIQUIDCASE"] = 102.0
look(7)
got = sum(g["2027-01-08"] for g in state["fund_gain"].values())
assert abs(got - (sold * .5 + (q - sold) * 1.0)) < .02, got
assert abs(sum(state[s.deposits].get("2027-01-08", 0) for s in ml.ALL) - got - 5000) < .02 and len(state_db.get_capital_flows()) == flows0 + 1
# Many small gains never add up to new money. A loss is shared too.
for d, p in zip((8, 11, 12, 13, 14, 15), (102.9, 103.8, 104.7, 105.6, 106.5, 105.5)):
    px["LIQUIDCASE"] = p
    look(d)
assert len(state_db.get_capital_flows()) == flows0 + 1 and sum(g["2027-01-18"] for g in state["fund_gain"].values()) < 0
# Units bought by hand are not a gain; a split or a wrong price is not one either.
b.hold["LIQUIDCASE"] += 10
b.cash -= 1055
before = str(state["fund_gain"])
look(18)
assert str(state["fund_gain"]) == before
assert ml.fund_gain(None, {}) == 0
assert ml.fund_gain(dict(qty=100, worth=10000.0, log=0, cash={}), dict(qty=100, worth=5000.0, log=0)) == 0
# State files saved before this existed: the first evening only takes a note.
del state["money"]["fund"]
px["LIQUIDCASE"] = 105.6
look(19)
assert str(state["fund_gain"]) == before and state["money"]["fund"]["qty"] == b.hold["LIQUIDCASE"]
# On the pages it is profit: not in the money put in, the additions or the new money.
import investments_page
s20 = {"fund_gain": {"momentum500": {"2027-01-05": 30.0, "2027-01-07": 20.0}}}
v = dict(data_to="2027-01-06", next_open="2027-01-07", value=15030.0, base=20050.0, paid=15030.0, benchmark=None, new_money=5020.0, waiting_money=5050.0,
         curve=[dict(date="2027-01-04", paid=15000.0, benchmark=None), dict(date="2027-01-06", paid=15030.0, benchmark=None)],
         deposits=[dict(date="2027-01-07", amount=5020.0), dict(date="2027-01-05", amount=30.0)])
mp.gain_is_profit(v, s20, "momentum500")
assert v["paid"] == 15000 and [c["paid"] for c in v["curve"]] == [15000, 15000] and v["new_money"] == 5000 and v["fund_gain"] == 50
assert v["deposits"] == [dict(date="2027-01-07", amount=5000.0)] and v["waiting_money"] == 5000
r = investments_page.summary([("Momentum 500", v)], [], [])[0]
assert r["money_put_in"] == 20000 and r["worth_now"] == 20050, r
print("all momentum_live checks passed")
