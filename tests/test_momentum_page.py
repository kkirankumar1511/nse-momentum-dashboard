"""Wording and date checks for the Momentum 500 page. Run: python tests/test_momentum_page.py"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import momentum_page as p
import momentum_paper as mp

assert [p.rupees(x) for x in (0, 999, 1000, 165170, 12345678, -4517)] == \
    ["₹0", "₹999", "₹1,000", "₹1,65,170", "₹1,23,45,678", "−₹4,517"]
assert p.rupees(500, True) == "+₹500"
assert mp.week_check(dt.date(2027, 1, 1)) == dt.date(2027, 1, 1)    # Friday
assert mp.week_check(dt.date(2027, 1, 4)) == dt.date(2027, 1, 8)
base = dict(waiting_money=0.0, next_month_check="2027-01-29", orders=[], next_open="2027-01-01", next_check="2027-01-01",
            next_check_trade="2027-01-04", in_cash=True, market_score=0.0)
t = p.next_step(base)[1]
assert "Stay in cash" in t and "starts on Mon 4 Jan" in t, t
sell, buy = dict(action="SELL"), dict(action="BUY")
assert "Sell first" not in p.next_step({**base, "orders": [sell]})[1]
assert "1 to sell and 2 to buy. Sell first" in p.next_step({**base, "orders": [sell, buy, buy]})[1]
assert "Keep holding" in p.next_step({**base, "in_cash": False, "market_score": 1.0})[1]
assert "₹13,500 of new money waits for the monthly buying after the close on Fri 29 Jan" in p.next_step(
    {**base, "in_cash": False, "waiting_money": 13500.0})[1]
assert "only counts at the week" in p.next_step({**base, "market_score": .7})[1]
assert p.latest_close(dt.datetime(2026, 12, 31, 15, 0)) == dt.date(2026, 12, 30)
assert p.latest_close(dt.datetime(2026, 12, 31, 16, 0)) == dt.date(2026, 12, 31)
assert p.load("no-such-file.json") is None
# Fixed holidays are closed even when NSE has not published the year; the list is asked for again.
import json
import tempfile
import nse_holidays as nh
nh.CACHE_PATH = os.path.join(tempfile.mkdtemp(), "h.json")
this = dt.date.today().year
json.dump({"dates": [f"{this - 1}-03-03"]}, open(nh.CACHE_PATH, "w"))
os.utime(nh.CACHE_PATH, (dt.datetime.now().timestamp() - 86400,) * 2)
nh.fetch_holidays_live = lambda: [f"{this}-03-04"]
assert nh.get_holidays(verbose=False) == {f"{this - 1}-03-03", f"{this}-03-04"}
nh.fetch_holidays_live = lambda: 1 / 0       # now fresh: must not ask again
assert f"{this}-03-04" in nh.get_holidays(verbose=False)
assert not nh.is_trading_day(dt.date(2027, 1, 26)) and nh.is_trading_day(dt.date(2027, 1, 27))
assert mp.next_trading_day(dt.date(2027, 1, 25)) == dt.date(2027, 1, 27)
print("all momentum_page checks passed")
