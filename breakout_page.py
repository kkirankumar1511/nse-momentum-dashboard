"""Dashboard page for the Breakout portfolio. Shows cache/breakout/view.json, written by the evening update."""
from __future__ import annotations

import datetime as dt
import html

import pandas as pd
import streamlit as st

import breakout_paper as bp
import momentum_live as ml
import momentum_page as p
from background_jobs import get_background_job, start_background_job

FMT = {"price": "₹{:,.2f}", "old_high": "₹{:,.2f}", "entry": "₹{:,.2f}", "sell_below": "₹{:,.2f}", "age": "{:.0f}",
       "momentum": "{:.2f}", "check_in": "{:.0f}", "above_pct": "{:+.1f}%", "to_go_pct": "{:.1f}%", "volume": "{:.1f}x", "best_volume": "{:.1f}x", "score": "{:.0f}",
       "days_left": "{:.0f}", "qty": "{:.0f}", "value": "₹{:,.0f}", "amount": "₹{:,.0f}", "weight_pct": "{:.1f}%",
       "pnl": "{:+,.0f}", "pnl_pct": "{:+.1f}%"}
SIDE = {"action": {"BUY": "ov-badge-green", "SELL": "ov-badge-red"}}


def next_step(v: dict, on: bool) -> tuple[str, str]:
    """(alert style, sentence) saying what to do now."""
    ready = [s["symbol"] for s in v["signals"] if s["status"] == "Can be bought"]
    if not v["has_money"]:
        return "ov-alert-info", ("No money is given to Breakout yet, so it only watches. To start: open Money and SIP below, "
                                 "move an amount here, then switch it on in Settings.")
    if not on:
        return "", "Breakout's money waits as cash because it is switched off. Switch it on in Settings when you want it to start buying."
    if v["orders"]:
        sells = sum(o["action"] == "SELL" for o in v["orders"])
        buys = len(v["orders"]) - sells
        what = " and ".join(x for x in (f"{sells} to sell" if sells else "", f"{buys} to buy" if buys else "") if x)
        return "", f"Orders for the open on {p.day(v['next_open'])}: {what}."
    if ready and len(v["holdings"]) >= bp.POSITIONS:
        return "ov-alert-info", f"Nothing to do. All {bp.POSITIONS} places are taken, so {', '.join(ready)} is not bought."
    return "ov-alert-success", "Nothing to do. Waiting for the next breakout." if not v["holdings"] else "Nothing to do. Keep holding."


def _table(table_html, csv_download, rows, cols, key, empty, **kw):
    if not rows:
        st.caption(empty)
        return
    df = pd.DataFrame(rows)
    st.markdown(table_html(df[cols], sym_cols=["symbol"], num_fmt={c: f for c, f in FMT.items() if c in cols}, **kw),
                unsafe_allow_html=True)
    csv_download(df[cols], key)


def _holdings(table_html, csv_download, b, key):
    _table(table_html, csv_download, b["holdings"], ["symbol", "qty", "entry_date", "entry", "price", "value", "weight_pct", "pnl",
           "pnl_pct", "old_high", "sell_below", "check_in"], key, "No stocks held.", pnl_cols=["pnl", "pnl_pct"])


def _trades(table_html, csv_download, b, key):
    _table(table_html, csv_download, b["fills"], ["date", "action", "symbol", "qty", "price", "amount", "reason"], key,
           "No trades yet.", badges=SIDE)


def render(table_html, csv_download, view_path=None, now=None):
    now = now or dt.datetime.now()
    v, on = p.load(view_path or ml.BRK.path("view.json")), ml.enabled(ml.BRK)
    job = get_background_job(p.JOB)
    running = job is not None and not job["done"]
    left, right = st.columns([5, 2], vertical_alignment="center")
    with left:
        chips = ('<span class="ov-chip ov-chip-danger">Real orders ON</span>' if on else
                 '<span class="ov-chip ov-chip-amber">Switched off, no real orders</span>')
        if v:
            chips += f'<span class="ov-chip ov-chip-muted">Prices to {p.day(v["data_to"])}</span>'
        st.markdown('<div class="ov-header" style="margin-bottom:0;"><div><span class="ov-h1">📈 Breakout</span> '
                    '<span class="ov-sub">· stocks passing a peak at least 2 years old, up to 10</span></div>'
                    f'<div class="ov-chips">{chips}</div></div>', unsafe_allow_html=True)
    with right:
        if st.button("Update now", type="primary", disabled=running, key="brk_update_btn",
                     help="Updates Momentum 500 and Breakout together. Takes about 4 minutes."):
            st.session_state["n500_error"] = None
            start_background_job(p.JOB, p._update)
            st.rerun()
    p._job_status()
    if v is None:
        st.info("No results yet. Click **Update now** after 3:45 pm on a trading day.")
        return
    if dt.date.fromisoformat(v["data_to"]) < p.latest_close(now):
        st.warning(f"These results are old: prices stop at {p.day(v['data_to'])}. Update before acting on them.")

    counts = [p._metric("Ready to buy", str(sum(s["status"] == "Can be bought" for s in v["signals"])), f"{len(v['signals'])} signals in the last month"),
              p._metric("Waiting for volume", str(len(v["watch"])), "Crossed the old peak already"),
              p._metric("Close to an old peak", str(len(v["near"])), "Within 10%, sound companies")]
    held = p._metric("Stocks held", f"{len(v['holdings'])} / {bp.POSITIONS}", "" if v["holdings"] else "All cash")
    cards = p.result_cards(v) + [held] + counts[:1] if v["has_money"] else [p._metric("Money given", "₹0", "Not started")] + counts
    st.markdown(f'<div class="ov-grid-metrics">{"".join(cards)}</div>', unsafe_allow_html=True)

    with st.container(border=True, key="ov-card-brk-next"):
        p._title("What to do next", f"Worked out {dt.datetime.fromisoformat(v['run']):%d %b %H:%M}", "var(--ov-amber)")
        style, text = next_step(v, on)
        st.markdown(f'<div class="ov-alert {style}" style="font-size:13px;padding:8px 10px;margin-bottom:18px;">{html.escape(text)}</div>',
                    unsafe_allow_html=True)
        if v["orders"]:
            _table(table_html, csv_download, v["orders"], ["action", "symbol", "qty", "price", "amount", "reason"], "brk_orders", "", badges=SIDE)
            st.caption("Prices are the last close. The opening price will differ.")
        for n in v["notes"]:
            st.caption(f"⚠️ {n}")

    with st.container(border=True, key="ov-card-brk-signals"):
        p._title("Breakouts with volume", "Can be bought for 21 trading days", "var(--ov-green)")
        _table(table_html, csv_download, v["signals"], ["symbol", "status", "date", "price", "old_high", "high_date", "above_pct", "volume",
               "momentum", "score", "days_left"], "brk_signals", "None in the last 21 trading days.",
               badges={"status": lambda x: "ov-badge-green" if x in ("Can be bought", "Held") else "ov-badge-gray"})
    with st.container(border=True, key="ov-card-brk-watch"):
        p._title("Crossed, waiting for a strong-volume day", "Needs 1.5 to 5 times the usual volume", "var(--ov-amber)")
        _table(table_html, csv_download, v["watch"], ["symbol", "crossed", "price", "old_high", "high_date", "above_pct", "best_volume",
               "momentum", "score", "days_left"], "brk_watch", "None now.")
    with st.container(border=True, key="ov-card-brk-near"):
        p._title("Close to an old peak", "The price to cross is the old peak", "var(--ov-blue)")
        _table(table_html, csv_download, v["near"], ["symbol", "price", "old_high", "to_go_pct", "high_date", "age", "momentum", "score"],
               "brk_near", "None within 10%.")

    if v["has_money"]:
        with st.container(border=True, key="ov-card-brk-holdings"):
            p._title("Strategy holdings", f"{len(v['holdings'])} stocks", "var(--ov-green)")
            _holdings(table_html, csv_download, v, "brk_holdings")
        with st.container(border=True, key="ov-card-brk-curve"):
            p._title("Value against the same money in Nifty 50", colour="var(--ov-green)")
            p.value_chart(v["curve"], v["start"], "brk_curve")
    with st.container(border=True, key="ov-card-brk-real"):
        p._real_account(v, table_html, csv_download, now, ml.BRK, "brk")

    b = v["practice"]
    with st.container(border=True, key="ov-card-brk-sizes"):
        p._title("Large, mid and small companies", colour="var(--ov-blue)")
        p.size_split(table_html, [("Money in stocks held", v["holdings"], "value"), ("Money in practice stocks", b["holdings"], "value"),
                                  ("Signals", v["signals"], None), ("Waiting for volume", v["watch"], None), ("Close to an old peak", v["near"], None)])
    with st.expander(f"Practice run, no real money: {p.rupees(bp.PRACTICE)} from {p.day(b['start'])} is now {p.rupees(b['value'])}"):
        st.caption("Follows the same rules with pretend money, so you can judge the strategy before giving it real money.")
        for o in b["orders"]:
            st.caption(f"Next open: {o['action']} {o['symbol']} {o['qty']} at about {p.rupees(o['price'])}")
        _holdings(table_html, csv_download, b, "brk_practice_holdings")
        p.value_chart(b["curve"], b["start"], "brk_practice_curve")
        _trades(table_html, csv_download, b, "brk_practice_trades")
    if v["has_money"]:
        with st.expander(f"Trade history ({len(v['fills'])})"):
            _trades(table_html, csv_download, v, "brk_trades")
    with st.expander("Rules"):
        st.markdown("""
- **Stocks:** NIFTY 500 members with ₹10 crore or more traded a day.
- **Old peak:** the highest price of the 3 months before and after it, at least 2 years old and not passed since. There is no upper age, and an older, higher peak may exist.
- **Watch:** the stock closes above its old peak for the first time in 3 months.
- **Signal:** within 60 trading days, a day that closes above the old peak and above the day before, on 1.5 to 5 times the usual volume, with the price above its 200-day average.
- **Buy:** at the next open, if the price is at most 15% above the old peak and the fundamental score is 65 or more. Strongest momentum first (one-year return divided by how much the price swings), up to 10 stocks, 10% of the money each. Empty places stay in cash.
- **False breakout:** in the first 20 trading days, a close more than 8% below the old peak sells the stock at the next open.
- **Too slow:** sold after 125 trading days, about 6 months, if it is up less than 10%.
- **Winners:** no time limit. Once a stock has been up 20%, it is sold after a close 20% below its best close.
- **No other stop:** between day 20 and the 6-month check, a stock that never rose 20% has no stop.
- **After a sale:** the same stock is not bought again for 60 trading days.

In the backtest from January 2017 to December 2026 this made about 21% a year before tax, with interest on idle cash and a worst fall of 19%. Momentum 500 made about the same with a smaller fall. The plan was chosen after seeing many results on those years, so expect less, about 17 to 18%. These rules replaced the earlier ones (sell after one year) in January 2027. Practice only until live results agree.
""")
