#!/usr/bin/env python3
"""Fetch portfolio quotes while preserving the last known-good cache."""
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

try:
    from tradingview_mcp.core.services.yahoo_finance_service import get_price
except ImportError:
    get_price = None

try:
    from tradingview_ta import TA_Handler, Interval
except ImportError:
    TA_Handler = None
    Interval = None

logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
log = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
from scripts import state_store as _state_store
# Both files describe holdings, so they stay beside the private database.
DATA_PATH = os.path.join(_state_store.private_dir(), "data.json")
DIVIDEND_PATH = os.path.join(_state_store.private_dir(), "dividend.json")
INDEX_PATH = os.path.join(PROJECT_ROOT, "index.html")

def positive_number(value):
    """Accept finite, positive prices and exchange rates only."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def valid_quote(value):
    """Reject successful-looking provider responses without a usable price."""
    if not isinstance(value, dict):
        return None
    price = positive_number(value.get("price"))
    return {**value, "price": price} if price is not None else None


def refresh_research_universe():
    """Fetch public TWSE/TPEx company lists independently into local SQLite.

    This optional command never sends holdings or costs and does not modify the
    regular portfolio JSON. A failed source keeps its previous good snapshot.
    """
    import requests
    from scripts.research_store import SOURCES, save_universe_snapshot

    results = {}
    for market, (url, _, _) in SOURCES.items():
        try:
            response = requests.get(url, headers={
                "User-Agent": "StockMonitor/2.0 (local research)",
                "Accept": "application/json",
            }, timeout=25)
            response.raise_for_status()
            payload = response.json()
            results[market] = save_universe_snapshot(market, payload)
            log.info("%s universe: %s companies, source date %s", market,
                     results[market]["record_count"], results[market]["source_reported_date"])
        except (requests.RequestException, OSError, ValueError, TypeError) as exc:
            log.warning("%s universe update failed; keeping existing snapshot: %s", market, exc)
            results[market] = {"error": str(exc)}
    return results


def refresh_research_revenue():
    """Fetch official current-month growth fields; never infer filing time."""
    import requests
    from scripts.research_store import REVENUE_SOURCES, save_revenue_snapshot

    results = {}
    for market, url in REVENUE_SOURCES.items():
        try:
            response = requests.get(url, headers={
                "User-Agent": "StockMonitor/2.0 (local research)",
                "Accept": "application/json",
            }, timeout=25)
            response.raise_for_status()
            results[market] = save_revenue_snapshot(market, response.json())
            log.info("%s monthly revenue: %s companies, period %s, source date %s", market,
                     results[market]["record_count"], results[market]["period"],
                     results[market]["source_reported_date"])
        except (requests.RequestException, OSError, ValueError, TypeError) as exc:
            log.warning("%s revenue update failed; keeping existing snapshot: %s", market, exc)
            results[market] = {"error": str(exc)}
    return results

def refresh_research_fundamentals():
    """Keep income, balance and valuation sources independently versioned."""
    import requests
    import sqlite3
    from scripts.fundamentals_store import SOURCES, save_snapshot

    results = {}
    for market, datasets in SOURCES.items():
        for dataset, url in datasets.items():
            key = market + ":" + dataset
            try:
                response = requests.get(url, headers={"User-Agent": "StockMonitor/2.0 (local research)", "Accept": "application/json"}, timeout=25)
                response.raise_for_status()
                results[key] = save_snapshot(market, dataset, response.json())
                log.info("%s: %s rows, source date %s", key, results[key]["record_count"], results[key]["source_reported_date"])
            except (requests.RequestException, OSError, ValueError, TypeError, sqlite3.DatabaseError) as exc:
                log.warning("%s failed; retaining prior snapshot: %s", key, exc)
                results[key] = {"error": str(exc)}
    return results


def refresh_research_cashflows():
    """Fetch only the periods required for TTM; failures retain saved versions."""
    import requests
    import sqlite3
    import time
    from scripts import cashflow_store

    results = {}
    for market in cashflow_store.MARKETS:
        try:
            periods = cashflow_store.refresh_periods(market)
        except (OSError, ValueError, sqlite3.DatabaseError) as exc:
            results[market] = {"error": str(exc)}
            continue
        for year, quarter in periods:
            key = market + ":" + cashflow_store.period_end(year, quarter)
            try:
                response = requests.post(cashflow_store.SOURCE_URL,
                                         data=cashflow_store.request_parameters(market, year, quarter),
                                         headers={"User-Agent": "StockMonitor/2.0 (local public research)", "Accept": "text/html"}, timeout=25)
                response.raise_for_status()
                response.encoding = "utf-8"
                results[key] = cashflow_store.save_snapshot(market, year, quarter, response.text)
                log.info("Cash flow %s: %s companies", key, results[key]["record_count"])
            except (requests.RequestException, OSError, ValueError, TypeError, sqlite3.DatabaseError) as exc:
                log.warning("Cash flow %s failed; retaining prior snapshot: %s", key, exc)
                results[key] = {"error": str(exc)}
            time.sleep(1)  # Respect the public reporting service; no automatic retry loop.
    return results


# ── Portfolio ────────────────────────────────────────────────
# Personal holdings never live in source code; they come from the local state store.
PORTFOLIO = {"tw": [], "us": [], "watchlist": []}


def active_portfolio():
    """Prefer the user's saved local state; fall back to the built-in list."""
    try:
        from scripts import state_store
        state = state_store.read()
    except Exception as exc:
        log.warning("Local state unavailable; using built-in portfolio - %s", type(exc).__name__)
        return PORTFOLIO
    if not state["initialized"]:
        return PORTFOLIO
    taiwan = [row for row in state["holdings"] if row["symbol"].endswith((".TW", ".TWO"))]
    return {"tw": taiwan, "us": [row for row in state["holdings"] if row not in taiwan], "watchlist": state["watchlist"]}


def load_cache(path=None):
    """Load the previous complete snapshot; invalid cache is treated as empty."""
    if path is None:
        path = DATA_PATH
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, OSError, json.JSONDecodeError) as exc:
        log.warning("Previous cache unavailable: %s", exc)
        return {}


def direct_yahoo_price(symbol):
    """Dependency-free Yahoo fallback used when tradingview-mcp is unavailable."""
    encoded = urllib.parse.quote(symbol, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=5d&interval=1d"
    request = urllib.request.Request(url, headers={"User-Agent": "StockMonitor/1.4"})
    with urllib.request.urlopen(request, timeout=12) as response:
        payload = json.loads(response.read().decode("utf-8"))
    results = object_or_empty(payload.get("chart")).get("result") or []
    result = results[0] if results else None
    if not result:
        return None
    meta = object_or_empty(result.get("meta"))
    quote_entries = object_or_empty(result.get("indicators")).get("quote") or []
    quotes = object_or_empty(quote_entries[0]) if quote_entries else {}
    closes = [positive_number(value) for value in (quotes.get("close") or [])]
    closes = [value for value in closes if value is not None]
    market_price = positive_number(meta.get("regularMarketPrice"))
    price = market_price or (closes[-1] if closes else None)
    if price is None:
        return None
    latest_prior_close = None
    if closes:
        latest_prior_close = closes[-1]
        # Closes arrive unrounded (38040.01953 for 38040.02), so equal means equal to the cent.
        if market_price is None or math.isclose(latest_prior_close, price, rel_tol=1e-5):
            latest_prior_close = closes[-2] if len(closes) > 1 else None
    previous = (
        positive_number(meta.get("previousClose"))
        or latest_prior_close
        or positive_number(meta.get("chartPreviousClose"))
        or price
    )
    change = price - previous
    return {
        "price": round(price, 4),
        "change": round(change, 4),
        "change_pct": round(change / previous * 100, 4) if previous else 0,
        "previous_close": round(previous, 4),
        "52w_high": meta.get("fiftyTwoWeekHigh"),
        "52w_low": meta.get("fiftyTwoWeekLow"),
        "currency": meta.get("currency"),
        "exchange": meta.get("exchangeName", ""),
    }


MARKET = {
    "fx": ("TWD=X", "JPYTWD=X", "EURTWD=X"),
    "indices": ("^TWII", "^GSPC", "^IXIC", "^SOX", "^DJI", "^VIX"),
    "etfs": ("SPY", "QQQ", "GLD"),
    "crypto": ("BTC-USD", "ETH-USD", "SOL-USD", "BNB-USD"),
}


def get_market_snapshot(cached=None):
    """Exchange rates, indices, ETFs and crypto. A failed symbol keeps its previous quote."""
    def one(symbol):
        try:
            return direct_yahoo_price(symbol)
        except Exception as exc:
            log.warning("%s: market quote failed: %s", symbol, exc)
            return None

    symbols = [symbol for group in MARKET.values() for symbol in group]
    with ThreadPoolExecutor(6) as pool:
        quotes = dict(zip(symbols, pool.map(one, symbols)))
    if not any(quotes.values()):
        raise RuntimeError("no market quote available")
    old = {row["symbol"]: row for rows in (cached or {}).values() if isinstance(rows, list) for row in rows if isinstance(row, dict) and row.get("symbol")}
    fields = ("price", "change", "change_pct", "currency")
    snapshot = {group: [{"symbol": symbol, **{key: quotes[symbol][key] for key in fields}} if quotes[symbol] else old[symbol]
                        for symbol in members if quotes[symbol] or symbol in old] for group, members in MARKET.items()}
    return {**snapshot, "timestamp": datetime.now(timezone.utc).isoformat()}


def direct_yahoo_dividends(symbol):
    """Return Yahoo's five-year dividend events for one symbol.

    An empty list is a successful response for securities that do not pay a
    dividend. Provider errors raise so callers can preserve the prior cache.
    """
    encoded = urllib.parse.quote(symbol, safe="")
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}"
        "?range=5y&interval=1d&events=div"
    )
    request = urllib.request.Request(url, headers={"User-Agent": "StockMonitor/1.4"})
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    chart = object_or_empty(payload.get("chart"))
    if chart.get("error"):
        raise RuntimeError("Yahoo returned a dividend error")
    results = chart.get("result") or []
    if not results or not isinstance(results[0], dict):
        raise ValueError("Yahoo dividend response has no result")
    event_map = object_or_empty(
        object_or_empty(results[0].get("events")).get("dividends")
    )
    return [event for event in event_map.values() if isinstance(event, dict)]


def _utc_datetime(value=None):
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def summarize_dividends(events, price=None, observed_at=None):
    """Normalize dividend events and calculate trailing-12-month yield."""
    now = _utc_datetime(observed_at)
    paid = []
    upcoming = []
    for event in events if isinstance(events, list) else []:
        amount = positive_number(event.get("amount")) if isinstance(event, dict) else None
        try:
            timestamp = int(event.get("date"))
            event_time = datetime.fromtimestamp(timestamp, timezone.utc)
        except (AttributeError, TypeError, ValueError, OverflowError, OSError):
            continue
        if amount is None:
            continue
        normalized = {
            "date": timestamp,
            "date_str": event_time.date().isoformat(),
            "amount": round(amount, 6),
        }
        if event_time > now:
            upcoming.append(normalized)
        else:
            paid.append(normalized)

    paid.sort(key=lambda item: item["date"], reverse=True)
    upcoming.sort(key=lambda item: item["date"])
    five_year_cutoff = now - timedelta(days=366 * 5)
    trailing_cutoff = now - timedelta(days=366)
    history = [
        item for item in paid
        if datetime.fromtimestamp(item["date"], timezone.utc) >= five_year_cutoff
    ]
    trailing_total = sum(
        item["amount"] for item in history
        if datetime.fromtimestamp(item["date"], timezone.utc) >= trailing_cutoff
    )
    current_price = positive_number(price)
    result = {
        "dividends": history,
        "annual_total": round(trailing_total, 6),
        "last_amount": history[0]["amount"] if history else None,
        "last_date": history[0]["date_str"] if history else None,
        "count_5y": len(history),
        "next_date": upcoming[0]["date_str"] if upcoming else None,
        "yield_pct": (
            round(trailing_total / current_price * 100, 4)
            if current_price is not None else None
        ),
        "yield_basis": "trailing_12_months",
        "source": "Yahoo Finance",
    }
    return result


def _cached_dividend_entry(entry, fetched_at, as_of):
    cached = {**object_or_empty(entry)}
    cached["dividends"] = (
        cached.get("dividends") if isinstance(cached.get("dividends"), list) else []
    )
    cached["status"] = "cache"
    cached["fetched_at"] = cached.get("fetched_at") or fetched_at
    next_date = cached.get("next_date")
    if isinstance(next_date, str) and next_date < as_of.date().isoformat():
        cached["next_date"] = None
    return cached


def refresh_dividend_cache(holdings, path=None, observed_at=None):
    """Refresh every holding's dividends, retaining per-symbol cache on failure."""
    if path is None:
        path = DIVIDEND_PATH
    now = _utc_datetime(observed_at)
    observed_iso = now.isoformat()
    cached_document = load_cache(path)
    cached_data = object_or_empty(cached_document.get("data"))
    updated = {}
    states = []

    for holding in holdings if isinstance(holdings, list) else []:
        if not isinstance(holding, dict) or not holding.get("symbol"):
            continue
        symbol = str(holding["symbol"]).upper()
        try:
            summary = summarize_dividends(
                direct_yahoo_dividends(symbol),
                holding.get("price"),
                now,
            )
            updated[symbol] = {
                **summary,
                "status": "live",
                "fetched_at": observed_iso,
            }
            states.append("live")
        except Exception as exc:
            log.warning("%s: dividend fetch failed — %s", symbol, exc)
            if isinstance(cached_data.get(symbol), dict):
                updated[symbol] = _cached_dividend_entry(
                    cached_data[symbol], cached_document.get("fetched_at"), now
                )
                states.append("cache")
            else:
                updated[symbol] = {
                    "dividends": [],
                    "annual_total": None,
                    "last_amount": None,
                    "last_date": None,
                    "count_5y": None,
                    "next_date": None,
                    "yield_pct": None,
                    "yield_basis": "trailing_12_months",
                    "source": "Yahoo Finance",
                    "status": "unavailable",
                    "fetched_at": None,
                }
                states.append("unavailable")
        time.sleep(0.15)

    if states and all(state == "live" for state in states):
        status = "live"
    elif any(state == "live" for state in states):
        status = "partial"
    elif any(state == "cache" for state in states):
        status = "cache"
    else:
        status = "unavailable"
    document = {
        "schema_version": 2,
        "status": status,
        "fetched_at": observed_iso if "live" in states else cached_document.get("fetched_at"),
        "refresh_attempted_at": observed_iso,
        "source": "Yahoo Finance chart events",
        "data": updated,
    }
    write_json_atomic(path, document)
    return document


def fetch_ta(symbol):
    """Try to fetch technical analysis; return None on failure + warning."""
    try:
        if TA_Handler is None or Interval is None:
            log.warning("tradingview_ta is not installed, skipping TA")
            return None
        if symbol.endswith((".TW", ".TWO")):
            # TradingView TA doesn't support TWSE — log warning
            log.warning(f"{symbol}: tradingview_ta does not support TWSE stocks, skipping TA")
            return None
        handler = TA_Handler(symbol=symbol, screener='america', exchange='NASDAQ', interval=Interval.INTERVAL_1_DAY)
        a = handler.get_analysis()
        ind = a.indicators
        indicators = {
            'RSI': ind.get('RSI'),
            'MACD': ind.get('MACD.macd'),
            'MACD_signal': ind.get('MACD.signal'),
            'MACD_hist': ind.get('MACD.hist'),
            'SMA20': ind.get('SMA20'),
            'SMA50': ind.get('SMA50'),
            'BB_upper': ind.get('BB.upper'),
            'BB_middle': ind.get('BB.middle'),
            'BB_lower': ind.get('BB.lower'),
            'volume': ind.get('volume'),
        }
        summary = a.summary
        return {'indicators': indicators, 'summary': summary}
    except Exception as e:
        log.warning(f"{symbol}: TA fetch failed — {e}")
        return None


def safe_get_price(symbol, retries=2):
    """Fetch a quote with retries, then fall back to direct Yahoo HTTP."""
    for attempt in range(retries):
        try:
            if attempt > 0:
                time.sleep(1)
            if get_price is None:
                break
            value = valid_quote(get_price(symbol))
            if value:
                return value
        except Exception as e:
            log.warning(f"{symbol}: price fetch attempt {attempt+1}/{retries} failed — {e}")
            time.sleep(0.5)
    try:
        value = valid_quote(direct_yahoo_price(symbol))
        if value:
            return value
    except Exception as e:
        log.warning("%s: direct Yahoo fallback failed — %s", symbol, e)
    log.error(f"{symbol}: all price sources failed")
    return None


def enrich_holding(h, cached=None, observed_at=None):
    """Fetch price + TA, retaining cached market fields on partial failure."""
    sym = h['symbol']
    price_data = valid_quote(safe_get_price(sym))
    time.sleep(0.3)  # Rate limiting between API calls

    ta = fetch_ta(sym)

    result = {**object_or_empty(cached), **h}
    if price_data:
        result['price'] = price_data.get('price')
        result['change'] = price_data.get('change')
        result['change_pct'] = price_data.get('change_pct')
        result['prev_close'] = price_data.get('previous_close')
        result['52w_high'] = price_data.get('52w_high')
        result['52w_low'] = price_data.get('52w_low')
        result['currency'] = (
            price_data.get('currency') or result.get('currency')
            or ('TWD' if sym.endswith(('.TW', '.TWO')) else 'USD')
        )
        result['exchange'] = price_data.get('exchange')
        result['quote_status'] = 'live'
        result['quote_fetched_at'] = observed_at or datetime.now(timezone.utc).isoformat()
    else:
        cached_price = positive_number(result.get('price'))
        result['price'] = cached_price
        result['quote_status'] = 'cache' if cached_price is not None else 'unavailable'
        log.warning("%s: %s", sym, "using cached quote data" if cached_price is not None else "no quote available")

    if ta:
        result['ta'] = ta['indicators']
        result['summary'] = ta['summary']
        result['ta_status'] = 'live'
        result['ta_fetched_at'] = observed_at or datetime.now(timezone.utc).isoformat()
    else:
        result['ta_status'] = 'cache' if result.get('ta') else 'unavailable'

    # Calculate P&L
    result['cost_total'] = h['cost'] * h['qty']
    if result.get('price') is not None:
        result['pnl_per_share'] = result['price'] - h['cost']
        result['pnl_total'] = result['pnl_per_share'] * h['qty']
        result['pnl_pct'] = (result['price'] / h['cost'] - 1) * 100 if h['cost'] else None
        result['market_value'] = result['price'] * h['qty']
    else:
        for field in ('pnl_per_share', 'pnl_total', 'pnl_pct', 'market_value'):
            result[field] = None

    return result


def write_json_atomic(path, data):
    """Replace a complete JSON file only after it has been flushed to disk."""
    directory = os.path.dirname(os.path.abspath(path))
    file_descriptor, temporary_path = tempfile.mkstemp(
        prefix='.data-', suffix='.tmp', dir=directory
    )
    try:
        with os.fdopen(file_descriptor, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2, default=str)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


def sync_inline_snapshot(data, path=None):
    """Atomically refresh the offline fallback without changing dashboard code."""
    if path is None:
        path = INDEX_PATH
    with open(path, 'r', encoding='utf-8', newline='') as handle:
        html = handle.read()
    pattern = re.compile(r'^var DATA=.*?(\r?\n)(?=var API_HOST=)', re.MULTILINE)
    matches = list(pattern.finditer(html))
    if len(matches) != 1:
        raise ValueError('Expected exactly one inline DATA snapshot before API_HOST')
    payload = json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    payload = payload.replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    payload = payload.replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')
    newline = matches[0].group(1)
    updated = html[:matches[0].start()] + 'var DATA=' + payload + newline + html[matches[0].end():]
    if updated == html:
        return False
    directory = os.path.dirname(os.path.abspath(path))
    file_descriptor, temporary_path = tempfile.mkstemp(prefix='.snapshot-', suffix='.tmp', dir=directory)
    try:
        with os.fdopen(file_descriptor, 'w', encoding='utf-8', newline='') as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)
    return True


def main():
    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    start_time = time.time()
    cached_data = load_cache()
    cached_holdings_data = cached_data.get('holdings')
    cached_holdings = {
        item.get('symbol'): item
        for item in (cached_holdings_data if isinstance(cached_holdings_data, list) else [])
        if isinstance(item, dict) and item.get('symbol')
    }
    observed_at = datetime.now(timezone.utc).isoformat()

    print("Fetching market snapshot...")
    try:
        snap = get_market_snapshot(object_or_empty(cached_data.get('snapshot')))
        if not isinstance(snap, dict):
            raise ValueError("Market snapshot response is not an object")
        snapshot_status = 'live'
    except Exception as exc:
        log.warning("Market snapshot failed; keeping cache — %s", exc)
        snap = object_or_empty(cached_data.get('snapshot'))
        snapshot_status = 'cache' if snap else 'unavailable'
    time.sleep(0.3)

    print("Fetching portfolio prices & TA...")
    all_holdings = []
    portfolio = active_portfolio()
    for h in portfolio['tw'] + portfolio['us']:
        print(f"  {h['symbol']} ...", end=' ', flush=True)
        old_holding = cached_holdings.get(h['symbol'])
        if old_holding and 'quote_fetched_at' not in old_holding:
            old_holding = {**old_holding, 'quote_fetched_at': cached_data.get('fetched_at')}
        eh = enrich_holding(h, old_holding, observed_at)
        all_holdings.append(eh)
        price_str = f"${eh.get('price','?')} ({eh.get('change_pct','?')}%)" if eh.get('price') else "FAIL"
        print(price_str)

    # Watchlist prices + TA
    wl_prices = {}
    cached_watchlist = object_or_empty(cached_data.get('watchlist'))
    for sym in portfolio['watchlist']:
        print(f"  WL {sym} ...", end=' ', flush=True)
        p = valid_quote(safe_get_price(sym))
        time.sleep(0.3)
        wl_ta = fetch_ta(sym) if p else None
        live_watch = {
            'price': p.get('price') if p else None,
            'change_pct': p.get('change_pct') if p else None,
            'change': p.get('change') if p else None,
            'currency': p.get('currency') if p else None,
            'quote_status': 'live',
            'quote_fetched_at': observed_at,
            'ta': wl_ta['indicators'] if wl_ta else None,
            'summary': wl_ta['summary'] if wl_ta else None,
        } if p else None
        if live_watch:
            wl_prices[sym] = live_watch
        else:
            cached_watch = object_or_empty(cached_watchlist.get(sym))
            cached_price = positive_number(cached_watch.get('price'))
            wl_prices[sym] = (
                {**cached_watch, 'price': cached_price, 'quote_status': 'cache'}
                if cached_price is not None else None
            )
        print("OK" if p else "FAIL")

    print("  FX TWD=X ...", end=' ', flush=True)
    fx_quote = valid_quote(safe_get_price('TWD=X'))
    cached_fx = object_or_empty(cached_data.get('fx_rates'))
    cached_rate = positive_number(cached_fx.get('usd_twd'))
    usd_twd = fx_quote.get('price') if fx_quote else cached_rate
    fx_status = 'live' if fx_quote else ('cache' if cached_rate is not None else 'unavailable')
    print("OK" if fx_quote else ("CACHE" if cached_rate is not None else "FAIL"))

    quote_states = [holding['quote_status'] for holding in all_holdings] + [fx_status]
    if quote_states and all(status == 'live' for status in quote_states):
        data_status = 'live'
    elif any(status == 'live' for status in quote_states):
        data_status = 'partial'
    elif any(status == 'cache' for status in quote_states):
        data_status = 'cache'
    else:
        data_status = 'unavailable'
    live_holdings = sum(holding['quote_status'] == 'live' for holding in all_holdings)
    fetched_at = observed_at if live_holdings or (fx_quote and not all_holdings) else cached_data.get('fetched_at')

    data = {
        'snapshot': snap,
        'holdings': all_holdings,
        'watchlist': wl_prices,
        'fx_rates': {
            'usd_twd': usd_twd,
            'status': fx_status,
            'fetched_at': observed_at if fx_quote else cached_fx.get('fetched_at'),
        },
        'status': data_status,
        'snapshot_status': snapshot_status,
        'fetched_at': fetched_at,
        'refresh_attempted_at': observed_at,
    }

    write_json_atomic(DATA_PATH, data)
    if fetched_at == observed_at and not os.environ.get("STOCKMONITOR_DEMO"):
        try:
            # index.html is source code, so the embedded copy carries public market data only.
            sync_inline_snapshot({**data, 'holdings': [], 'watchlist': {}})
        except (OSError, ValueError, TypeError) as exc:
            log.warning("Offline snapshot not updated; keeping previous version — %s", exc)

    print("Fetching dividends...")
    try:
        dividend_data = refresh_dividend_cache(all_holdings, observed_at=observed_at)
        dividend_live = sum(
            item.get("status") == "live"
            for item in dividend_data.get("data", {}).values()
            if isinstance(item, dict)
        )
        print(
            f"Dividends: {dividend_live}/{len(all_holdings)} live "
            f"({dividend_data.get('status', 'unavailable')})"
        )
    except Exception as exc:
        log.warning("Dividend cache could not be written; keeping previous file — %s", exc)

    elapsed = time.time() - start_time
    holdings_ok = sum(1 for h in all_holdings if h.get('price') is not None)
    print(f"\nDone in {elapsed:.1f}s! Written to {DATA_PATH}")
    print(
        f"Holdings: {holdings_ok}/{len(all_holdings)} with prices "
        f"({data_status}) | Watchlist: {sum(1 for v in wl_prices.values() if v)}/{len(wl_prices)}"
    )


if __name__ == '__main__':
    if sys.argv[1:] in (["--research-universe"], ["--research-revenue"], ["--research-fundamentals"], ["--research-cashflows"], ["--research-all"]):
        command = sys.argv[1]
        outcomes = {}
        if command in {"--research-universe", "--research-all"}:
            outcomes.update({"universe/" + key: value for key, value in refresh_research_universe().items()})
        if command in {"--research-revenue", "--research-all"}:
            outcomes.update({"revenue/" + key: value for key, value in refresh_research_revenue().items()})
        if command in {"--research-fundamentals", "--research-all"}:
            outcomes.update({"fundamentals/" + key: value for key, value in refresh_research_fundamentals().items()})
        if command in {"--research-cashflows", "--research-all"}:
            outcomes.update({"cashflows/" + key: value for key, value in refresh_research_cashflows().items()})
        if command == "--research-all":
            from scripts import institutional_store
            for market in ("TWSE", "TPEx"):
                try:
                    outcomes["institutional/" + market] = institutional_store.update_market(market)
                except Exception as exc:
                    log.warning("Institutional trades %s failed; retaining prior snapshot: %s", market, exc)
                    outcomes["institutional/" + market] = {"error": str(exc)}
        sys.exit(0 if outcomes and all("error" not in item for item in outcomes.values()) else 1)
    if len(sys.argv) > 1:
        sys.exit("usage: fetch_data.py [--research-universe|--research-revenue|--research-fundamentals|--research-cashflows|--research-all]")
    main()
