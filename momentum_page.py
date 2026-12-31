"""Dashboard page for the NIFTY 500 momentum strategy (paper portfolio).

Shows cache/n500_paper/view.json, written by momentum_paper.update(). It places no
orders and changes nothing in the live account."""
from __future__ import annotations

import datetime as dt
import html
import json
import os

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import momentum_live as ml
import momentum_paper as mp
import nse_holidays
from background_jobs import clear_background_job, get_background_job, start_background_job

JOB = "n500_update"
ORDERS_JOB = "n500_orders"


def load(path=None) -> dict | None:
    try:
        with open(path or mp._path("view.json"), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def rupees(x, sign=False) -> str:
    """Indian grouping: 1,65,170."""
    n = f"{abs(x):.0f}"
    if len(n) > 3:
        head, tail = n[:-3], n[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        n = ",".join([head] * bool(head) + parts + [tail])
    lead = "−" if x <= -0.5 else "+" if sign and x >= 0.5 else ""
    return f"{lead}₹{n}"


def day(s: str) -> str:
    d = dt.date.fromisoformat(s)
    return f"{d:%a} {d.day} {d:%b}"


def latest_close(now: dt.datetime) -> dt.date:
    """The newest trading day whose prices should be in the last update."""
    d = now.date() if now.time() >= mp.CLOSE_READY else now.date() - dt.timedelta(days=1)
    while not nse_holidays.is_trading_day(d):
        d -= dt.timedelta(days=1)
    return d


def next_step(v: dict) -> tuple[str, str]:
    """(alert style, sentence) saying what to do now."""
    sip = (f" {rupees(v['waiting_money'])} of new money waits for the monthly buying after the close on "
           f"{day(v['next_month_check'])}." if v["waiting_money"] else "")
    if v["orders"]:
        sells = sum(o["action"] == "SELL" for o in v["orders"])
        buys = len(v["orders"]) - sells
        what = " and ".join(x for x in (f"{sells} to sell" if sells else "", f"{buys} to buy" if buys else "") if x)
        return "", f"Orders for the open on {day(v['next_open'])}: {what}.{' Sell first, then buy.' if sells and buys else ''}{sip}"
    check = f"Next market check is the close on {day(v['next_check'])}"
    if v["in_cash"] and v["market_score"] <= 0:
        return "ov-alert-info", (f"Stay in cash. {check}. If either index is back above its average, "
                                 f"buying starts on {day(v['next_check_trade'])}.{sip}")
    if v["in_cash"]:
        return "ov-alert-info", (f"In cash. The market score is above 0 but only counts at the week's last close. {check}; "
                                 f"buying would start on {day(v['next_check_trade'])}.{sip}")
    return "ov-alert-success", f"Nothing to do. Keep holding. {check}.{sip}"


def top_chips() -> str:
    """Status chips for the bar at the top of every page while real money follows this strategy."""
    v = load()
    if v is None or "targets" not in v:
        return '<span class="ov-chip ov-chip-amber">Momentum 500: no results yet</span>'
    n = len(v["orders"])
    due = (f'<span class="ov-chip ov-chip-danger">{n} orders for {day(v["next_open"])}</span>' if n else
           '<span class="ov-chip ov-chip-success">No orders due</span>')
    return (f'{due}<span class="ov-chip ov-chip-accent">Prices to {day(v["data_to"])}</span>'
            f'<span class="ov-chip ov-chip-success">Stocks {len(v["holdings"])}/{mp.RULES["positions"]}</span>'
            f'<span class="ov-chip ov-chip-muted">Market score {v["market_score"] * 100:.0f}%</span>')


def _title(text, meta="", colour="var(--ov-blue)"):
    st.markdown(f'<p class="ov-card-title"><span class="ov-dot" style="background:{colour};"></span>{html.escape(text)}'
                f'<span class="ov-card-meta" style="font-weight:400;margin-left:auto;">{html.escape(meta)}</span></p>',
                unsafe_allow_html=True)


def _metric(label, value, note="", cls=""):
    return (f'<div class="ov-metric"><p class="ov-label">{label}</p><p class="ov-value {cls}">{value}</p>'
            f'<p class="ov-note" title="{html.escape(note)}">{html.escape(note)}</p></div>')


def _update(progress_cb=None):
    import kite_client
    return mp.update(kite_client.get_kite(), progress_cb=progress_cb)


def _job_status(key=JOB, err="n500_error", fail="Update failed, so the last saved results are still shown."):
    job = get_background_job(key)
    running = job is not None and not job["done"]

    @st.fragment(run_every="1s" if running else None)
    def poll():
        j = get_background_job(key)
        if j is None:
            return
        if not j["done"]:
            frac, stage = j["progress"]
            st.progress(frac, text=f"{stage}. You can switch pages; it keeps running.")
            return
        st.session_state[err] = str(j["error"]) if j["error"] else None
        if key == ORDERS_JOB:
            st.session_state["n500_result"] = j["result"]
            st.session_state.pop("n500_proposal", None)
        clear_background_job(key)
        st.rerun()

    poll()
    if st.session_state.get(err):
        st.error(f"{fail} {st.session_state[err]}")


ORDER_FMT = {"qty": "{:.0f}", "have": "{:.0f}", "target": "{:.0f}", "price": "₹{:,.2f}", "amount": "₹{:,.0f}"}
SIDE = {"action": {"BUY": "ov-badge-green", "SELL": "ov-badge-red"}}


def _place_orders(v, rows, sell_others, progress_cb=None):
    return ml.execute(v, rows, sell_others, progress_cb)


def _real_account(v, table_html, csv_download, now):
    """Compare the real account with the strategy and, when switched on, place approved orders."""
    on = ml.enabled()
    auto = ml.auto_on()
    _title("Your real account", ("Automatic orders are ON" if auto else "Real orders are ON, you approve each batch") if on else "Real orders are off", "var(--ov-red)" if on else "var(--ov-border)")
    _job_status(ORDERS_JOB, "n500_order_error", "Orders stopped.")
    job = get_background_job(ORDERS_JOB)
    busy = job is not None and not job["done"]
    res = st.session_state.get("n500_result")
    if res is not None and not busy:
        bad = [r for r in res if r["status"] not in ("COMPLETE", "PLACED", "REMOVED")]
        text = f"{len(res) - len(bad)} of {len(res)} steps done." + (" Check the rest in Zerodha, then compare again." if bad else "")
        st.markdown(f'<div class="ov-alert {"" if bad else "ov-alert-success"}" style="font-size:13px;padding:8px 10px;'
                    f'margin-bottom:18px;">{html.escape(text)}</div>', unsafe_allow_html=True)
        st.markdown(table_html(pd.DataFrame(res)[["action", "symbol", "qty", "filled", "price", "status", "note"]],
                               sym_cols=["symbol"], num_fmt={"qty": "{:.0f}", "filled": "{:.0f}", "price": "₹{:,.2f}"}),
                    unsafe_allow_html=True)
    a, b = st.columns([1, 2], vertical_alignment="bottom")
    others = b.checkbox("Also sell the stocks that are not part of this strategy", key="n500_others", disabled=busy)
    if a.button("Compare with my account", key="n500_compare", disabled=busy):
        st.session_state["n500_result"] = None
        st.session_state["n500_order_error"] = None
        try:
            st.session_state["n500_proposal"] = {**ml.proposal(v, others), "sell_others": others, "run": v["run"]}
        except Exception as e:
            st.session_state.pop("n500_proposal", None)
            st.error(f"Could not read your Zerodha account: {e}")
    p = st.session_state.get("n500_proposal")
    if p and (p["run"] != v["run"] or p["sell_others"] != others):
        st.session_state.pop("n500_proposal", None)   # looked at older orders or another choice
        p = None
    if p:
        if p["others"] and not others:
            st.caption(f"{len(p['others'])} stocks are not part of this strategy: {', '.join(sorted(p['others']))}.")
        if p["old_stops"]:
            st.caption("Old stop orders (GTT) will be removed for: " + ", ".join(p["old_stops"]) + ".")
        if p["waiting"]:
            st.warning(f"Orders still open in Zerodha: {', '.join(p['waiting'])}.")
        rows = pd.DataFrame(p["rows"])
        if rows.empty:
            st.success("Your account matches the strategy." if p["targets"] else "The strategy holds no stocks, and there is nothing to sell.")
        else:
            st.markdown(table_html(rows[["action", "symbol", "qty", "have", "target", "price", "amount", "reason", "note"]],
                                   sym_cols=["symbol"], badges=SIDE, num_fmt=ORDER_FMT), unsafe_allow_html=True)
            csv_download(rows, "n500_real_orders")
        live = [r for r in p["rows"] if r["qty"]]
        buys, sells = (sum(r["amount"] for r in live if r["action"] == s) for s in ("BUY", "SELL"))
        st.caption(f"Sell {rupees(sells)}, buy {rupees(buys)}. Cash and cash fund: {rupees(p['cash'])}.")
        stop = ml.blockers(v, now)
        if live or p["old_stops"]:
            for s in stop:
                st.caption(f"⏸ {s}")
            sure = st.checkbox(f"I have checked these {len(live)} orders. Place them with real money.", key="n500_sure",
                               disabled=bool(stop) or busy)
            if st.button(f"Place {len(live)} real orders", type="primary", key="n500_place",
                         disabled=bool(stop) or busy or not sure):
                st.session_state["n500_order_error"] = None
                start_background_job(ORDERS_JOB, _place_orders, v, p["rows"], others)
                st.rerun()
    if on and st.button("Park spare cash in the cash fund", key="n500_park", disabled=busy,
                        help="Buys the cash fund (LIQUIDCASE) with money not needed for orders. Keep it free if you have buys due today."):
        try:
            e = ml.park_cash(now)
            if e is None:
                st.info("Nothing parked. Either there is no spare cash, the fund is off in Admin, or buying may follow on the "
                        "next trading day, when fund units bought today could not be used yet.")
            elif e["status"] == "FAILED":
                st.error(f"Zerodha refused it: {e['note']}")
            else:
                st.success(f"Ordered {e['qty']} units of {e['symbol']}.")
        except Exception as x:
            st.error(str(x))
    with st.expander("Settings"):
        want = st.toggle("Use this strategy with real money", value=on, key=f"n500_live_{on}", disabled=busy,
                         help="Turns the order button on. The old strategy's daily scan, "
                              "gap check and order buttons stop while this is on.")
        if want != on:
            st.warning("The old strategy will stop: no daily scan, no 9:16 gap check. Its stop orders in Zerodha stay until you sell those stocks."
                       if want else "The order button turns off. The old strategy's scan and gap check start again.")
            if st.button("Confirm", key="n500_live_confirm"):
                try:
                    ml.set_enabled(want)
                    st.rerun()
                except ValueError as e:
                    st.error(str(e))
        if on:
            hands_off = st.toggle("Place orders automatically each morning", value=auto, key=f"n500_auto_{auto}", disabled=busy,
                                  help="Runs at the time set in Admin, after you have logged in to Zerodha. "
                                       "Anything unusual, such as a stock split, waits for your check.")
            if hands_off != auto:
                ml.set_auto(hands_off)
                st.rerun()
    with st.expander("Adding money"):
        st.markdown(f"""
Add any amount to Zerodha, on any day, or skip a month. There is nothing to enter here.

- Each evening the update finds the new money, tells your phone and saves it in the ledger.
- It is invested at the next monthly buying. To be included, have it in Zerodha by 3:30 pm on **{day(v['next_month_check'])}**.
- While the strategy is in cash, new money is invested as soon as the market check passes.
""")
        if v["deposits"]:
            st.markdown(table_html(pd.DataFrame(v["deposits"]), num_fmt={"amount": "{:+,.0f}"}), unsafe_allow_html=True)
    placed = ml.order_log()
    if placed:
        with st.expander(f"Real orders placed ({len(placed)})"):
            df = pd.DataFrame(placed)
            st.markdown(table_html(df[["time", "action", "symbol", "qty", "filled", "price", "status", "reason", "note"]],
                                   sym_cols=["symbol"], num_fmt={"qty": "{:.0f}", "filled": "{:.0f}", "price": "₹{:,.2f}"}),
                        unsafe_allow_html=True)
            csv_download(df, "n500_real_order_log")


def render(table_html, csv_download, view_path=None, now=None):
    now = now or dt.datetime.now()
    v = load(view_path)
    job = get_background_job(JOB)
    running = job is not None and not job["done"]
    left, right = st.columns([5, 2], vertical_alignment="center")
    with left:
        chips = ('<span class="ov-chip ov-chip-danger">Real orders ON</span>' if ml.enabled() else
                 '<span class="ov-chip ov-chip-amber">Paper only, no real orders</span>')
        if v:
            chips += f'<span class="ov-chip ov-chip-muted">Prices to {day(v["data_to"])}</span>'
        st.markdown('<div class="ov-header" style="margin-bottom:0;"><div><span class="ov-h1">🚀 Momentum 500</span> '
                    '<span class="ov-sub">· NIFTY 500, up to 20 stocks</span></div>'
                    f'<div class="ov-chips">{chips}</div></div>', unsafe_allow_html=True)
    with right:
        if st.button("Update now", type="primary", disabled=running, key="n500_update_btn",
                     help="Reads the latest prices and works out the next orders. Takes about 4 minutes."):
            st.session_state["n500_error"] = None
            start_background_job(JOB, _update)
            st.rerun()
    _job_status()
    if v is None:
        st.info("No results yet. Click **Update now** after 3:45 pm on a trading day.")
        return
    if "deposits" not in v:
        st.info("Saved by an older version. Click **Update now**.")
        return
    if dt.date.fromisoformat(v["data_to"]) < latest_close(now):
        st.warning(f"These results are old: prices stop at {day(v['data_to'])}. "
                   "Update before acting on the orders below.")

    style, text = next_step(v)
    gain = v["value"] - v["paid"]
    held = pd.DataFrame(v["holdings"])
    cards = [_metric("Portfolio value", rupees(v["value"]), f"Cash {rupees(v['cash'])}"),
             _metric("Money put in", rupees(v["paid"]), f"Last added {rupees(v['deposits'][0]['amount'])}" if v["deposits"] else "Starting money"),
             _metric("Gain / loss", rupees(gain, True), f"{gain / v['paid'] * 100:+.1f}% of money put in",
                     "ov-pos" if gain > 0.5 else "ov-neg" if gain < -0.5 else "")]
    if v["benchmark"] is not None:
        lead = v["value"] - v["benchmark"]
        cards.append(_metric("Ahead of Nifty 50", rupees(lead, True), f"Same money in Nifty: {rupees(v['benchmark'])}",
                             "ov-pos" if lead > 0.5 else "ov-neg" if lead < -0.5 else ""))
    cards += [_metric("Market score", f"{v['market_score'] * 100:.0f}%", "Share of money to invest"),
              _metric("Stocks held", f"{len(held)} / {mp.RULES['positions']}", "All cash" if held.empty else "")]
    st.markdown(f'<div class="ov-grid-metrics">{"".join(cards)}</div>', unsafe_allow_html=True)

    with st.container(border=True, key="ov-card-n500-next"):
        _title("What to do next", f"Worked out {dt.datetime.fromisoformat(v['run']):%d %b %H:%M}", "var(--ov-amber)")
        st.markdown(f'<div class="ov-alert {style}" style="font-size:13px;padding:8px 10px;margin-bottom:18px;">{html.escape(text)}</div>',
                    unsafe_allow_html=True)
        if v["orders"]:
            o = pd.DataFrame(v["orders"]).sort_values(["action", "amount"], ascending=[False, False])
            st.markdown(table_html(o, sym_cols=["symbol"], badges={"action": {"BUY": "ov-badge-green", "SELL": "ov-badge-red"}},
                                   num_fmt={"qty": "{:.0f}", "price": "₹{:,.2f}", "amount": "₹{:,.0f}"}), unsafe_allow_html=True)
            st.caption("Prices are the last close. The opening price will differ, so check the amount before you place each order.")
            csv_download(o, "n500_orders")
        for n in v["notes"]:
            st.caption(f"⚠️ {n}")

    with st.container(border=True, key="ov-card-n500-real"):
        _real_account(v, table_html, csv_download, now)

    a, b = st.columns(2)
    with a, st.container(border=True, key="ov-card-n500-market"):
        _title("Market check", "Decided at each week's last close")
        rows = "".join(
            f'<div class="ov-row"><span><b>{html.escape(m["name"].title())}</b> · counts {m["weight"] * 100:.0f}%<br>'
            f'<span class="ov-card-meta">{m["level"]:,.0f} vs 100-day average {m["average"]:,.0f}</span></span>'
            f'<span class="ov-badge {"ov-badge-green" if m["above"] else "ov-badge-red"}">'
            f'{abs(m["gap_pct"]):.1f}% {"above" if m["above"] else "below"}</span></div>' for m in v["markets"])
        st.markdown(rows + '<div class="ov-card-meta" style="margin:8px 0 14px;">Each index above its average adds its share '
                    'to the market score. At 0% everything is sold.</div>', unsafe_allow_html=True)
    with b, st.container(border=True, key="ov-card-n500-curve"):
        _title("Value against the same money in Nifty 50", colour="var(--ov-green)")
        c = pd.DataFrame(v["curve"])
        if len(c) < 2:
            st.caption(f"The chart starts after the second trading day. Tracking began on {day(v['start'])}.")
        else:
            fig = go.Figure()
            for col, name, colour, dash in (("value", "This strategy", "#1d9e75", None), ("benchmark", "Nifty 50", "#378add", None),
                                            ("paid", "Money put in", "#8a8980", "dot")):
                if c[col].notna().any():
                    fig.add_trace(go.Scatter(x=pd.to_datetime(c["date"]), y=c[col], name=name, mode="lines",
                                             line=dict(color=colour, width=2, dash=dash), hovertemplate="₹%{y:,.0f}"))
            fig.update_layout(height=270, margin=dict(l=10, r=10, t=10, b=10), hovermode="x unified",
                              paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                              legend=dict(orientation="h", y=-0.25, yanchor="top", x=0), yaxis=dict(tickprefix="₹", tickformat=",.0f"))
            st.plotly_chart(fig, width="stretch", key="n500_curve")

    with st.container(border=True, key="ov-card-n500-holdings"):
        _title("Strategy holdings", f"{len(held)} stocks", "var(--ov-green)")
        if held.empty:
            st.caption("No stocks held. All money is in cash.")
        else:
            st.markdown(table_html(held, sym_cols=["symbol"], pnl_cols=["pnl", "pnl_pct"], num_fmt={
                "qty": "{:.0f}", "entry": "₹{:,.2f}", "price": "₹{:,.2f}", "value": "₹{:,.0f}", "weight_pct": "{:.1f}%",
                "pnl": "{:+,.0f}", "pnl_pct": "{:+.1f}%", "stop": "₹{:,.2f}", "stop_gap_pct": "{:.1f}%"}), unsafe_allow_html=True)
            st.caption("A stock is sold at the next open if it closes below its stop. The stop only moves with the highest close.")
            csv_download(held, "n500_holdings")

    with st.container(border=True, key="ov-card-n500-picks"):
        _title("Strongest stocks today", f"Top {len(v['picks'])} of {v['qualify']} that qualify", "var(--ov-purple)")
        st.caption("For information. Buying happens only at month end, or when the market turns strong again after cash.")
        p = pd.DataFrame(v["picks"])
        if not p.empty:
            st.markdown(table_html(p, sym_cols=["symbol"], pnl_cols=["ret_6m", "ret_12m"], num_fmt={
                "rank": "{:.0f}", "price": "₹{:,.2f}", "ret_6m": "{:+.0f}%", "ret_12m": "{:+.0f}%",
                "below_high": "{:.1f}%", "fundamentals": "{:.0f}"}), unsafe_allow_html=True)
            csv_download(p, "n500_picks")

    with st.expander(f"Trade history ({len(v['fills'])})"):
        f = pd.DataFrame(v["fills"])
        if f.empty:
            st.caption("No trades yet.")
        else:
            st.markdown(table_html(f, sym_cols=["symbol"], badges={"action": {"BUY": "ov-badge-green", "SELL": "ov-badge-red"}},
                                   num_fmt={"qty": "{:.0f}", "price": "₹{:,.2f}", "amount": "₹{:,.0f}"}), unsafe_allow_html=True)
            csv_download(f, "n500_trades")
    with st.expander("Rules"):
        st.markdown("""
- **Stocks:** NIFTY 500 members with ₹10 crore or more traded a day, price above the 200-day average, fundamental score 65 or more.
- **Ranking:** 6-month and 12-month return, adjusted for how much the price swings.
- **Buy:** up to 20 stocks within 15% of their 52-week high. Bigger, stronger companies get more money, up to 10% each.
- **Monthly change:** decided at the month's last close. A stock stays while it ranks in the top 40.
- **Stop:** sold after a close more than 4 × ATR (its average daily range) below its highest close.
- **Market score:** 30% Nifty Next 50 and 70% Midcap 150, each above its 100-day average. Checked at the week's last close.
- **Orders:** always at the next trading day's open.
""")
