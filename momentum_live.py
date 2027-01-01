"""Real orders for Momentum 500, Breakout and Value: approved by a click on the strategy's page or,
when automatic orders are on, by its morning job (momentum_live.py --auto [breakout | value]).

All share one Zerodha account. The shares of the side strategies (Breakout, Value) are counted in
state_db.strategy_holdings and their cash is the money given to them plus and minus their own orders;
everything else is Momentum 500's.

Orders are the difference between the real account and the strategy's target
quantities, worked out again from fresh holdings each time. Running it twice, or
after a missed day, therefore cannot buy or sell anything a second time."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import threading
import time
from dataclasses import dataclass

import breakout_paper as bp
import config
import kite_client
import live_rebalance as lr
import momentum_paper as mp
import nse_holidays
import state_db
import value_paper as vp

KEY = "momentum500_live_enabled"
AUTO = "momentum500_auto_orders"
MOVES = "strategy_moves"
OPEN, LAST = dt.time(9, 15), dt.time(15, 20)
SPLIT_GAP = 0.20      # a price this far from the plan may be a split or bonus: do not trade it
CASH_MARGIN = 1.005   # leave room for the price moving while orders go in
FINAL = {"COMPLETE", "REJECTED", "CANCELLED"}
FILL_WAIT = 20        # seconds to wait for a market order to fill
AUTO_UNTIL = dt.time(15, 0)
MAX_BUY = 0.15        # automatic orders: one buy above this share of the portfolio is held back
NEW_MONEY = 500.0     # unexplained cash below this is charges and rounding
MAX_FUND_MOVE = 0.02  # a cash fund gain above this share between two checks is a split or a wrong price
TRADE_COST = 0.0012   # taxes and charges per side, share of the amount
RETRY_DAYS = 7        # automatic orders: how long an unfilled order is tried again
_LOCK = threading.Lock()


@dataclass(frozen=True)
class Strategy:
    id: str         # name in the database and in state files
    name: str
    key: str        # setting: real orders on
    auto: str       # setting: orders without a click
    job: str        # name in the job log

    def path(self, name: str) -> str:
        return {"breakout": bp, "value": vp}.get(self.id, mp)._path(name)

    @property
    def deposits(self) -> str:      # key in Momentum 500's state file
        return "deposits" if self is M500 else f"{self.id}_deposits"

    @property
    def share(self) -> str:         # setting: percent of new money (side strategies only)
        return f"{self.id}_new_money_pct"


M500 = Strategy("momentum500", "Momentum 500", KEY, AUTO, "momentum_500_orders")
BRK = Strategy("breakout", "Breakout", "breakout_live_enabled", "breakout_auto_orders", "breakout_orders")
VAL = Strategy("value", "Value", "value_live_enabled", "value_auto_orders", "value_orders")
SIDES = (BRK, VAL)
ALL = (M500, *SIDES)
BY_ID = {s.id: s for s in ALL}


@contextlib.contextmanager
def _only_one():
    """One set of orders at a time, across the dashboard and the morning jobs."""
    busy = RuntimeError("Orders are already being placed.")
    if not _LOCK.acquire(blocking=False):
        raise busy
    try:
        os.makedirs(mp.DIR, exist_ok=True)
        with open(mp._path("orders.lock"), "a+") as f:   # closing the file, or a crash, frees the lock
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise busy from None
            yield
    finally:
        _LOCK.release()


def enabled(st: Strategy = M500) -> bool:
    """Read from the database, so every process sees a change at once."""
    return bool(state_db.get_strategy_value(st.key, False))


def old_auto_on() -> bool:
    """The old strategy trades by itself. Never true while it is hidden: its scan then does nothing."""
    return bool(state_db.get_strategy_value("auto_execute_trades", False) and state_db.get_strategy_value("old_strategy_shown", False))


def auto_on(st: Strategy = M500) -> bool:
    return enabled(st) and bool(state_db.get_strategy_value(st.auto, False))


def set_auto(on: bool, st: Strategy = M500) -> None:
    state_db.update_strategy_config({st.auto: bool(on)})
    config.STRATEGY[st.auto] = bool(on)


def set_enabled(on: bool, st: Strategy = M500) -> None:
    if on and old_auto_on():
        raise ValueError("Turn off \"Auto-execute sells/buys/top-ups\" in Admin first.")
    state_db.update_strategy_config({st.key: bool(on)})
    config.STRATEGY[st.key] = bool(on)


def real_quantities() -> dict[str, int]:
    """Shares owned now, including those bought today or not yet settled. The cash fund is left out."""
    out: dict[str, int] = {}
    hold, pos = kite_client.get_holdings(), kite_client.get_positions()
    if not hold.empty:
        for r in hold.to_dict("records"):
            q = int(r.get("quantity") or 0)   # kite_client.get_holdings() has already added unsettled (T1) shares
            out[r["tradingsymbol"]] = out.get(r["tradingsymbol"], 0) + q
    if not pos.empty:
        for r in pos.to_dict("records"):
            if r.get("product") == "CNC" and int(r["quantity"]) > 0:   # a sale is already taken off holdings
                out[r["tradingsymbol"]] = out.get(r["tradingsymbol"], 0) + int(r["quantity"])
    out.pop(config.STRATEGY.get("cash_sweep_symbol", "LIQUIDCASE"), None)
    return {s: q for s, q in out.items() if q > 0}


def own_quantities(st: Strategy, real: dict[str, int] | None = None) -> dict[str, int]:
    """The shares in the account that belong to this strategy."""
    left = dict(real_quantities() if real is None else real)
    for side in SIDES:
        own = {s: min(q, left.get(s, 0)) for s, q in state_db.get_strategy_holdings(side.id).items()}
        if side is st:
            break
        for s, q in own.items():
            left[s] = left.get(s, 0) - q
    else:
        own = left
    return {s: q for s, q in own.items() if q > 0}


def booked_quantities(st: Strategy) -> dict[str, int]:
    """Shares this strategy should own by the tradebook. Any difference between the account and the
    tradebook shows up for every strategy, so none trades that stock by itself."""
    real = real_quantities()
    book = {s: int(p["qty"]) for s, p in state_db.get_open_positions().items()}
    own = own_quantities(st, real)
    return {s: own.get(s, 0) - real.get(s, 0) + book.get(s, 0) for s in set(real) | set(book)}


def side_cash(st: Strategy, state: dict | None = None) -> float:
    """A side strategy's money that is not in shares: what it was given, less its buys, plus its sales."""
    try:
        given = sum(((state or mp.load_state()).get(st.deposits) or {}).values())
    except FileNotFoundError:
        given = 0.0
    return max(0.0, given + sum(order_cash(order_log(5000, st)).values()))


def money_for(st: Strategy, state: dict | None = None) -> float:
    total = spendable()
    if st is M500:
        return max(0.0, total - sum(side_cash(s, state) for s in SIDES))
    return min(total, side_cash(st, state))


def keep_free(day: dt.date | None = None) -> float:
    """Cash the cash fund must leave alone: what every strategy still has to buy today. Units bought this
    morning cannot be sold again today, so one strategy must not park the money the other is about to use."""
    need = 0.0
    for st in ALL:
        try:
            v = _view(st) if enabled(st) else None
        except FileNotFoundError:
            continue
        if v and v["next_open"] == str(day or dt.date.today()) and v["targets"]:
            own = own_quantities(st)
            need += sum(max(0, q - own.get(s, 0)) * v["prices"].get(s, 0.0) for s, q in v["targets"].items())
    return need * 1.03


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
        r = {**r, "price": p, "note": "", "wanted": r["qty"]}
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


def blockers(v: dict, now: dt.datetime, st: Strategy = M500) -> list[str]:
    """Why real orders cannot be placed now; empty when they can."""
    out = []
    if not enabled(st):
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


def proposal(v: dict, sell_others: bool = False, select=None, st: Strategy = M500) -> dict:
    """Fresh comparison with prices. Reads the account, changes nothing.
    select(rows, real) can narrow the orders down (automatic mode)."""
    real = own_quantities(st)
    c = compare(v, real)
    rows = list(c["orders"])
    if sell_others:
        rows += [dict(action="SELL", symbol=s, qty=real[s], have=real[s], target=0, reason="Not part of this strategy")
                 for s in c["others"]]
    if select:
        rows = select(rows, real)
    ltp = prices([r["symbol"] for r in rows])
    plan_px = {**{h["symbol"]: h["price"] for h in v["holdings"]}, **{o["symbol"]: o["price"] for o in v["orders"]}}
    cash = money_for(st)
    return dict(rows=price_and_fit(rows, ltp, plan_px, cash), others={s: real[s] for s in c["others"]},
                matched=c["matched"], targets=len(v["targets"]), cash=cash, waiting=open_orders(),
                old_stops=sorted(stop_orders() & {s for s, q in v["targets"].items() if q and real.get(s)}))


def _book(r: dict, qty: int, price: float, stop: float, st: Strategy = M500) -> None:
    """Keeps the tradebook and ledger in step with a real fill."""
    if st is not M500:
        own = state_db.get_strategy_holdings(st.id).get(r["symbol"], 0)
        state_db.set_strategy_holding(st.id, r["symbol"], own + (qty if r["action"] == "BUY" else -qty))
    if r["action"] == "SELL":
        state_db.sell_part(r["symbol"], qty, price, f"{st.name}: {r['reason']}")
    elif r["symbol"] in state_db.get_open_positions():
        state_db.top_up_trade(r["symbol"], qty, price)
    else:
        pid = state_db.record_new_position(r["symbol"], price, qty, stop, None)
        state_db.record_trade_entry(r["symbol"], price, qty, stop,
                                    {"entry_reason": f"{st.name}: {r['reason']}"}, position_id=pid)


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


def _place(rows, stops, log, progress, span, st: Strategy = M500) -> None:
    ids = {}
    for i, r in enumerate(rows):
        progress(f"{r['action']} {r['symbol']}", span[0] + (span[1] - span[0]) * i / max(len(rows), 1))
        e = dict(time=dt.datetime.now().isoformat(timespec="seconds"), action=r["action"], symbol=r["symbol"],
                 qty=r["qty"], wanted=r["wanted"], filled=0, price=None, status="FAILED", order_id=None, note=r["note"],
                 reason=r["reason"])
        log.append(e)
        try:
            if r["action"] == "SELL":
                e["note"] = _drop_stop_orders(r["symbol"]) or e["note"]
            e["order_id"] = str(kite_client.place_order(r["symbol"], r["qty"], r["action"]))
            e["status"] = "PLACED"
            ids[e["order_id"]] = (r, e)
        except Exception as x:
            e["note"] = str(x)[:200]
    fills = lr._fetch_order_fills(list(ids), wait_s=FILL_WAIT)
    for oid, (r, e) in ids.items():
        f = fills.get(oid)
        if not f:
            e["note"] = "Could not read the result. Check Zerodha."
            continue
        e.update(status=f["status"], filled=f["filled_qty"], price=f["avg_price"] or None)
        if f["filled_qty"] > 0:
            try:
                _book(r, f["filled_qty"], f["avg_price"], stops.get(r["symbol"], 0.0), st)
            except Exception as x:   # the order is real; a tradebook problem must be seen, not hide it
                e["note"] = f"Filled, but not saved in the tradebook: {x}"


def buying_may_follow(day: dt.date) -> bool:
    """True when the next trading day can bring buys. Cash fund units bought today could
    not be turned back into usable cash by then."""
    return day == mp.week_check(day) or mp.next_trading_day(day).month != day.month


def _save_log(entries: list[dict], st: Strategy = M500) -> None:
    if entries:
        with open(st.path("live_orders.jsonl"), "a", encoding="utf-8") as f:
            f.writelines(json.dumps(e) + "\n" for e in entries)


def _park(day: dt.date | None = None) -> dict | None:
    if buying_may_follow(day or dt.date.today()):
        return None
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
    e = _park(t.date())
    if e:
        _save_log([e])
    return e


def execute(v: dict, expected: list[dict] | None, sell_others: bool = False, progress_cb=None, now=None,
            select=None, st: Strategy = M500) -> list[dict]:
    """Places the orders the user just approved (expected), or in automatic mode those that
    select() lets through. Stops without trading if anything changed since the user looked."""
    progress = progress_cb or (lambda *_: None)
    with _only_one():
        stop = blockers(v, now or dt.datetime.now(), st)
        if stop:
            raise RuntimeError(" ".join(stop))
        p = proposal(v, sell_others, select, st)
        if p["waiting"]:
            raise RuntimeError(f"Orders still open in Zerodha for {', '.join(p['waiting'])}. Wait or cancel them first.")
        key = lambda rows: {(r["action"], r["symbol"]): r["qty"] for r in rows if r["qty"]}
        new = key(p["rows"])
        seen = new if expected is None else key(expected)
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
            _place(sells, stops, log, progress, (0.0, 0.4), st)
            if buys:
                need = sum(r["amount"] for r in buys) * CASH_MARGIN
                progress("Getting cash ready", 0.45)
                sw = lr.ensure_cash_for_buys(need)
                if sw:
                    log.append(dict(time=dt.datetime.now().isoformat(timespec="seconds"), action="CASH FUND",
                                    symbol=sw["symbol"], qty=sw.get("qty", 0), filled=sw.get("qty", 0), price=sw.get("price"),
                                    status="FAILED" if sw.get("error") else "PLACED", order_id=sw.get("order_id"),
                                    note=sw.get("error", ""), reason="Release cash for buying"))
                lr.wait_for_cash(need)   # sale money can take a moment to show up
                have = lr.cash_available_for_swing(kite_client.get_margins()["equity"]["available"]["live_balance"])
                if st is not M500 or any(side_cash(s) for s in SIDES):   # never spend another strategy's money
                    have = min(have, p["cash"] + sum(e["filled"] * (e["price"] or 0) * (1 - TRADE_COST)
                                                     for e in log if e["action"] == "SELL"))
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
                                        qty=r["qty"], wanted=r["wanted"], filled=0, price=None, status="SKIPPED", order_id=None,
                                        note=r["note"], reason=r["reason"]))
                _place(fit, stops, log, progress, (0.5, 0.95), st)
            if all(e["status"] in FINAL | {"REMOVED", "SKIPPED", "FAILED"} for e in log if e["action"] != "CASH FUND"):
                e = _park((now or dt.datetime.now()).date())
                if e:
                    log.append(e)
        finally:
            _save_log(log, st)
        return log


def order_log(limit=200, st: Strategy = M500) -> list[dict]:
    try:
        with open(st.path("live_orders.jsonl"), encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()][-limit:][::-1]
    except FileNotFoundError:
        return []


# ---------------------------------------------------------------- new money

def order_cash(log: list[dict]) -> dict[str, float]:
    """{order id: cash it brought (+) or used (-)}. log is newest first; the newest line of an order counts."""
    out = {}
    for e in log:
        if e["action"] in ("BUY", "SELL") and e["order_id"] and e["order_id"] not in out:
            amount = e["filled"] * (e["price"] or 0.0)
            out[e["order_id"]] = amount * (1 - TRADE_COST) - (mp.SELL_FEE if amount else 0) if e["action"] == "SELL" else -amount * (1 + TRADE_COST)
    return out


def find_new_money(state: dict, nxt: dt.date, now: dt.datetime) -> str | None:
    """Evening check: cash in Zerodha that the strategies' own orders do not explain is money the user
    added. Any amount, any day. Saved from the next trading day, and in the ledger. A side strategy's
    chosen share goes to its own deposits; the rest, and all withdrawals, to state["deposits"].
    Cash that is missing must stay missing for 3 evenings: sale money can arrive a day late."""
    if not any(enabled(s) for s in ALL) or now.time() < mp.CLOSE_READY or now.date() >= nxt:
        return None
    if open_orders():
        return "Orders are still open in Zerodha, so new money was not checked."
    have, flows = spendable(), {k: a for s in ALL for k, a in order_cash(order_log(5000, s)).items()}
    m = state.get("money")
    if m is None:
        state["money"] = dict(expected=have, done=flows, low=0, day=str(now.date()), fund=_fund_now(state, have))
        return None
    old, fund = m.get("fund"), _fund_now(state, have)
    gain = fund_gain(old, fund)
    m = dict(m, expected=m["expected"] + sum(flows.values()) - sum(m["done"].values()) + gain, done=flows, fund=fund)
    _credit_gain(state, nxt, gain, old)
    state["money"] = m
    extra = have - m["expected"]
    if abs(extra) < NEW_MONEY:
        m.update(low=0, day=str(now.date()))
        return None
    if extra < 0:
        if m["day"] != str(now.date()) or not m["low"]:
            m.update(low=m["low"] + 1, day=str(now.date()))
        if m["low"] < 3:
            return f"Rs.{-extra:,.0f} less cash than expected. Counted as taken out if still missing after 3 evenings."
    else:
        real = real_quantities()
        gone = [s for s, p in state_db.get_open_positions().items() if real.get(s, 0) < int(p["qty"])]
        if gone:
            return (f"Rs.{extra:,.0f} extra cash found, but fewer shares than expected of {', '.join(gone)}. "
                    "Not counted as new money until this is cleared up.")
    m.update(expected=have, low=0, day=str(now.date()))
    parts = {s: round(extra * p / 100, 2) for s, p in new_money_shares().items()} if extra > 0 else {}
    _credit(state, nxt, M500, round(extra - sum(parts.values()), 2))
    for s, part in parts.items():
        _credit(state, nxt, s, part)
    since = now.date() - dt.timedelta(days=7)
    if not any(d >= since and abs(a - extra) <= max(NEW_MONEY, abs(extra) * 0.02) for d, a in state_db.get_capital_flows()):
        state_db.record_cash_flow(str(now.date()), round(extra, 2), "Found in the evening check: money " + ("added" if extra > 0 else "taken out"))
    return None


def _fund_now(state: dict, have: float) -> dict:
    """Tonight's cash fund units and price, and whose cash it is. The next evening measures the gain from here."""
    qty, worth = lr.get_cash_sweep_holding() if config.STRATEGY.get("cash_sweep_enabled", False) else (0, 0.0)
    cash = {s.id: side_cash(s, state) for s in SIDES}
    return dict(qty=qty, worth=worth, log=len(state_db.get_cash_sweep_log()),
                cash={M500.id: max(0.0, have - sum(cash.values())), **cash})


def fund_gain(old: dict | None, fund: dict) -> float:
    """What the cash fund earned between two evening checks. Interest, not money the user added."""
    if not old:
        return 0.0
    qty, worth = fund["qty"], fund["worth"]
    new = state_db.get_cash_sweep_log().head(max(0, fund["log"] - old["log"]))      # newest first
    side = new["action"].map({"buy": 1, "sell": -1}).fillna(0) if len(new) else 0
    if len(new) and old["qty"] + int((side * new["qty"]).sum()) == qty:
        gain = worth - old["worth"] - float((side * new["amount"]).sum())
    else:       # nothing traded, or units traded by hand: only those held all the time
        gain = min(qty, old["qty"]) * (worth / qty - old["worth"] / old["qty"]) if qty and old["qty"] else 0.0
    most = MAX_FUND_MOVE * max(worth, old["worth"])
    return round(gain, 2) if abs(gain) <= most else 0.0     # more than that is a split or a wrong price


def _credit_gain(state: dict, nxt: dt.date, gain: float, old: dict | None) -> None:
    """Shares the cash fund's gain by whose cash was in it. It joins each strategy's cash like a deposit, and is
    remembered in state["fund_gain"] so that the pages show it as profit (mp.gain_is_profit)."""
    total = sum((old or {}).get("cash", {}).values())
    if not gain:
        return
    parts = {s: round(gain * old["cash"].get(s.id, 0.0) / total, 2) if total > 0 else 0.0 for s in SIDES}
    parts[M500] = round(gain - sum(parts.values()), 2)
    for s, part in parts.items():
        if part:
            _credit(state, nxt, s, part)
            mine = state.setdefault("fund_gain", {}).setdefault(s.id, {})
            mine[str(nxt)] = round(mine.get(str(nxt), 0.0) + part, 2)


def _credit(state: dict, nxt: dt.date, st: Strategy, amount: float) -> None:
    if amount:
        dep = state.setdefault(st.deposits, {})
        dep[str(nxt)] = round(dep.get(str(nxt), 0.0) + amount, 2)


def new_money_shares() -> dict[Strategy, float]:
    """Percent of newly added money for each side strategy. While one is switched off its part waits as cash. Never above 100 in all."""
    out, left = {}, 100.0
    for s in SIDES:
        want = float(state_db.get_strategy_value(s.share, 0) or 0)
        out[s] = min(left, max(0.0, want))
        left -= out[s]
    return out


def planned_moves(state: dict | None = None) -> list[dict]:
    """Moves asked for and not done yet."""
    done = {d["id"] for d in (state or {}).get("moves_done", [])}
    return [m for m in state_db.get_strategy_value(MOVES, []) or [] if m["id"] not in done]


def ends(m: dict) -> tuple[Strategy, Strategy]:
    """(from, to) of a saved move. Moves saved before Value existed name only the receiver."""
    to = BY_ID[m["to"]]
    return BY_ID[m.get("from") or ("momentum500" if to is BRK else "breakout")], to


def free_to_move(source: Strategy, state: dict | None = None) -> float:
    """Cash of a strategy that no planned move has taken yet."""
    return money_for(source, state) - sum(m["amount"] for m in planned_moves(state) if ends(m)[0] is source)


def plan_move(to: Strategy, amount: float, state: dict | None = None, source: Strategy | None = None) -> None:
    """Asks the next evening update to move money from `source` (Momentum 500, or Breakout when it receives) to this one."""
    source = source or (BRK if to is M500 else M500)
    if source is to:
        raise ValueError("Choose two different portfolios.")
    state_db.update_strategy_config({MOVES: planned_moves(state) + [
        dict(id=dt.datetime.now().isoformat(), **{"from": source.id}, to=to.id, amount=round(float(amount), 2))]})


def cancel_moves() -> None:
    state_db.update_strategy_config({MOVES: []})


def apply_moves(state: dict, nxt: dt.date, now: dt.datetime) -> list[str]:
    """Evening: moves planned money between the portfolios. Only cash not in shares can move. Finished
    moves are remembered in the state file, so one can never run twice."""
    todo, notes = planned_moves(state), []
    if not todo or now.time() < mp.CLOSE_READY or now.date() >= nxt:
        return notes
    if open_orders():
        return ["Orders are still open in Zerodha, so no money was moved between the strategies."]
    for m in todo:
        source, to = ends(m)
        amount = round(min(m["amount"], money_for(source, state)), 2)
        _credit(state, nxt, to, amount)
        _credit(state, nxt, source, -amount)
        state.setdefault("moves_done", []).append(dict(m, **{"from": source.id}, moved=amount, date=str(nxt)))
        if amount < m["amount"] - 1:
            notes.append(f"Only Rs.{amount:,.0f} of Rs.{m['amount']:,.0f} could be moved to {to.name}: there was no more free cash.")
    return notes


# ---------------------------------------------------------------- automatic mode

def shortfalls(log: list[dict], today: dt.date) -> dict[tuple[str, str], int]:
    """{(action, symbol): shares} still missing from the latest order for each stock.
    log is newest first, as order_log() returns it."""
    out, seen = {}, set()
    for e in log:
        if e["action"] not in ("BUY", "SELL") or e["symbol"] in seen:
            continue
        seen.add(e["symbol"])
        left = int(e.get("wanted", e["qty"])) - int(e["filled"])
        if left > 0 and (today - dt.date.fromisoformat(e["time"][:10])).days <= RETRY_DAYS:
            out[e["action"], e["symbol"]] = left
    return out


def auto_select(v: dict, booked: dict[str, int], short: dict, held_back: list[str]):
    """Which differences may trade without a click: today's orders and earlier unfilled ones, never
    more than their size, and only where the account agrees with the tradebook. The rest is reported.
    A split, a bonus or a trade made by hand therefore never sets off an order."""
    due = {(o["action"], o["symbol"]): o["qty"] for o in v["orders"]}

    def pick(rows, real):
        out = []
        for r in rows:
            s, k = r["symbol"], (r["action"], r["symbol"])
            allowed = due.get(k, 0) + short.get(k, 0)
            have, book = real.get(s, 0), booked.get(s, 0)
            why = ""
            if have != book:
                why = f"you own {have}, the tradebook says {book} (split, bonus or a trade by hand?)"
            elif any(n.startswith(f"{s}:") for n in v["notes"]):
                why = "possible split or bonus"
            elif not allowed:
                why = "not in today's orders"
            else:
                q = r["qty"] if r["action"] == "SELL" and r["target"] == 0 else min(r["qty"], allowed)
                if r["action"] == "BUY" and q * v["prices"].get(s, 0) > MAX_BUY * v["base"]:
                    why = "larger than 15% of the portfolio"
                else:
                    out.append({**r, "qty": q})
            if why:
                held_back.append(f"{r['action']} {s} {r['qty']}: {why}")
        return out
    return pick


def _say(x) -> None:
    print(f"{dt.datetime.now():%H:%M:%S} {x}", flush=True)


def _alert(title, body) -> None:
    _say(f"ALERT {title}: {body}")
    try:
        mp.push(title, body)
    except Exception as e:
        _say(f"alert not sent: {e}")


def _tell_once(held_back: list[str], st: Strategy = M500) -> None:
    """Held-back orders are reported when they change, not every morning."""
    path = st.path("held_back.json")
    try:
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        old = []
    if held_back and held_back != old:
        _alert(f"{st.name}: please check", "Not placed automatically:\n" + "\n".join(held_back)
               + f"\nOpen {st.name} and press Compare with my account.")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(held_back, f)


def _today(log: list[dict], since: str) -> list[dict]:
    """Newest line of each buy or sell order logged at or after `since`, newest first."""
    out, seen = [], set()
    for e in log:
        k = e["order_id"] or (e["time"], e["action"], e["symbol"])
        if e["action"] in ("BUY", "SELL") and e["time"] >= since and k not in seen:
            seen.add(k)
            out.append(e)
    return out


def _finish_open(stops: dict, clock, wait, st: Strategy = M500) -> None:
    """Follows today's orders that were still open and books what filled later."""
    todo = [e for e in _today(order_log(st=st), str(clock().date())) if e["order_id"] and e["status"] not in FINAL]
    while todo and clock().time() < dt.time(15, 25):
        fills = lr._fetch_order_fills([e["order_id"] for e in todo], wait_s=0)
        for e in list(todo):
            f = fills.get(e["order_id"])
            if f and f["status"] in FINAL:
                more = f["filled_qty"] - e["filled"]
                e.update(status=f["status"], filled=f["filled_qty"], price=f["avg_price"] or None, note="Finished later")
                if more > 0:
                    _book(e, more, f["avg_price"], stops.get(e["symbol"], 0.0), st)
                _save_log([e], st)
                todo.remove(e)
        if todo:
            wait(120)


def _view(st: Strategy = M500) -> dict:
    with open(st.path("view.json"), encoding="utf-8") as f:
        return json.load(f)


def auto_run(clock=dt.datetime.now, wait=time.sleep, st: Strategy = M500) -> str:
    """Morning job: waits for today's login, places today's orders, reports. Returns a summary."""
    told, runs, held_back, last, v = False, 0, [], "", None
    began = clock().isoformat(timespec="seconds")
    while clock().time() < AUTO_UNTIL and auto_on(st):   # switching it off also stops a waiting job
        v, today = _view(st), clock().date()
        try:
            kite = kite_client.get_kite()
            kite.profile()
        except Exception as e:
            _say(f"no Zerodha login yet: {type(e).__name__}")
            if not told and (v["orders"] or v["next_open"] < str(today)):
                _alert(f"{st.name}: login needed", "Log in to Zerodha. Today's orders start by themselves after that.")
                told = True
            wait(120)
            continue
        try:
            if v["next_open"] < str(today):   # last evening's update did not run
                _say("results are old, updating first")
                mp.update(kite)
                v = _view(st)
            _finish_open(v.get("stops", {}), clock, wait, st)
            lr.detect_corporate_actions()     # shows share-count changes on Positions & Trade
            held_back = []
            pick = auto_select(v, booked_quantities(st), shortfalls(order_log(st=st), today), held_back)
            new = execute(v, None, now=clock(), select=pick, st=st)
            last = ""
            runs += 1
            _finish_open(v.get("stops", {}), clock, wait, st)
            again = [e for e in new if e["action"] in ("BUY", "SELL") and e["status"] in ("FAILED", "REJECTED", "CANCELLED", "SKIPPED")]
            if not again or runs >= 3:
                break
            wait(60)
        except Exception as e:
            last = str(e) or type(e).__name__
            _say(f"will retry: {last}")
            wait(120)
    trades = _today(order_log(st=st), began)
    if v is None or (not trades and not runs):
        if not auto_on(st):
            return "Switched off while waiting"
        missed = [dict(time=clock().isoformat(timespec="seconds"), action=o["action"], symbol=o["symbol"], qty=o["qty"],
                       wanted=o["qty"], filled=0, price=None, status="MISSED", order_id=None, note=last or "No Zerodha login",
                       reason=o["reason"]) for o in (v or {}).get("orders", [])]
        _save_log(missed, st)     # tried again on the next trading day
        if missed or last:
            _alert(f"{st.name}: orders NOT placed", f"{len(missed)} orders were missed. {last or 'No Zerodha login before 3 pm.'} "
                   "They are tried again on the next trading day.")
        return f"{len(missed)} orders missed"
    latest, filled = {}, {}
    for e in trades:
        k = (e["action"], e["symbol"])
        latest.setdefault(k, e)
        filled[k] = filled.get(k, 0) + e["filled"]
    bad = [e for e in latest.values() if e["status"] != "COMPLETE"]
    if trades:
        body = [f"{a} {s} {q}" + (f" @ Rs.{latest[a, s]['price']:,.1f}" if latest[a, s]["price"] else "")
                for (a, s), q in filled.items() if q]
        body += [f"NOT DONE: {e['action']} {e['symbol']} {e['qty']} ({e['status']}) {e['note']}"[:120] for e in bad]
        body += [f"Problem: {last}"] if last else []
        body += [f"{e['symbol']}: {e['note']}" for e in latest.values() if "not saved" in e["note"]]
        _alert(f"{st.name}: {len(latest) - len(bad)} of {len(latest)} orders done", "\n".join(body))
    _tell_once(held_back, st)
    return f"{len(latest) - len(bad)} of {len(latest)} orders done, {len(held_back)} held back"


def main_auto(st: Strategy = M500) -> None:
    if not nse_holidays.is_trading_day(dt.date.today()):
        return _say("Skipping: holiday or weekend.")
    if not auto_on(st):
        return _say("Automatic orders are off.")
    with state_db.job_run(st.job, "scheduled") as jr:
        jr["summary"] = auto_run(st=st)
        _say(jr["summary"])


if __name__ == "__main__":
    import sys
    if "--auto" in sys.argv:
        main_auto(next((s for s in SIDES if s.id in sys.argv), M500))
    else:
        print("Usage: python momentum_live.py --auto [breakout | value]")
