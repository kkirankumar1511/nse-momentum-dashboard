"""Dashboard page with every investment in one place: the three portfolios at Zerodha and the holdings at Groww."""
from __future__ import annotations

import pandas as pd
import streamlit as st

import groww
import momentum_live as ml
import momentum_page as p
import momentum_paper as mp

RS = "₹{:,.0f}"
BIG = 10.0      # % of all investments in one stock that is pointed out


@st.cache_data(ttl=600, show_spinner=False)
def live_prices(symbols: tuple[str, ...]) -> dict[str, float]:
    return ml.prices(list(symbols)) if symbols else {}


def groww_rows(saved: dict, prices: dict[str, float]) -> tuple[list[dict], list[dict]]:
    stocks = []
    for x in saved.get("stocks", {}).get("rows", []):
        px = prices.get(x.get("symbol"))
        stocks.append(dict(x, symbol=x.get("symbol") or x["name"], value=px * x["qty"] if px else x["value"], live=bool(px)))
    return stocks, [dict(x) for x in saved.get("funds", {}).get("rows", [])]


def summary(views: list[tuple[str, dict | None]], stocks: list[dict], funds: list[dict]) -> list[dict]:
    """One row per place: money put in, worth now, gain and share of everything."""
    rows = []
    for name, v in views:
        late = v["base"] - v["value"] - v.get("late_gain", 0.0) if v else 0.0      # found this evening, counted from the next trading day
        rows.append(dict(strategy=name, where="Zerodha", money_put_in=v["paid"] + late if v else 0.0, worth_now=v["base"] if v else 0.0))
    for name, r in (("Groww stocks", stocks), ("Groww mutual funds", funds)):
        rows.append(dict(strategy=name, where="Groww", money_put_in=sum(x["invested"] for x in r), worth_now=sum(x["value"] for x in r)))
    total = dict(strategy="Total", where="", money_put_in=sum(r["money_put_in"] for r in rows), worth_now=sum(r["worth_now"] for r in rows))
    for r in rows + [total]:
        r["pnl"] = r["worth_now"] - r["money_put_in"]
        r["pnl_pct"] = r["pnl"] / r["money_put_in"] * 100 if r["money_put_in"] else None
        r["weight_pct"] = r["worth_now"] / total["worth_now"] * 100 if total["worth_now"] else 0.0
    return rows + [total]


def together(views, stocks) -> list[dict]:
    """Every stock once, with the places that hold it."""
    out: dict[str, dict] = {}
    for name, rows in [(n, v["holdings"] if v else []) for n, v in views] + [("Groww", stocks)]:
        for x in rows:
            o = out.setdefault(x["symbol"], dict(symbol=x["symbol"], held_in=[], value=0.0))
            o["held_in"].append(name)
            o["value"] += x["value"]
    return sorted(({**o, "held_in": ", ".join(o["held_in"])} for o in out.values()), key=lambda o: -o["value"])


def _latest(frame: pd.DataFrame | None) -> dict:
    return {} if frame is None or frame.empty else frame.iloc[-1].dropna().to_dict()


def render(table_html, csv_download):
    views = [(s.name, p.load(s.path("view.json"))) for s in ml.ALL]
    saved = groww.load()
    symbols = tuple(sorted(x["symbol"] for x in saved.get("stocks", {}).get("rows", []) if x.get("symbol")))
    try:
        prices = live_prices(symbols)
    except Exception:       # no Zerodha login: the prices of the file are used
        prices = {}
    stocks, funds = groww_rows(saved, prices)
    rows = summary(views, stocks, funds)
    total = rows[-1]
    sign = lambda x: "ov-pos" if x > 0.5 else "ov-neg" if x < -0.5 else ""

    m500 = views[0][1]
    chips = f'<span class="ov-chip ov-chip-muted">Zerodha prices to {p.day(m500["data_to"])}</span>' if m500 else ""
    for kind, label in (("stocks", "Groww stocks"), ("funds", "Groww funds")):
        if kind in saved:
            chips += f'<span class="ov-chip ov-chip-muted">{label} from {p.day(saved[kind]["as_of"])}</span>'
    st.markdown('<div class="ov-header" style="margin-bottom:0;"><div><span class="ov-h1">🧺 All investments</span> '
                f'<span class="ov-sub">· Zerodha and Groww together</span></div><div class="ov-chips">{chips}</div></div>', unsafe_allow_html=True)
    cash = sum(v["cash"] + v["base"] - v["value"] for _, v in views if v)
    cards = [p._metric("Worth now", p.rupees(total["worth_now"]), f"{p.rupees(cash)} of it is cash at Zerodha"),
             p._metric("Money put in", p.rupees(total["money_put_in"])),
             p._metric("Gain / loss", p.rupees(total["pnl"], True), f"{total['pnl_pct']:+.1f}% of money put in" if total["pnl_pct"] is not None else "", sign(total["pnl"]))]
    st.markdown(f'<div class="ov-grid-metrics">{"".join(cards)}</div>', unsafe_allow_html=True)

    with st.container(border=True, key="ov-card-all-places"):
        p._title("Where the money is")
        st.markdown(table_html(pd.DataFrame(rows), sym_cols=["strategy"], pnl_cols=["pnl", "pnl_pct"],
                               num_fmt={"money_put_in": RS, "worth_now": RS, "pnl": "{:+,.0f}", "pnl_pct": "{:+.1f}%", "weight_pct": "{:.1f}%"}),
                    unsafe_allow_html=True)
        st.caption("Momentum 500 counts from 31 December 2026, when it took over the account. Profits already taken at Groww are not included.")

    try:
        scores = _latest(mp.load_state().get("scores"))
    except FileNotFoundError:
        scores = {}
    sizes = (m500 or {}).get("sizes") or {}
    picks = {x["symbol"]: x["rank"] for x in (m500 or {}).get("picks", [])}
    everything = together(views, stocks)
    if everything:
        with st.container(border=True, key="ov-card-all-stocks"):
            p._title("All stocks", f"{len(everything)} stocks", "var(--ov-green)")
            for x in everything:
                x.update(weight_pct=x["value"] / total["worth_now"] * 100, size=sizes.get(x["symbol"], "outside NIFTY 500"),
                         fundamentals=scores.get(x["symbol"]), rank=picks.get(x["symbol"]))
            df = pd.DataFrame(everything)
            st.markdown(table_html(df, sym_cols=["symbol"], num_fmt={"value": RS, "weight_pct": "{:.1f}%", "fundamentals": "{:.0f}", "rank": "{:.0f}"}),
                        unsafe_allow_html=True)
            big = [x["symbol"] for x in everything if x["weight_pct"] > BIG]
            if big:
                st.caption(f"More than {BIG:.0f}% of everything is in one stock: {', '.join(big)}.")
            st.caption("Fundamentals: score out of 100. Rank: place among the 20 strongest stocks of Momentum 500 today.")
            csv_download(df, "all_stocks")
            p.size_split(table_html, [("All stocks", everything, "value")], sizes)
    if stocks:
        with st.container(border=True, key="ov-card-all-groww"):
            p._title("Groww stocks", "", "var(--ov-purple)")
            df = pd.DataFrame([dict(symbol=x["symbol"], qty=x["qty"], invested=x["invested"], value=x["value"], pnl=x["value"] - x["invested"],
                                    pnl_pct=(x["value"] / x["invested"] - 1) * 100 if x["invested"] else None) for x in stocks]).sort_values("value", ascending=False)
            st.markdown(table_html(df, sym_cols=["symbol"], pnl_cols=["pnl", "pnl_pct"],
                                   num_fmt={"qty": "{:,.0f}", "invested": RS, "value": RS, "pnl": "{:+,.0f}", "pnl_pct": "{:+.1f}%"}), unsafe_allow_html=True)
            old = [x["symbol"] for x in stocks if not x["live"]]
            if old:
                st.caption(f"Valued at the price in the file, not today's: {', '.join(old)}.")
    if funds:
        with st.container(border=True, key="ov-card-all-funds"):
            p._title("Groww mutual funds", "", "var(--ov-purple)")
            df = pd.DataFrame([dict(fund=x["name"], category=x.get("sub") or x.get("category") or "", invested=x["invested"], value=x["value"],
                                    pnl=x["value"] - x["invested"], pnl_pct=(x["value"] / x["invested"] - 1) * 100 if x["invested"] else None)
                               for x in funds]).sort_values("value", ascending=False)
            st.markdown(table_html(df, pnl_cols=["pnl", "pnl_pct"], num_fmt={"invested": RS, "value": RS, "pnl": "{:+,.0f}", "pnl_pct": "{:+.1f}%"}),
                        unsafe_allow_html=True)
            st.caption("Fund values are those of the file. Add a newer file to renew them.")

    with st.expander("Add or renew Groww holdings", expanded=not saved):
        st.markdown("In Groww, open your profile, then **Reports**, and download the holdings statements for **Stocks** and **Mutual Funds**. "
                    "Add the files here. A new file replaces the older one of the same kind. Nothing is sent to Groww, and nothing is bought or sold there.")
        files = st.file_uploader("Groww files", type=["xlsx", "csv"], accept_multiple_files=True, key="groww_files")
        if files and st.button("Save", type="primary", key="groww_save"):
            try:
                read = [groww.read_file(f.name, f.getvalue()) for f in files]
                if len({r["kind"] for r in read}) < len(read):
                    raise ValueError("Two files of the same kind. Add one for stocks and one for mutual funds.")
                for r in read:
                    groww.save(r)
                st.rerun()
            except Exception as e:
                st.error(f"Not saved. {e}")
        if saved and st.button("Remove the Groww holdings from this page", key="groww_remove"):
            groww.remove()
            st.rerun()
