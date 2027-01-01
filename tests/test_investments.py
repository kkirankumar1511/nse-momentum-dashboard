"""All investments page and the reader of Groww's holdings files. Run: python tests/test_investments.py"""
import datetime as dt
import io
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import openpyxl

import groww
import investments_page as ip

groww.PATH = os.path.join(tempfile.mkdtemp(), "g", "groww.json")


def book(rows):
    w = openpyxl.Workbook()
    for r in rows:
        w.active.append(r)
    b = io.BytesIO()
    w.save(b)
    return b.getvalue()


STOCKS = [["Name", "Someone"], ["Unique Client Code", "123"], ["Holdings statement for stocks as on 31-12-2026"], [], ["Summary"], ["Invested Value", 3000], [],
          ["Stock Name", "ISIN", "Quantity", "Average buy price", "Buy value", "Closing price", "Closing value", "Unrealised P&L"],
          ["AAA LTD", "INE000000001", 10, 100, 1000, 150, 1500, 500], ["BBB LTD", "INE000000002", 20, 100, "2,000", 90, "₹1,800", -200], ["Total", "", "", "", 3000, "", 3300, 300]]
FUNDS = [["HOLDINGS AS ON 2026-12-31"], [], ["Scheme Name", "AMC", "Category", "Sub-category", "Folio No.", "Source", "Units", "Invested Value", "Current Value", "Returns", "XIRR"],
         ["Fund One Direct Growth", "One", "Equity", "Small Cap", "1/2", "Groww", 12.5, 5000, 6000, 1000, "12.1%"]]

a = groww.read_file("Stocks.xlsx", book(STOCKS))
assert a["kind"] == "stocks" and a["as_of"] == "2026-12-31" and len(a["rows"]) == 2
assert (a["rows"][0]["avg"], a["rows"][0]["price"], a["rows"][1]["invested"], a["rows"][1]["value"]) == (100, 150, 2000, 1800)
f = groww.read_file("Funds.xlsx", book(FUNDS))
assert f["kind"] == "funds" and f["as_of"] == "2026-12-31"
assert {k: f["rows"][0][k] for k in ("name", "category", "sub", "qty", "invested", "value")} == dict(
    name="Fund One Direct Growth", category="Equity", sub="Small Cap", qty=12.5, invested=5000, value=6000)
for bad in ([["Hello"]], [STOCKS[7], ["AAA LTD", "INE000000001", 10, 100, 1000, None, None, None]]):
    try:
        groww.read_file("x.xlsx", book(bad))
        raise SystemExit("a wrong file was accepted")
    except ValueError:
        pass
csvf = "Stock Name,ISIN,Quantity,Average buy price,Buy value,Closing price,Closing value\nAAA,INE000000001,10,100,1000,150,1500\n"
assert groww.read_file("s.csv", csvf.encode())["rows"][0]["value"] == 1500

groww.save(a, {"INE000000001": "AAA"})
groww.save(f)
d = groww.load()
assert [x["symbol"] for x in d["stocks"]["rows"]] == ["AAA", None] and d["funds"]["rows"]
stocks, funds = ip.groww_rows(d, {"AAA": 160.0})
assert [(x["symbol"], x["value"], x["live"]) for x in stocks] == [("AAA", 1600.0, True), ("BBB LTD", 1800, False)]

# Money found this evening is in both columns, so it is not shown as a gain.
v = dict(paid=100000.0, value=110000.0, base=130000.0, cash=5000.0, holdings=[dict(symbol="AAA", value=9000.0), dict(symbol="CCC", value=50.0)])
rows = ip.summary([("Momentum 500", v), ("Breakout", None)], stocks, funds)
by = {r["strategy"]: r for r in rows}
assert (by["Momentum 500"]["money_put_in"], by["Momentum 500"]["pnl"]) == (120000.0, 10000.0)
assert by["Breakout"]["pnl_pct"] is None and by["Groww stocks"]["pnl"] == 400 and by["Groww mutual funds"]["pnl"] == 1000
t = by["Total"]
assert t["worth_now"] == 130000 + 3400 + 6000 and t["pnl"] == 11400 and abs(sum(r["weight_pct"] for r in rows[:-1]) - 100) < 1e-9
m = ip.together([("Momentum 500", v), ("Breakout", None)], stocks)
assert m[0] == dict(symbol="AAA", held_in="Momentum 500, Groww", value=10600.0) and len(m) == 3
groww.remove()
assert groww.load() == {}

# The page opens without and with Groww holdings.
from streamlit.testing.v1 import AppTest
import json
HEAD = f"""
import groww, investments_page as ip, momentum_page as p
groww.PATH = {groww.PATH!r}
V = {json.dumps({**v, "data_to": "2027-01-01", "sizes": {"AAA": "large"}, "picks": []})}
p.load = lambda path=None: V if path and "n500" in path else None
ip.ml.prices = lambda s: {{"AAA": 160.0}}
"""
RUN = HEAD + "ip.render(lambda d, **k: d.to_html(), lambda *a: None)"
t1 = AppTest.from_string(RUN, default_timeout=60).run()
assert not t1.exception, t1.exception
groww.save(a, {"INE000000001": "AAA"})
groww.save(f)
t2 = AppTest.from_string(RUN, default_timeout=60).run()
assert not t2.exception, t2.exception
text = " ".join(str(x.value) for x in t2.markdown)
assert "₹1,39,400" in text and "Fund One Direct Growth" in text and "BBB LTD" in text
print("all investments checks passed")
