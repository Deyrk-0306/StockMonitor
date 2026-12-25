"""Local-only, long-position valuation and per-security historical diagnostics.

No network, credentials, orders, or reconstruction of portfolio performance.
FX rates are TWD per one unit of the holding's quote currency.
"""

import datetime as dt
import math
import statistics


MAX_HOLDINGS = 200
MAX_HISTORY_SYMBOLS = 100
MAX_POINTS = 3000


def _number(value, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if abs(value) > 1e15 or not math.isfinite(value):
        return None
    if value < 0 or (positive and value == 0):
        return None
    return float(value)


def _text(value, maximum=100):
    return value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= maximum else None


def _history(symbol, supplied, minimum):
    result = {"symbol": symbol, "status": "missing", "volatility_annual_pct": None,
              "max_drawdown_pct": None, "return_count": 0,
              "price_basis": "unknown", "reliability": "unverified"}
    if supplied is None:
        return result, {}
    if not isinstance(supplied, dict):
        result.update(status="invalid", reason="history_not_object")
        return result, {}
    basis = supplied.get("price_basis")
    reliability = supplied.get("reliability")
    result.update(price_basis=basis if basis in ("close", "adjusted_close", "total_return") else "unknown",
                  reliability=reliability if reliability in ("verified", "unverified") else "unverified",
                  source=_text(supplied.get("source"), 300), fetched_at=_text(supplied.get("fetched_at"), 100))
    points = supplied.get("points")
    if not isinstance(points, list) or len(points) > MAX_POINTS:
        result.update(status="invalid", reason="invalid_or_oversized_points")
        return result, {}
    dated, invalid = {}, []
    result["input_observation_count"] = len(points)
    for index, point in enumerate(points):
        if not isinstance(point, dict):
            invalid.append({"index": index, "date": None, "reason": "invalid_point"})
            continue
        date = point.get("date")
        price = _number(point.get("close"), positive=True)
        try:
            parsed = dt.date.fromisoformat(date) if isinstance(date, str) else None
        except ValueError:
            parsed = None
        if parsed is None or parsed.isoformat() != date or price is None or date in dated:
            invalid.append({"index": index, "date": _text(date, 10),
                            "reason": "invalid_date_price_or_duplicate_date"})
            continue
        dated[date] = price
    result.update(valid_observation_count=len(dated), invalid_observation_count=len(invalid),
                  invalid_points=invalid[:20])
    if invalid:
        result.update(status="invalid", reason="invalid_date_price_or_duplicate_date")
        return result, {}  # Diagnostic counts are not permission to drop gaps.
    dates = sorted(dated)
    returns = {}
    peak = None
    drawdown = 0.0
    for index, date in enumerate(dates):
        price = dated[date]
        peak = price if peak is None else max(peak, price)
        drawdown = min(drawdown, price / peak - 1)
        if index:
            change = price / dated[dates[index - 1]] - 1
            if not math.isfinite(change) or abs(change) > 1e100:
                result.update(status="invalid", reason="unrepresentable_return")
                return result, {}
            # Align both endpoints, not just the ending day (different holidays/gaps).
            returns[(dates[index - 1], date)] = change
    result.update(return_count=len(returns), observation_count=len(dates),
                  start_date=dates[0] if dates else None, end_date=dates[-1] if dates else None)
    if len(returns) < minimum:
        result.update(status="insufficient", reason="too_few_returns")
        return result, returns
    volatility = statistics.stdev(returns.values()) * math.sqrt(252) * 100
    result.update(status="available", volatility_annual_pct=volatility,
                  max_drawdown_pct=drawdown * 100)
    return result, returns


def build_portfolio_risk(holdings, *, fx_rates=None, histories=None, min_returns=20):
    """Return JSON-safe diagnostics without mutating supplied data.

    All nonzero long holdings must be valued before any concentration weights are
    published. Invalid/missing rows therefore never silently shrink the denominator.
    History metrics are quote-currency price-series metrics, not TWD portfolio returns.
    """
    if not isinstance(holdings, list) or len(holdings) > MAX_HOLDINGS:
        raise ValueError("holdings must be a list with at most 200 rows")
    if isinstance(min_returns, bool) or not isinstance(min_returns, int) or not 20 <= min_returns <= 250:
        raise ValueError("min_returns must be an integer between 20 and 250")
    if fx_rates is not None and not isinstance(fx_rates, dict):
        raise ValueError("fx_rates must be an object")
    if histories is not None and (not isinstance(histories, dict) or len(histories) > MAX_HISTORY_SYMBOLS):
        raise ValueError("histories must be an object with at most 100 symbols")
    fx_rates = fx_rates or {}
    histories = histories or {}
    grouped = {}
    errors = []
    zero_rows = 0
    for index, row in enumerate(holdings):
        if not isinstance(row, dict):
            errors.append({"row": index, "reason": "holding_not_object"})
            continue
        symbol = _text(row.get("symbol"), 40)
        quantity = _number(row.get("quantity"))
        if symbol is None or quantity is None:
            errors.append({"row": index, "reason": "invalid_symbol_or_quantity"})
            continue
        symbol = symbol.upper()
        if quantity == 0:
            zero_rows += 1
            continue
        price = _number(row.get("price"), positive=True)
        currency = _text(row.get("currency"), 8)
        currency = currency.upper() if currency else None
        industry = _text(row.get("industry")) or None
        if symbol not in grouped:
            grouped[symbol] = {"symbol": symbol, "quantity": quantity, "price": price,
                               "currency": currency, "industry": industry,
                               "issues": [], "rows": [index]}
        else:
            item = grouped[symbol]
            item["quantity"] += quantity
            item["rows"].append(index)
            if item["price"] != price or item["currency"] != currency:
                item["issues"].append("conflicting_duplicate_quote")
            if item["industry"] != industry:
                item["industry"] = None
    positions = []
    for symbol in sorted(grouped):
        item = grouped[symbol]
        rate = 1.0 if item["currency"] == "TWD" else _number(fx_rates.get(item["currency"]), positive=True)
        if item["price"] is None:
            item["issues"].append("missing_or_invalid_price")
        if item["currency"] is None:
            item["issues"].append("missing_currency")
        if rate is None:
            item["issues"].append("missing_or_invalid_fx")
        item["issues"] = sorted(set(item["issues"]))
        item["fx_to_twd"] = rate
        value = None if item["issues"] else item["quantity"] * item["price"] * rate
        if value is not None and (not math.isfinite(value) or value <= 0):
            item["issues"].append("unrepresentable_market_value")
            value = None
        item["market_value_twd"] = value
        item["weight_pct"] = None
        positions.append(item)
    complete = not errors and all(not item["issues"] for item in positions)
    subtotal = sum(item["market_value_twd"] for item in positions if item["market_value_twd"] is not None)
    total = subtotal if complete else None
    industries = []
    if complete and total > 0:
        sectors = {}
        for item in positions:
            item["weight_pct"] = item["market_value_twd"] / total * 100
            industry = item["industry"]
            sectors[industry] = sectors.get(industry, 0) + item["market_value_twd"]
        industries = [{"industry": name, "is_unknown": name is None,
                       "market_value_twd": value, "weight_pct": value / total * 100}
                      for name, value in sorted(sectors.items(), key=lambda pair: (-pair[1], pair[0] or ""))]
    historical = []
    returns_by_symbol = {}
    # Only held symbols are processed, never arbitrary unheld history keys.
    for item in positions[:MAX_HISTORY_SYMBOLS]:
        metric, returns = _history(item["symbol"], histories.get(item["symbol"]), min_returns)
        historical.append(metric)
        returns_by_symbol[item["symbol"]] = returns
    correlations = []
    for i, left in enumerate(historical):
        for right in historical[i + 1:]:
            a = returns_by_symbol[left["symbol"]]
            b = returns_by_symbol[right["symbol"]]
            overlap = sorted(a.keys() & b.keys())
            correlation = None
            status = "insufficient"
            if len(overlap) >= min_returns:
                av, bv = [a[key] for key in overlap], [b[key] for key in overlap]
                if max(av) == min(av) or max(bv) == min(bv):
                    status = "constant_series"
                else:
                    correlation = statistics.correlation(av, bv)
                    correlation = max(-1.0, min(1.0, correlation))
                    status = "available"
            correlations.append({"left": left["symbol"], "right": right["symbol"],
                                 "status": status, "paired_returns": len(overlap), "correlation": correlation})
    return {"schema_version": 1, "base_currency": "TWD",
            "status": "incomplete" if not complete else ("empty" if not positions else "available"),
            "valuation_complete": complete, "total_market_value_twd": total,
            "known_market_value_subtotal_twd": subtotal, "positions": positions,
            "industry_concentration": industries, "invalid_rows": errors,
            "zero_quantity_rows_ignored": zero_rows,
            "largest_position_pct": max((p["weight_pct"] for p in positions), default=None) if complete else None,
            "history": historical, "correlations": correlations,
            "history_symbols_omitted": max(0, len(positions) - MAX_HISTORY_SYMBOLS),
            "method": {"fx": "TWD per one quote-currency unit; TWD=1",
                       "concentration": "current long market value; requires complete valuation; unknown industry retained",
                       "volatility": "sample standard deviation of simple close-to-close returns * sqrt(252)",
                       "drawdown": "minimum(price/running_peak - 1), over supplied observations",
                       "correlation": "Pearson; match both start and end dates of return intervals",
                       "minimum_returns": min_returns, "annualization_days": 252},
            "limitations": ["歷史指標是各標的報價幣別價格序列，不是持股實際績效或台幣投組風險。",
                            "不含現金、負債、放空與未提供的資產；持股範圍由輸入者確認。",
                            "來源、日期與還原權息可靠性僅沿用輸入聲明，未獨立驗證；未還原價格可能有除權息假訊號。",
                            "不推定每日觀測完整或成交可行；缺日及不同交易日曆可能降低歷史指標可比性。",
                            "產業未知或分類衝突保留未知，不推定為分散配置。",
                            "未納入匯率歷史變動、交易成本、買賣時點；不提供交易建議或自動下單。"]}
