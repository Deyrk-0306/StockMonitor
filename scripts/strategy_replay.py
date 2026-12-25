"""Deterministic, network-free SMA20/50 PRICE experiment, never live orders.

This is not the point-in-time fundamental selection backtest. Daily bars alone
cannot verify execution, trading-calendar completeness or corporate actions.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException, ROUND_FLOOR, ROUND_HALF_UP
from typing import Any


VERSION = "sma20-50-price-experiment-v1"
TAIPEI = timezone(timedelta(hours=8))
REQUIRED_SETTINGS = ("initial_capital_twd", "commission_bps_per_side", "minimum_commission_twd",
                     "sell_tax_bps", "slippage_bps_per_side", "max_participation_pct")
WARNINGS = [
    "這是 SMA20/50 單一價格策略實驗，不是現有財報選股策略回測或投資建議。",
    "未經官方交易日曆、停牌／漲跌停及公司行動完整性驗證；次根資料不保證是真正下一可交易日。",
    "不含配息、配息再投資、除權新股、借貸與匯率；價格報酬不是總報酬。",
    "開盤成交是假設；參與上限按前一已提供日的成交量，不保證開盤可取得該流動性。",
    "整數股、無融資無放空；零股與整股市場差異未建模，期末不強制平倉。",
    "僅觀測到的分割可以阻擋；來源未列出事件不等於官方證明沒有事件。",
    "單一標的有選樣偏差；未做樣本外驗證、歷史股票池或參數最佳化，不能推估未來報酬。",
]


def _number(value: Any, *, minimum=0, maximum=1e15, strict=False) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (float, int))
            and math.isfinite(value) and (value > minimum if strict else value >= minimum) and value <= maximum)


def _day(stamp: int) -> str:
    return datetime.fromtimestamp(stamp, TAIPEI).date().isoformat()


def _bars(raw: Any) -> list[dict]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 10000:
        raise ValueError("invalid_bar_collection")
    previous, previous_day, rows = 0, "", []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("invalid_bar")
        stamp = item.get("timestamp")
        if not isinstance(stamp, int) or isinstance(stamp, bool) or not 0 < stamp < 7258118400 or stamp <= previous:
            raise ValueError("unordered_or_invalid_timestamp")
        day = _day(stamp)
        if day <= previous_day:
            raise ValueError("duplicate_or_non_daily_observation")
        values = {}
        for field in ("open", "high", "low", "close", "volume"):
            value = item.get(field)
            if not _number(value, strict=field != "volume", maximum=1e15 if field == "volume" else 1e12):
                raise ValueError("missing_or_invalid_ohlcv")
            if field != "volume" and value < 0.01:
                raise ValueError("price_below_experiment_precision")
            values[field] = Decimal(str(value))
        if values["high"] < max(values["open"], values["close"], values["low"]) or values["low"] > min(values["open"], values["close"]):
            raise ValueError("inconsistent_ohlc")
        rows.append({"timestamp": stamp, "date": day, **values})
        previous, previous_day = stamp, day
    return rows


def _settings(raw: Any) -> dict:
    if not isinstance(raw, dict) or any(key not in raw for key in REQUIRED_SETTINGS):
        raise ValueError("missing_explicit_assumptions")
    result = {}
    for key in REQUIRED_SETTINGS:
        positive = key in {"initial_capital_twd", "max_participation_pct"}
        maximum = 100 if key == "max_participation_pct" else (1000 if "bps" in key else 1e12)
        if not _number(raw[key], strict=positive, maximum=maximum):
            raise ValueError("invalid_assumptions")
        result[key] = Decimal(str(raw[key]))
    if result["initial_capital_twd"] < Decimal("0.01"):
        raise ValueError("invalid_assumptions")
    return result


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _float(value: Decimal) -> float:
    return float(value)


def _commission(notional: Decimal, config: dict) -> Decimal:
    return _money(max(config["minimum_commission_twd"], notional * config["commission_bps_per_side"] / 10000))


def _benchmark(raw, rows, start_index) -> dict:
    missing = {"price_return_pct": None, "reason": "benchmark_not_supplied", "total_return": False,
               "corporate_actions_verified": False,
               "label": "同期未含息價格變化（非 0050 總報酬，也非可成交買入持有績效）"}
    if raw is None:
        return missing
    try:
        candidate = _bars(raw)
        first, last = rows[start_index]["date"], rows[-1]["date"]
        period = [row for row in candidate if first <= row["date"] <= last]
        if [row["date"] for row in period] != [row["date"] for row in rows[start_index:]]:
            return {**missing, "reason": "benchmark_observation_dates_mismatch"}
        value = (period[-1]["close"] / period[0]["close"] - 1) * 100
        return {**missing, "price_return_pct": float(value), "reason": None, "start_date": first, "end_date": last,
                "start_close": float(period[0]["close"]), "end_close": float(period[-1]["close"])}
    except (ValueError, OverflowError, DecimalException):
        return {**missing, "reason": "benchmark_invalid"}


def replay(bars, *, settings, events=None, benchmark_bars=None) -> dict:
    """Replay prior-close SMA regime at next provided daily open.

    `events` must be a successfully obtained normalized list: kind is `splits`
    or `dividends`, timestamp is Unix seconds. None is unknown and blocks.
    Optional settings.expected_timestamps validates the exact observation set;
    it does not certify the reference as an official trading calendar.
    """
    base = {"version": VERSION, "status": "blocked", "experiment_only": True,
            "backtest_eligible": False, "trading_enabled": False, "total_return": False,
            "calendar_verified": False, "warnings": list(WARNINGS), "blockers": [],
            "fills": [], "signals": [], "skipped": [], "nav": [], "summary": None,
            "benchmark": {"price_return_pct": None, "reason": "strategy_blocked", "total_return": False}}
    try:
        rows, config = _bars(bars), _settings(settings)
        if len(rows) < 52:
            raise ValueError("insufficient_warmup_minimum_52_daily_bars")
        expected = settings.get("expected_timestamps")
        if expected is not None:
            if (not isinstance(expected, list) or any(not isinstance(item, int) or isinstance(item, bool) for item in expected)
                    or expected != [row["timestamp"] for row in rows]):
                raise ValueError("missing_or_extra_trading_observations")
        if not isinstance(events, list) or len(events) > 50000:
            raise ValueError("corporate_action_observations_unknown")
        dividends = 0
        for event in events:
            if (not isinstance(event, dict) or not isinstance(event.get("kind"), str)
                    or event["kind"] not in {"splits", "dividends"}):
                raise ValueError("invalid_corporate_action_observation")
            stamp = event.get("timestamp")
            if not isinstance(stamp, int) or isinstance(stamp, bool) or not 0 < stamp < 7258118400:
                raise ValueError("invalid_corporate_action_observation")
            if rows[0]["date"] <= _day(stamp) <= rows[-1]["date"]:
                if event["kind"] == "splits":
                    raise ValueError("observed_split_in_input_period")
                dividends += 1
        base["assumptions"] = {key: float(value) for key, value in config.items()}
        base["assumptions"].update(fast_sma=20, slow_sma=50, execution="next_provided_daily_open",
                                   participation_volume="previous_provided_daily_volume", sizing="available_cash_integer_shares",
                                   daily_target="SMA20>SMA50 long, otherwise cash", cash_rounding="TWD cents HALF_UP per fill",
                                   expected_observations_checked=expected is not None, dividends_observed_ignored=dividends)
        initial = cash = _money(config["initial_capital_twd"])
        shares, target, total_commission, total_tax = 0, False, Decimal(0), Decimal(0)
        peak, worst = initial, Decimal(0)
        previous_signal = None
        for index in range(49, len(rows)):
            row = rows[index]
            if index > 49:
                capacity = int((rows[index - 1]["volume"] * config["max_participation_pct"] / 100).to_integral_value(rounding=ROUND_FLOOR))
                side = "buy" if target else "sell"
                wants_trade = (target and cash >= row["open"]) or (not target and shares > 0)
                if wants_trade:
                    if row["volume"] <= 0 or capacity <= 0:
                        base["skipped"].append({"timestamp": row["timestamp"], "side": side, "reason": "no_observed_volume_or_prior_capacity"})
                    else:
                        price = row["open"] * (1 + config["slippage_bps_per_side"] / 10000 * (1 if target else -1))
                        quantity = min(capacity, int((cash / price).to_integral_value(rounding=ROUND_FLOOR))) if target else min(capacity, shares)
                        if target:
                            # Binary search includes minimum fees; never overdraft.
                            low, high = 0, quantity
                            while low < high:
                                midpoint = (low + high + 1) // 2
                                notional = _money(price * midpoint)
                                if notional + _commission(notional, config) <= cash:
                                    low = midpoint
                                else:
                                    high = midpoint - 1
                            quantity = low
                        if quantity > 0:
                            notional = _money(price * quantity)
                            fee = _commission(notional, config)
                            tax = _money(notional * config["sell_tax_bps"] / 10000) if not target else Decimal(0)
                            delta = -(notional + fee) if target else notional - fee - tax
                            if cash + delta < 0:
                                base["skipped"].append({"timestamp": row["timestamp"], "side": side, "reason": "insufficient_cash_for_costs"})
                            else:
                                cash += delta
                                shares += quantity if target else -quantity
                                total_commission += fee
                                total_tax += tax
                                base["fills"].append({"timestamp": row["timestamp"], "date": row["date"], "signal_timestamp": rows[index - 1]["timestamp"],
                                                      "side": side, "shares": quantity, "open": float(row["open"]), "assumed_price": float(price),
                                                      "notional": float(notional), "commission": float(fee), "sell_tax": float(tax),
                                                      "cash_delta": float(delta), "cash_after": float(cash), "shares_after": shares})
                        else:
                            base["skipped"].append({"timestamp": row["timestamp"], "side": side, "reason": "insufficient_cash_for_integer_share_and_fee"})
            fast = sum((item["close"] for item in rows[index - 19:index + 1]), Decimal(0)) / 20
            slow = sum((item["close"] for item in rows[index - 49:index + 1]), Decimal(0)) / 50
            target = fast > slow
            if previous_signal is None or target != previous_signal:
                base["signals"].append({"timestamp": row["timestamp"], "date": row["date"], "target": "long" if target else "cash", "sma20": float(fast), "sma50": float(slow)})
                previous_signal = target
            value = cash + shares * row["close"]
            peak = max(peak, value)
            drawdown = (value / peak - 1) * 100
            worst = min(worst, drawdown)
            base["nav"].append({"timestamp": row["timestamp"], "date": row["date"], "cash": float(cash), "shares": shares,
                                "close": float(row["close"]), "equity": float(value), "drawdown_pct": float(drawdown)})
        base["summary"] = {"initial_capital_twd": float(initial), "ending_cash_twd": float(cash), "ending_shares": shares,
                           "ending_equity_twd": float(value), "price_strategy_return_pct": float((value / initial - 1) * 100),
                           "close_to_close_max_drawdown_pct": float(worst), "commission_twd": float(total_commission), "sell_tax_twd": float(total_tax),
                           "fill_count": len(base["fills"]), "warmup_bars": 50, "start_date": rows[49]["date"], "end_date": rows[-1]["date"],
                           "forced_liquidation": False}
        base["benchmark"] = _benchmark(benchmark_bars, rows, 49)
        # Hash only validated engine inputs, not arbitrary caller metadata.
        digest = {"bars": [{key: str(value) if isinstance(value, Decimal) else value for key, value in row.items()} for row in rows],
                  "settings": {key: str(value) for key, value in config.items()},
                  "events": [{"kind": event["kind"], "timestamp": event["timestamp"]} for event in events],
                  "expected_observations_checked": expected is not None, "version": VERSION}
        base["experiment_id"] = hashlib.sha256(json.dumps(digest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        base["status"] = "completed_experiment"
        return base
    except (ValueError, OverflowError, DecimalException) as error:
        # No partial result or apparently successful return on invalid data.
        base.update(blockers=[str(error)], fills=[], signals=[], skipped=[], nav=[], summary=None)
        return base
