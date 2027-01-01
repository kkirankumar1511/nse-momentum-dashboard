"""Dashboard page for the Value portfolio. Shows cache/value/view.json, written by the evening update."""
from __future__ import annotations

import datetime as dt
import html

import pandas as pd
import streamlit as st

import momentum_live as ml
import momentum_page as p
import value_paper as vp
from background_jobs import get_background_job, start_background_job

PLACES = vp.RULES["positions"]
FMT = {"qty": "{:.0f}", "entry": "₹{:,.2f}", "price": "₹{:,.2f}", "value": "₹{:,.0f}", "amount": "₹{:,.0f}", "weight_pct": "{:.1f}%",
       "pnl": "{:+,.0f}", "pnl_pct": "{:+.1f}%", "stop": "₹{:,.2f}", "stop_gap_pct": "{:.1f}%", "rank": "{:.0f}",
       "pe": "{:.1f}", "pb": "{:.1f}", "cheap": "{:.0f}", "ret_6m": "{:+.0f}%", "ret_12m": "{:+.0f}%", "below_high": "{:.1f}%"}


def next_step(v: dict, on: bool) -> tuple[str, str]:
    """(alert style, sentence) saying what to do now."""
    if not v["has_money"]:
        return "ov-alert-info", ("No money is given to Value yet, so it only practises. To start: open Money and SIP below, "
                                 "move an amount here, then switch it on in Settings.")
    if not on:
        return "", "Value's money waits as cash because it is switched off. Switch it on in Settings when you want it to start buying."
    return p.next_step(v)


def _table(table_html, csv_download, rows, cols, key, empty, **kw):
    if not rows:
        st.caption(empty)
        return
    df = pd.DataFrame(rows)[cols]
    st.markdown(table_html(df, sym_cols=["symbol"], num_fmt={c: f for c, f in FMT.items() if c in cols}, **kw), unsafe_allow_html=True)
    csv_download(df, key)


def _holdings(table_html, csv_download, b, key):
    _table(table_html, csv_download, b["holdings"], ["symbol", "qty", "entry_date", "entry", "price", "value", "weight_pct", "pnl",
           "pnl_pct", "stop", "stop_gap_pct"], key, "No stocks held.", pnl_cols=["pnl", "pnl_pct"])


def _trades(table_html, csv_download, b, key):
    _table(table_html, csv_download, b["fills"], ["date", "action", "symbol", "qty", "price", "amount", "reason"], key,
           "No trades yet.", badges=p.SIDE)


def render(table_html, csv_download, view_path=None, now=None):
    now = now or dt.datetime.now()
    v, on = p.load(view_path or ml.VAL.path("view.json")), ml.enabled(ml.VAL)
    job = get_background_job(p.JOB)
    left, right = st.columns([5, 2], vertical_alignment="center")
    with left:
        chips = ('<span class="ov-chip ov-chip-danger">Real orders ON</span>' if on else
                 '<span class="ov-chip ov-chip-amber">Switched off, no real orders</span>')
        if v:
            chips += f'<span class="ov-chip ov-chip-muted">Prices to {p.day(v["data_to"])}</span>'
        st.markdown('<div class="ov-header" style="margin-bottom:0;"><div><span class="ov-h1">🏷️ Value</span> '
                    f'<span class="ov-sub">· cheap for their sector and rising, up to {PLACES}</span></div>'
                    f'<div class="ov-chips">{chips}</div></div>', unsafe_allow_html=True)
    with right:
        if st.button("Update now", type="primary", disabled=job is not None and not job["done"], key="val_update_btn",
                     help="Updates all portfolios together. Takes about 4 minutes."):
            st.session_state["n500_error"] = None
            start_background_job(p.JOB, p._update)
            st.rerun()
    p._job_status()
    if v is None:
        st.info("No results yet. Click **Update now** after 3:45 pm on a trading day.")
        return
    if dt.date.fromisoformat(v["data_to"]) < p.latest_close(now):
        st.warning(f"These results are old: prices stop at {p.day(v['data_to'])}. Update before acting on them.")

    cards = p.result_cards(v) + [p._metric("Stocks held", f"{len(v['holdings'])} / {PLACES}", "" if v["holdings"] else "All cash")] \
        if v["has_money"] else [p._metric("Money given", "₹0", "Not started")]
    cards += [p._metric("Market score", f"{v['market_score'] * 100:.0f}%", "Share of money to invest"),
              p._metric("Pass all checks today", str(v["qualify"]), f"{v['valued']} companies valued")]
    st.markdown(f'<div class="ov-grid-metrics">{"".join(cards)}</div>', unsafe_allow_html=True)

    with st.container(border=True, key="ov-card-val-next"):
        p._title("What to do next", f"Worked out {dt.datetime.fromisoformat(v['run']):%d %b %H:%M}", "var(--ov-amber)")
        style, text = next_step(v, on)
        st.markdown(f'<div class="ov-alert {style}" style="font-size:13px;padding:8px 10px;margin-bottom:18px;">{html.escape(text)}</div>',
                    unsafe_allow_html=True)
        if v["orders"]:
            _table(table_html, csv_download, v["orders"], ["action", "symbol", "qty", "price", "amount", "reason"], "val_orders", "", badges=p.SIDE)
            st.caption("Prices are the last close. The opening price will differ.")
        for n in v["notes"]:
            st.caption(f"⚠️ {n}")

    with st.container(border=True, key="ov-card-val-picks"):
        p._title("Top of the list today", f"Valued at the close of {p.day(v['priced_on'])}", "var(--ov-green)")
        _table(table_html, csv_download, v["picks"], ["rank", "symbol", "sector", "price", "pe", "pb", "cheap", "ret_6m", "ret_12m", "below_high"],
               "val_picks", "No stock passes all checks.")
        st.caption("Cheapness 100 is the cheapest of its sector, 60 is the lowest allowed. This is a list, not orders: buying happens once a "
                   "month and only when the market score is above 0%.")

    if v["has_money"]:
        with st.container(border=True, key="ov-card-val-holdings"):
            p._title("Strategy holdings", f"{len(v['holdings'])} stocks", "var(--ov-green)")
            _holdings(table_html, csv_download, v, "val_holdings")
        with st.container(border=True, key="ov-card-val-curve"):
            p._title("Value against the same money in Nifty 50", colour="var(--ov-green)")
            p.value_chart(v["curve"], v["start"], "val_curve")
    with st.container(border=True, key="ov-card-val-real"):
        p._real_account(v, table_html, csv_download, now, ml.VAL, "val")

    b = v["practice"]
    with st.container(border=True, key="ov-card-val-sizes"):
        p._title("Large, mid and small companies", colour="var(--ov-blue)")
        p.size_split(table_html, [("Money in stocks held", v["holdings"], "value"), ("Money in practice stocks", b["holdings"], "value"),
                                  ("Top of the list today", v["picks"], None)])
    with st.expander(f"Practice run, no real money: {p.rupees(vp.PRACTICE)} from {p.day(b['start'])} is now {p.rupees(b['value'])}"):
        st.caption("Follows the same rules with pretend money, so you can judge the strategy before giving it real money. "
                   f"The other version buys only stocks with a fundamental score of 65 or more and sells them once they are no longer cheap or strong. It is at {p.rupees(v['practice_monthly'])}.")
        for o in b["orders"]:
            st.caption(f"Next open: {o['action']} {o['symbol']} {o['qty']} at about {p.rupees(o['price'])}")
        _holdings(table_html, csv_download, b, "val_practice_holdings")
        p.value_chart(b["curve"], b["start"], "val_practice_curve")
        _trades(table_html, csv_download, b, "val_practice_trades")
    if v["has_money"]:
        with st.expander(f"Trade history ({len(v['fills'])})"):
            _trades(table_html, csv_download, v, "val_trades")
    with st.expander("Rules"):
        st.markdown("""
- **Stocks:** NIFTY 500 members with ₹10 crore or more traded a day.
- **Cheap:** price to earnings and price to book are compared only with companies of the same sector. The cheapest 40% count. Companies with a loss are left out. Worked out at each month's last close.
- **Rising:** the price is above its 200-day average and at most 15% below its 52-week high.
- **Buy:** once a month, at the open after the month's last close. The strongest risers of the last 6 and 12 months first, up to 20 stocks, an equal amount in each.
- **Hold:** a stock you own is never checked again for cheapness or rank, and never cut back. It can keep its full profit.
- **Sell:** when it closes more than 6 times its average daily range (ATR) below its highest close since buying.
- **Weak market:** the same weekly check as Momentum 500. At a market score of 0% everything is sold.
- **New money:** used at the next monthly buying for stocks that fill empty places. Stocks already held are not topped up, so a large amount can take a few months to be invested.

PLANNING_TEXT
""".replace("PLANNING_TEXT", vp.PLANNING))
