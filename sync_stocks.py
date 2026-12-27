#!/usr/bin/env python3
"""
sync_stocks.py - refresh quotes.json for the FlowStateLab.si market ticker.

Stdlib only (no pip installs), so it runs as-is in GitHub Actions.

  * stocks: Yahoo Finance "most actives" screener (top 10 US stocks by day volume).
            If the screener fails, falls back to Yahoo's chart endpoint for a fixed
            AI/tech/market list, ranked by day volume.
            If every upstream fetch fails, the last good "stocks" array is kept.
  * crypto: CoinGecko top 10 by 24h volume (fallback copy; the site fetches CoinGecko
            live in the browser). If CoinGecko fails, the last good "crypto" array is kept.

Usage: python3 sync_stocks.py
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "quotes.json")
CT = ZoneInfo("America/Chicago")
UA = "Mozilla/5.0"  # Yahoo rate-limits (429) fuller browser UA strings from some hosts

SCREENER = ("https://query{n}.finance.yahoo.com/v1/finance/screener/predefined/saved"
            "?formatted=false&lang=en-US&region=US&scrIds=most_actives&count=25")
CHART = "https://query{n}.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=1d"
COINGECKO = ("https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&order=volume_desc"
             "&per_page=10&page=1&price_change_percentage=24h")

# Fallback universe if the most-actives screener is unavailable.
FALLBACK_SYMBOLS = ["NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "TSLA", "AMD",
                    "AVGO", "INTC", "PLTR", "TSM", "SPY", "QQQ", "ORCL", "NFLX"]

STOCKS_SOURCE = "Yahoo Finance most-actives screener (top 10 US stocks by day volume); change vs previous close"
STOCKS_SOURCE_FALLBACK = "Yahoo Finance chart quotes for a fixed AI/tech/market list, top 10 by day volume; change vs previous close"
CRYPTO_SOURCE = "CoinGecko /coins/markets, top 10 by 24h trading volume"


def log(msg):
    print(msg, file=sys.stderr)


def get_json(url, tries=3, timeout=20):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "application/json,text/plain,*/*",
                "Accept-Language": "en-US,en;q=0.9",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001 - any network/parse failure -> retry
            last = e
            code = getattr(e, "code", None)
            if i < tries - 1:
                time.sleep(2 * (i + 1) if code != 429 else 4 * (i + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {last}")


def num(v, digits=None):
    if isinstance(v, dict):  # formatted=true style {"raw": ..}
        v = v.get("raw")
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return round(f, digits) if digits is not None else f


def load_previous():
    try:
        with open(OUT, encoding="utf-8") as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def valid_rows(rows, n=10):
    out = []
    for r in rows or []:
        if isinstance(r, dict) and r.get("symbol") and isinstance(r.get("price"), (int, float)):
            out.append(r)
    return out[:n]


# ---------------------------------------------------------------- stocks
def screener_stocks():
    errors = []
    for n in (1, 2):
        try:
            d = get_json(SCREENER.format(n=n))
            quotes = d["finance"]["result"][0]["quotes"]
            rows = []
            for q in quotes:
                if q.get("quoteType") not in (None, "EQUITY", "ETF"):
                    continue
                price = num(q.get("regularMarketPrice"))
                if not q.get("symbol") or price is None:
                    continue
                rows.append({
                    "symbol": q["symbol"],
                    "name": (q.get("longName") or q.get("shortName") or q.get("displayName") or q["symbol"]).strip(),
                    "price": round(price, 4),
                    "changePct": num(q.get("regularMarketChangePercent"), 2),
                    "volume": int(num(q.get("regularMarketVolume")) or 0),
                    "marketState": q.get("marketState") or "CLOSED",
                })
            rows.sort(key=lambda r: r["volume"], reverse=True)
            if len(rows) >= 10:
                return rows[:10]
            errors.append(f"only {len(rows)} usable rows")
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
    raise RuntimeError("screener failed: " + "; ".join(errors))


def chart_quote(sym):
    errors = []
    for n in (1, 2):
        try:
            m = get_json(CHART.format(n=n, sym=sym), tries=2)["chart"]["result"][0]["meta"]
            price = num(m.get("regularMarketPrice"))
            if price is None:
                raise RuntimeError("no price")
            chg = num(m.get("regularMarketChangePercent"), 2)
            prev = num(m.get("chartPreviousClose")) or num(m.get("previousClose"))
            if chg is None and prev:
                chg = round((price - prev) / prev * 100, 2)
            state = "CLOSED"
            periods = m.get("currentTradingPeriod") or {}
            t = time.time()
            for name, label in (("pre", "PRE"), ("regular", "REGULAR"), ("post", "POST")):
                p = periods.get(name) or {}
                if p.get("start") and p.get("end") and p["start"] <= t < p["end"]:
                    state = label
            return {
                "symbol": m.get("symbol") or sym,
                "name": (m.get("longName") or m.get("shortName") or sym).strip(),
                "price": round(price, 4),
                "changePct": chg,
                "volume": int(num(m.get("regularMarketVolume")) or 0),
                "marketState": state,
            }
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
    raise RuntimeError(f"{sym}: " + "; ".join(errors))


def fallback_stocks():
    rows = []
    for sym in FALLBACK_SYMBOLS:
        try:
            rows.append(chart_quote(sym))
        except Exception as e:  # noqa: BLE001
            log(f"  chart fallback {e}")
    rows.sort(key=lambda r: r["volume"], reverse=True)
    if len(rows) < 10:
        raise RuntimeError(f"chart fallback returned only {len(rows)} quotes")
    return rows[:10]


# ---------------------------------------------------------------- crypto
def coingecko_crypto():
    data = get_json(COINGECKO)
    rows = []
    for c in data[:10]:
        rows.append({
            "symbol": str(c.get("symbol") or "").upper(),
            "name": c.get("name"),
            "price": num(c.get("current_price")),
            "changePct": num(c.get("price_change_percentage_24h"), 2),
            "volumeUsd": int(num(c.get("total_volume")) or 0),
        })
    rows = [r for r in rows if r["symbol"] and r["price"] is not None]
    if len(rows) < 10:
        raise RuntimeError(f"CoinGecko returned only {len(rows)} usable rows")
    return rows


def main():
    prev = load_previous()
    notes = []

    stocks, stocks_source, stocks_fresh = None, prev.get("stocksSource", STOCKS_SOURCE), False
    try:
        stocks = screener_stocks()
        stocks_source, stocks_fresh = STOCKS_SOURCE, True
        notes.append("stocks: Yahoo most-actives screener OK")
    except Exception as e:  # noqa: BLE001
        notes.append(f"stocks: screener failed ({e}); trying chart fallback")
        try:
            stocks = fallback_stocks()
            stocks_source, stocks_fresh = STOCKS_SOURCE_FALLBACK, True
            notes.append("stocks: chart fallback OK")
        except Exception as e2:  # noqa: BLE001
            notes.append(f"stocks: chart fallback failed ({e2})")
    if not stocks_fresh:
        stocks = valid_rows(prev.get("stocks"))
        notes.append(f"stocks: kept last good snapshot ({len(stocks)} rows)")

    crypto, crypto_fresh = None, False
    try:
        crypto = coingecko_crypto()
        crypto_fresh = True
        notes.append("crypto: CoinGecko OK")
    except Exception as e:  # noqa: BLE001
        crypto = valid_rows(prev.get("crypto"))
        notes.append(f"crypto: CoinGecko failed ({e}); kept last good snapshot ({len(crypto)} rows)")

    if not stocks and not crypto:
        log("\n".join(notes))
        log("No data available at all and no previous snapshot; leaving quotes.json untouched.")
        return 1

    same = (prev.get("stocks") == stocks and prev.get("crypto") == crypto
            and prev.get("stocksSource") == stocks_source and os.path.exists(OUT))
    if same:
        as_of = prev.get("asOf")
    else:
        as_of = datetime.now(CT).replace(microsecond=0).isoformat()

    out = {
        "asOf": as_of,
        "cryptoSource": CRYPTO_SOURCE,
        "stocksSource": stocks_source,
        "crypto": crypto,
        "stocks": stocks,
    }
    if not same:
        tmp = OUT + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, OUT)

    for n in notes:
        log(n)
    log(f"quotes.json {'unchanged' if same else 'written'}: asOf={as_of}, "
        f"{len(stocks)} stocks ({'fresh' if stocks_fresh else 'previous'}), "
        f"{len(crypto)} crypto ({'fresh' if crypto_fresh else 'previous'})")
    for s in stocks:
        log(f"  {s['symbol']:<6} {s['price']:>12} {s.get('changePct')}%  vol {s.get('volume')}  {s.get('marketState')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
