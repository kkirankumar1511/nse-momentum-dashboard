"""Real orders for the NIFTY 500 momentum strategy. Every order needs a click on the
Momentum 500 page; nothing here runs on a schedule.

Orders are the difference between the real account and the strategy's target
quantities, worked out again from fresh holdings each time. Running it twice, or
after a missed day, therefore cannot buy or sell anything a second time."""
from __future__ import annotations

import datetime as dt
import json
import threading

import config
import kite_client
import live_rebalance as lr
import momentum_paper as mp
import nse_holidays
import state_db

KEY = "momentum500_live_enabled"
OPEN, LAST = dt.time(9, 15), dt.time(15, 20)
SPLIT_GAP = 0.20      # a price this far from the plan may be a split or bonus: do not trade it
CASH_MARGIN = 1.005   # leave room for the price moving while orders go in
FINAL = {"COMPLETE", "REJECTED", "CANCELLED"}
_LOCK = threading.Lock()


def enabled() -> bool:
    """Read from the database, so every process sees a change at once."""
    return bool(state_db.get_strategy_value(KEY, False))


def old_auto_on() -> bool:
    return bool(state_db.get_strategy_value("auto_execute_trades", False))


def set_enabled(on: bool) -> None:
    if on and old_auto_on():
        raise ValueError("Turn off \"Auto-execute sells/buys/top-ups\" in Admin first.")
    state_db.update_strategy_config({KEY: bool(on)})
    config.STRATEGY[KEY] = bool(on)


def real_quantities() -> dict[str, int]:
    """Shares owned now, including those bought today or not yet settled. The cash fund is left out."""
    out: dict[str, int] = {}
    hold, pos = kite_client.get_holdings(), kite_client.get_positions()
    if not hold.empty:
        for r in hold.to_dict("records"):
            q = int(r.get("quantity") or 0) + int(r.get("t1_quantity") or 0)
            out[r["tradingsymbol"]] = out.get(r["tradingsymbol"], 0) + q
    if not pos.empty:
        for r in pos.to_dict("records"):
            if r.get("product") == "CNC" and int(r["quantity"]) > 0:   # a sale is already taken off holdings
                out[r["tradingsymbol"]] = out.get(r["tradingsymbol"], 0) + int(r["quantity"])
    out.pop(config.STRATEGY.get("cash_sweep_symbol", "LIQUIDCASE"), None)
    return {s: q for s, q in out.items() if q > 0}


def open_orders() -> list[str]:
    o = kite_client.get_orders()
    if o.empty:
        return []
    o = o[(o["product"] == "CNC") & ~o["status"].isin(FINAL)]
    return sorted(set(o["tradingsymbol"]))


def spendable() -> float:
    """Cash plus what the cash fund would bring."""
    cash = lr.cash_available_for_swing(kite_client.get_margins()["equity"]["available"]["live_balance"])
    if config.STRATEGY.get("cash_sweep_enabled", False):
        cash += lr.get_cash_sweep_holding()[1]
    return float(cash)


def prices(symbols: list[str]) -> dict[str, float]:
    """Live prices; a stock without one is left out instead of failing the rest."""
    if not symbols:
        return {}
    q = kite_client.get_kite().ltp([f"NSE:{s}" for s in symbols])
    return {k.split(":", 1)[1]: float(x["last_price"]) for k, x in q.items() if x.get("last_price")}


def stop_orders() -> set[str]:
    """Stocks with a stop order (GTT) waiting in Zerodha."""
    return {g["condition"].get("tradingsymbol") for g in kite_client.get_active_gtts().to_dict("records")
            if g.get("status", "active") == "active"}


def compare(v: dict, real: dict[str, int]) -> dict:
    """Real account against the strategy: {"orders": [...], "others": [...], "matched": n}.
    others = stocks the strategy has never traded, such as those of the old strategy."""
    targets = {s: int(q) for s, q in v["targets"].items()}
    ours = set(targets) | set(v["ours"]) | {h["symbol"] for h in v["holdings"]}
    why = {o["symbol"]: o["reason"] for o in v["orders"]}
    orders = []
    for s in sorted(ours):
        d = targets.get(s, 0) - real.get(s, 0)
        if d:
            orders.append(dict(action="BUY" if d > 0 else "SELL", symbol=s, qty=abs(d), have=real.get(s, 0),
                               target=targets.get(s, 0), reason=why.get(s, "Catch up with the strategy")))
    return dict(orders=orders, others=sorted(s for s in real if s not in ours),
                matched=sum(real.get(s, 0) == q for s, q in targets.items()))


def price_and_fit(rows: list[dict], ltp: dict[str, float], plan_px: dict[str, float], cash: float) -> list[dict]:
    """Adds live price, amount and a note. Buys are cut to the cash there is, biggest first."""
    out = []
    for r in rows:
        p = ltp.get(r["symbol"])
        r = {**r, "price": p, "note": ""}
        ref = plan_px.get(r["symbol"])
        if not p:
            r.update(qty=0, note="No live price")
        elif ref and abs(p / ref - 1) > SPLIT_GAP:
            r.update(qty=0, note=f"Price moved {(p / ref - 1) * 100:+.0f}% since the plan. Possible split: check first")
        r["amount"] = r["qty"] * (p or 0.0)
        out.append(r)
    sells = [r for r in out if r["action"] == "SELL"]
    buys = sorted((r for r in out if r["action"] == "BUY"), key=lambda r: -r["amount"])
    left = cash + sum(r["amount"] for r in sells) * 0.995
    for r in buys:
        if not r["qty"]:
            continue
        fit = min(r["qty"], int(max(left, 0) // (r["price"] * CASH_MARGIN)))
        if fit < r["qty"]:
            r["note"] = f"Only enough cash for {fit} of {r['qty']}"
            r.update(qty=fit, amount=fit * r["price"])
        left -= r["amount"] * CASH_MARGIN
    return sorted(sells, key=lambda r: -r["amount"]) + buys


def blockers(v: dict, now: dt.datetime) -> list[str]:
    """Why real orders cannot be placed now; empty when they can."""
    out = []
    if not enabled():
        out.append("Real orders are switched off.")
    if old_auto_on():
        out.append("The old strategy's auto-execute is on in Admin. Both must never trade the same money.")
    due = dt.date.fromisoformat(v["next_open"])
    if now.date() < due:
        out.append(f"These orders are for {due:%a} {due.day} {due:%b}, after 9:15 am.")
    elif now.date() > due:
        out.append("These orders are out of date. Press Update now first.")
    elif not nse_holidays.is_trading_day(now.date()) or not OPEN <= now.time() <= LAST:
        out.append("Orders can be placed from 9:15 am to 3:20 pm.")
    return out


def proposal(v: dict, sell_others: bool = False) -> dict:
    """Fresh comparison with prices. Reads the account, changes nothing."""
    real = real_quantities()
    c = compare(v, real)
    rows = list(c["orders"])
    if sell_others:
        rows += [dict(action="SELL", symbol=s, qty=real[s], have=real[s], target=0, reason="Not part of this strategy")
                 for s in c["others"]]
    ltp = prices([r["symbol"] for r in rows])
    plan_px = {**{h["symbol"]: h["price"] for h in v["holdings"]}, **{o["symbol"]: o["price"] for o in v["orders"]}}
    cash = spendable()
    return dict(rows=price_and_fit(rows, ltp, plan_px, cash), others={s: real[s] for s in c["others"]},
                matched=c["matched"], targets=len(v["targets"]), cash=cash, waiting=open_orders(),
                old_stops=sorted(stop_orders() & {s for s, q in v["targets"].items() if q and real.get(s)}))


def _book(r: dict, qty: int, price: float, stop: float) -> None:
    """Keeps the tradebook and ledger in step with a real fill."""
    if r["action"] == "SELL":
        state_db.sell_part(r["symbol"], qty, price, f"Momentum 500: {r['reason']}")
    elif r["symbol"] in state_db.get_open_positions():
        state_db.top_up_trade(r["symbol"], qty, price)
    else:
        pid = state_db.record_new_position(r["symbol"], price, qty, stop, None)
        state_db.record_trade_entry(r["symbol"], price, qty, stop,
                                    {"entry_reason": f"Momentum 500: {r['reason']}"}, position_id=pid)


def _drop_stop_orders(symbol: str) -> str:
    """Removes the old strategy's stop orders (GTT) for a stock being sold."""
    done = ""
    for g in kite_client.get_active_gtts().to_dict("records"):
        if g["condition"].get("tradingsymbol") == symbol:
            try:
                kite_client.delete_gtt(int(g["id"]))
                done = "old stop order removed"
            except Exception as e:
                done = f"remove its stop order (GTT) by hand: {e}"
    return done


def _place(rows, stops, log, progress, span) -> None:
    ids = {}
    for i, r in enumerate(rows):
        progress(f"{r['action']} {r['symbol']}", span[0] + (span[1] - span[0]) * i / max(len(rows), 1))
        e = dict(time=dt.datetime.now().isoformat(timespec="seconds"), action=r["action"], symbol=r["symbol"],
                 qty=r["qty"], filled=0, price=None, status="FAILED", order_id=None, note=r["note"], reason=r["reason"])
        log.append(e)
        try:
            if r["action"] == "SELL":
                e["note"] = _drop_stop_orders(r["symbol"]) or e["note"]
            e["order_id"] = str(kite_client.place_order(r["symbol"], r["qty"], r["action"]))
            e["status"] = "PLACED"
            ids[e["order_id"]] = (r, e)
        except Exception as x:
            e["note"] = str(x)[:200]
    fills = lr._fetch_order_fills(list(ids), wait_s=20)
    for oid, (r, e) in ids.items():
        f = fills.get(oid)
        if not f:
            e["note"] = "Could not read the result. Check Zerodha."
            continue
        e.update(status=f["status"], filled=f["filled_qty"], price=f["avg_price"] or None)
        if f["filled_qty"] > 0:
            try:
                _book(r, f["filled_qty"], f["avg_price"], stops.get(r["symbol"], 0.0))
            except Exception as x:   # the order is real; a tradebook problem must be seen, not hide it
                e["note"] = f"Filled, but not saved in the tradebook: {x}"


def _park() -> dict | None:
    sw = lr.sweep_idle_cash()
    return sw and dict(time=dt.datetime.now().isoformat(timespec="seconds"), action="CASH FUND", symbol=sw["symbol"],
                       qty=sw.get("qty", 0), filled=sw.get("qty", 0), price=sw.get("price"),
                       status="FAILED" if sw.get("error") else "PLACED", order_id=sw.get("order_id"),
                       note=sw.get("error", ""), reason="Park spare cash")


def park_cash(now=None) -> dict | None:
    """Button: put spare cash in the cash fund. None when there is too little."""
    t = now or dt.datetime.now()
    if not enabled() or old_auto_on() or not nse_holidays.is_trading_day(t.date()) or not OPEN <= t.time() <= LAST:
        raise RuntimeError("Only while real orders are on, from 9:15 am to 3:20 pm on a trading day.")
    e = _park()
    if e:
        with open(mp._path("live_orders.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(e) + "\n")
    return e


def execute(v: dict, expected: list[dict], sell_others: bool = False, progress_cb=None, now=None) -> list[dict]:
    """Places the orders the user just approved. Stops without trading if anything changed since."""
    progress = progress_cb or (lambda *_: None)
    if not _LOCK.acquire(blocking=False):
        raise RuntimeError("Orders are already being placed.")
    try:
        stop = blockers(v, now or dt.datetime.now())
        if stop:
            raise RuntimeError(" ".join(stop))
        p = proposal(v, sell_others)
        if p["waiting"]:
            raise RuntimeError(f"Orders still open in Zerodha for {', '.join(p['waiting'])}. Wait or cancel them first.")
        key = lambda rows: {(r["action"], r["symbol"]): r["qty"] for r in rows if r["qty"]}
        new, seen = key(p["rows"]), key(expected)
        # a buy may shrink because prices rose; it may never grow, and nothing new may appear
        if any(k not in seen or q > seen[k] or (k[0] == "SELL" and q != seen[k]) for k, q in new.items()):
            raise RuntimeError("Your account or the order list changed since you looked. Check it again and retry.")
        rows = [r for r in p["rows"] if r["qty"]]
        sells, buys = [r for r in rows if r["action"] == "SELL"], [r for r in rows if r["action"] == "BUY"]
        stops = v.get("stops", {})
        log: list[dict] = []
        try:
            for s in p["old_stops"]:   # this strategy decides on the close; a waiting stop could sell during the day
                note = _drop_stop_orders(s)
                log.append(dict(time=dt.datetime.now().isoformat(timespec="seconds"), action="STOP ORDER", symbol=s, qty=0,
                                filled=0, price=None, status="FAILED" if "by hand" in note else "REMOVED", order_id=None,
                                note=note, reason="Old strategy's stop order"))
            _place(sells, stops, log, progress, (0.0, 0.4))
            if buys:
                need = sum(r["amount"] for r in buys) * CASH_MARGIN
                progress("Getting cash ready", 0.45)
                sw = lr.ensure_cash_for_buys(need)
                if sw:
                    log.append(dict(time=dt.datetime.now().isoformat(timespec="seconds"), action="CASH FUND",
                                    symbol=sw["symbol"], qty=sw.get("qty", 0), filled=sw.get("qty", 0), price=sw.get("price"),
                                    status="FAILED" if sw.get("error") else "PLACED", order_id=sw.get("order_id"),
                                    note=sw.get("error", ""), reason="Release cash for buying"))
                have = lr.cash_available_for_swing(kite_client.get_margins()["equity"]["available"]["live_balance"])
                fit = []
                for r in buys:   # money from a failed or part-filled sale must not be spent
                    q = min(r["qty"], int(max(have, 0) // (r["price"] * CASH_MARGIN)))
                    if q < r["qty"]:
                        r = {**r, "note": f"Only enough cash for {q} of {r['qty']}"}
                    have -= q * r["price"] * CASH_MARGIN
                    if q:
                        fit.append({**r, "qty": q})
                    else:
                        log.append(dict(time=dt.datetime.now().isoformat(timespec="seconds"), action="BUY", symbol=r["symbol"],
                                        qty=r["qty"], filled=0, price=None, status="SKIPPED", order_id=None,
                                        note=r["note"], reason=r["reason"]))
                _place(fit, stops, log, progress, (0.5, 0.95))
            if all(e["status"] in FINAL | {"REMOVED", "SKIPPED", "FAILED"} for e in log if e["action"] != "CASH FUND"):
                e = _park()
                if e:
                    log.append(e)
        finally:
            if log:
                with open(mp._path("live_orders.jsonl"), "a", encoding="utf-8") as f:
                    f.writelines(json.dumps(e) + "\n" for e in log)
        return log
    finally:
        _LOCK.release()


def order_log(limit=200) -> list[dict]:
    try:
        with open(mp._path("live_orders.jsonl"), encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()][-limit:][::-1]
    except FileNotFoundError:
        return []
