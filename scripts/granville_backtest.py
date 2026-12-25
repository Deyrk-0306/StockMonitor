"""How Granville entry signals did historically, compared with the same stocks on the same day.

    python scripts/granville_backtest.py

Settings are chosen on the earlier years only and then checked on the later ones.
Only public tickers are requested. Known limits are written into the result.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from scripts.agent import granville  # noqa: E402
from scripts.web.market import MarketRoutes  # noqa: E402

OUTPUT = os.path.join(ROOT, "docs", "granville-backtest.json")
PERIODS = (20, 50, 60, 120, 200, 240)
HORIZONS = (20, 60)
SPLIT = 0.6
COST = 0.6  # % round trip: 0.1425% fee twice plus 0.3% tax


def load(symbols, fetch, range_value="10y"):
    """Close matrix, days by stocks. NaN where a stock has no bar."""
    found = {s: {row["date"]: row["close"] for row in rows if row["close"]} for s, rows in granville.history(symbols, lambda url: fetch(url, 40), range_value).items()}
    counts = {}
    for rows in found.values():
        for day in rows:
            counts[day] = counts.get(day, 0) + 1
    days = sorted(day for day, count in counts.items() if count >= len(found) * 0.2)  # stray bars are not trading days
    return days, list(found), np.array([[found[s].get(day, np.nan) for s in found] for day in days])


def entries(close, period, touch=1.0, flat=0.2):
    """Vector form of granville.signals for buy 1, 2 and 3."""
    def lag(x, n):
        return np.vstack([np.full((n, x.shape[1]), np.nan), x[:-n]])
    total = np.vstack([np.zeros((1, close.shape[1])), np.cumsum(np.nan_to_num(close), axis=0)])
    seen = np.vstack([np.zeros((1, close.shape[1])), np.cumsum(np.isfinite(close), axis=0)])
    ma = np.full_like(close, np.nan)
    ma[period - 1:] = np.where(seen[period:] - seen[:-period] == period, (total[period:] - total[:-period]) / period, np.nan)
    with np.errstate(invalid="ignore"):
        slope, prior = (ma / lag(ma, 5) - 1) * 100, (lag(ma, 5) / lag(ma, 10) - 1) * 100
        prev, before, mp, mb = lag(close, 1), lag(close, 2), lag(ma, 1), lag(ma, 2)
        cross, up = (prev <= mp) & (close > ma), slope > flat
        above = np.any([lag(close, n) > lag(ma, n) for n in range(2, 6)], axis=0)
        return {1: cross & (prior < -flat) & (slope >= -flat), 2: cross & up & (prior > flat) & above,
                3: up & (before > mb) & (prev > mp) & (close > ma) & (prev < before) & (close > prev) & ((prev / mp - 1) * 100 <= touch)}


def forward(close, horizon):
    """Buy at the next close, so the signal day itself is never traded."""
    result = np.full_like(close, np.nan)
    result[:-horizon - 1] = (close[horizon + 1:] / close[1:-horizon] - 1) * 100
    with np.errstate(invalid="ignore"):
        jump = np.abs(close[1:] / close[:-1] - 1) > 0.115  # beyond the daily limit: an unadjusted corporate action
    bad = np.vstack([np.zeros((1, close.shape[1])), np.cumsum(jump, axis=0)])
    result[:-horizon - 1][(bad[horizon + 1:] - bad[1:-horizon]) > 0] = np.nan
    return result


def measure(hit, returns, days, start, end):
    """Excess over the average of all stocks that day; months are the independent unit."""
    usable = np.isfinite(returns)
    market = np.nanmean(np.where(usable, returns, np.nan), axis=1, keepdims=True)
    chosen = hit & usable
    chosen[:start], chosen[end:] = False, False
    if chosen.sum() < 30:
        return None
    excess, months = (returns - market)[chosen], np.array([days[i][:7] for i in np.nonzero(chosen)[0]])
    means = np.array([excess[months == month].mean() for month in np.unique(months)])
    error = means.std(ddof=1) / np.sqrt(len(means))
    return {"signals": int(chosen.sum()), "months": len(means), "return_pct": round(float(returns[chosen].mean()), 2), "excess_pct": round(float(excess.mean()), 2),
            "monthly_excess_pct": round(float(means.mean()), 2), "t": round(float(means.mean() / error), 2) if error else 0.0,
            "win_rate_pct": round(float((returns[chosen] > COST).mean() * 100), 1), "beat_rate_pct": round(float((excess > 0).mean() * 100), 1)}


def run(close, days):
    split, rows = int(len(days) * SPLIT), []
    with np.errstate(all="ignore"):
        ahead = {horizon: forward(close, horizon) for horizon in HORIZONS}
        for period in PERIODS:
            for rule, hit in entries(close, period).items():
                for horizon, returns in ahead.items():
                    early = measure(hit, returns, days, 0, split - horizon - 1)  # no overlap with the later years
                    late = measure(hit, returns, days, split, len(days))
                    rows.append({"period": period, "rule": rule, "horizon": horizon, "early": early, "late": late})
    ranked = sorted((row for row in rows if row["early"] and row["late"]), key=lambda row: -row["early"]["t"])
    return {"from": days[0], "split": days[split], "to": days[-1], "stocks": close.shape[1], "tested": len(rows), "chosen_on_early": ranked[:3], "all": rows}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    import warnings
    warnings.simplefilter("ignore", RuntimeWarning)
    companies = granville.pool()
    days, symbols, close = load([row["symbol"] for row in companies], MarketRoutes._fetch_yahoo_json)
    report = {"run_at": datetime.now(granville.TAIPEI).isoformat(timespec="seconds"), **run(close, days),
              "limits": ["樣本是現在獲利最高的公司，已倒閉或衰退的公司不在內，報酬偏樂觀；因此主要看和同日同一批股票平均的差距", "收盤價未計入股利", f"勝率以扣除約 {COST}% 來回成本後為正計算；報酬與差距未扣成本", "測試了多組設定，其中少數看起來有效可能只是巧合"]}
    with open(OUTPUT, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=1)
    print({key: report[key] for key in ("from", "split", "to", "stocks", "tested")})
    show = lambda part: "   -  " if not part else f"n={part['signals']:5d} ex={part['excess_pct']:+.2f} mon={part['monthly_excess_pct']:+.2f} t={part['t']:+.2f} win={part['win_rate_pct']} beat={part['beat_rate_pct']}"
    for row in sorted(report["all"], key=lambda r: (r["horizon"], r["rule"], r["period"])):
        print(f"買{row['rule']} MA{row['period']:<3} {row['horizon']}日 | 前 {show(row['early'])} | 後 {show(row['late'])}")


if __name__ == "__main__":
    main()
