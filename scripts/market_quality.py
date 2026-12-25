"""Diagnose original daily OHLCV without dropping gaps or repairing prices."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from . import market_store
except ImportError:
    import market_store


def inspect_daily(symbol, payload):
    """Exclude unconfirmed bars using the source observation time, never now.

    Returns public diagnostics plus original confirmed bars for a price experiment.
    This does not certify trading-calendar coverage or total-return adjustments.
    """
    rows = market_store.normalize(symbol, payload)
    result = payload["chart"]["result"][0]
    meta = result.get("meta") or {}
    cache = payload.get("cache") or {}
    observed = cache.get("fetched_at")
    if not isinstance(observed, str):
        raise ValueError("source observation time is required")
    try:
        now = datetime.fromisoformat(observed.replace("Z", "+00:00"))
        if now.tzinfo is None:
            raise ValueError("source observation must include timezone")
        zone = ZoneInfo(meta.get("exchangeTimezoneName") or "")
    except (ValueError, TypeError, ZoneInfoNotFoundError) as exc:
        raise ValueError("source observation time or exchange timezone unavailable") from exc
    today = now.astimezone(zone).date()
    regular = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    end = regular.get("end")
    end = datetime.fromtimestamp(end, timezone.utc) if isinstance(end, (int, float)) and not isinstance(end, bool) and 0 < end < 100000000000 else None
    confirmed, invalid, excluded = [], [], []
    previous_day = None
    fields = ("open", "high", "low", "close", "volume")
    for row in rows:
        stamp = row[0]
        day = datetime.fromtimestamp(stamp, timezone.utc).astimezone(zone).date()
        if day > today or day == today and not (end and end.astimezone(zone).date() == today and now >= end):
            excluded.append(day.isoformat())
            continue
        bar = {"timestamp": stamp, **dict(zip(fields, row[1:6]))}
        missing = [field for field in fields if bar[field] is None]
        bad = [field for field in fields[:4] if bar[field] is not None and bar[field] <= 0]
        if any(bar[field] is not None and 0 < bar[field] < 0.01 for field in fields[:4]):
            bad.append("below_price_experiment_precision")
        if not missing and not bad and not (bar["low"] <= min(bar["open"], bar["close"]) <= max(bar["open"], bar["close"]) <= bar["high"]):
            bad.append("ohlc_geometry")
        if previous_day == day:
            bad.append("duplicate_trading_date")
        if missing or bad:
            invalid.append({"date": day.isoformat(), "missing_fields": missing, "invalid_fields": bad})
        previous_day = day
        confirmed.append(bar)
    return {"symbol": symbol, "source": cache, "exchange_timezone": str(zone),
            "source_bar_count": len(rows), "confirmed_bar_count": len(confirmed),
            "valid_confirmed_bar_count": len(confirmed) - len(invalid),
            "invalid_confirmed_bar_count": len(invalid), "invalid_bars": invalid[:20],
            "unconfirmed_excluded_count": len(excluded), "unconfirmed_excluded_dates": excluded[:20],
            "status": "invalid" if invalid else "insufficient" if len(confirmed) < 52 else "available",
            "calendar_verified": False, "backtest_eligible": False,
            "note": "保留缺漏，不補零／前值；排除來源觀測當時未確認收盤，未核對交易日曆或還原權息。",
            "bars": confirmed}
