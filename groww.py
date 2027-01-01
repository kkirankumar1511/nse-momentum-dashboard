"""Holdings kept at Groww, read from the holdings files the user downloads there. Read only: no login and no orders."""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re

PATH = os.path.join("cache", "outside", "groww.json")
NSE_LIST = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"   # every NSE stock with its ISIN

# our name: (words that must all be in the column heading, words that must not)
STOCK = {"isin": ("isin", ""), "name": ("name", ""), "qty": ("quantity", ""), "avg": ("average price|avg price|average buy|avg buy|buy price", ""),
         "invested": ("buy value|invested", ""), "price": ("closing price|current price|market price|ltp", ""),
         "value": ("closing value|current value|market value", "")}
FUND = {"name": ("scheme name|fund name", ""), "category": ("category", "sub"), "sub": ("sub category|subcategory", ""),
        "qty": ("units", ""), "invested": ("invested", ""), "value": ("current value|market value", ""), "xirr": ("xirr", "")}


def _clean(x) -> str:
    return re.sub(r"[^a-z]+", " ", str(x if x is not None else "").lower()).strip()


def _num(x) -> float | None:
    t = re.sub(r"[₹,%\s]|rs\.?", "", str(x if x is not None else ""), flags=re.I)
    try:
        n = float(t)
    except ValueError:
        return None
    return n if n == n else None


def _columns(row, names) -> dict[str, int]:
    heads, out = [_clean(c) for c in row], {}
    for k, (any_of, none_of) in names.items():
        for i, h in enumerate(heads):
            if i not in out.values() and any(w in h for w in any_of.split("|")) and not (none_of and none_of in h):
                out[k] = i
                break
    return out


def _sheets(name: str, data: bytes) -> list[list[list]]:
    if name.lower().endswith(".csv"):
        return [list(csv.reader(io.StringIO(data.decode("utf-8-sig", "replace"))))]
    import openpyxl
    book = openpyxl.load_workbook(io.BytesIO(data), read_only=False, data_only=True)
    return [[list(r) for r in w.iter_rows(values_only=True)] for w in book.worksheets]


def _as_of(rows) -> str | None:
    for r in rows:
        for c in r:
            if isinstance(c, (dt.date, dt.datetime)):
                return f"{c:%Y-%m-%d}"
            m = re.search(r"(\d{4})-(\d\d)-(\d\d)|(\d\d)-(\d\d)-(\d{4})", str(c or "").replace("/", "-"))
            if m:
                g = m.groups()
                return "-".join(g[:3]) if g[0] else f"{g[5]}-{g[4]}-{g[3]}"
    return None


def read_file(name: str, data: bytes) -> dict:
    """{kind: stocks or funds, as_of, rows}. Raises ValueError when the file is not a holdings file."""
    for rows in _sheets(name, data):
        for i, row in enumerate(rows):
            for kind, names, need in (("stocks", STOCK, ("isin", "qty", "invested")), ("funds", FUND, ("name", "qty", "invested", "value"))):
                c = _columns(row, names)
                if not all(k in c for k in need):
                    continue
                out, bad = [], 0
                for r in rows[i + 1:]:
                    get = lambda k: r[c[k]] if k in c and c[k] < len(r) else None
                    label = str(get("isin") if kind == "stocks" else get("name") or "").strip()
                    if kind == "stocks" and not re.fullmatch(r"IN[A-Z0-9]{10}", label):
                        continue
                    x = {k: str(get(k) or "").strip() if k in ("isin", "name", "category", "sub") else _num(get(k)) for k in c}
                    if not label or not x["qty"]:
                        continue
                    if x.get("value") is None and x.get("price") is not None:
                        x["value"] = x["price"] * x["qty"]
                    if x.get("value") is None or x["invested"] is None:
                        bad += 1
                        continue
                    out.append(x)
                if bad:
                    raise ValueError(f"{bad} rows have no value, so nothing was saved.")
                if out:
                    return dict(kind=kind, as_of=_as_of(rows[:i]), rows=out)
    raise ValueError("No holdings found in this file. Use the Stocks or Mutual Funds holdings statement from Groww's Reports.")


def nse_symbols() -> dict[str, str]:
    """{ISIN: NSE symbol}"""
    import requests
    r = requests.get(NSE_LIST, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    r.raise_for_status()
    return {x[" ISIN NUMBER"].strip(): x["SYMBOL"].strip() for x in csv.DictReader(io.StringIO(r.text))}


def load() -> dict:
    try:
        with open(PATH, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save(new: dict, symbols: dict[str, str] | None = None) -> None:
    """Replaces the saved stocks or funds with this file's."""
    if new["kind"] == "stocks":
        symbols = nse_symbols() if symbols is None else symbols
        for x in new["rows"]:
            x["symbol"] = symbols.get(x["isin"])
    d = {**load(), new["kind"]: dict(as_of=new["as_of"] or f"{dt.date.today()}", rows=new["rows"])}
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    with open(PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(PATH + ".tmp", PATH)


def remove() -> None:
    if os.path.exists(PATH):
        os.remove(PATH)
