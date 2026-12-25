"""Read-only audit of the current local research data, NOT a backtest engine.

Snapshot persistence proves what this application observed, not when every
historical investor could have known it. No input flag can certify these stores
as point-in-time or produce a performance estimate.
"""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

try:
    from . import research_store
except ImportError:
    import research_store


VERSION = "backtest-readiness-v2"
TABLES = ("universe_snapshots", "revenue_snapshots", "fundamental_snapshots",
          "cashflow_snapshots", "market_snapshots", "market_bars", "market_events", "screening_runs",
          "institutional_snapshots", "announcement_snapshots", "price_experiment_runs")


def _inventory(path: str) -> dict[str, Any]:
    """Inspect only known public-data tables; never create or migrate the DB."""
    result = {"status": "missing", "counts": {name: 0 for name in TABLES},
              "daily_symbols": [], "benchmark_daily_snapshots": 0,
              "note": "筆數為儲存筆數，可能包含多個版本，並非歷史完整度。"}
    database = Path(path).resolve()
    if not database.is_file():
        return result
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in TABLES:
                if table in tables:
                    # Table names come exclusively from the constant allowlist.
                    result["counts"][table] = connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            if "market_snapshots" in tables:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(market_snapshots)")}
                if {"symbol", "interval"}.issubset(columns):
                    result["daily_symbols"] = [row[0] for row in connection.execute(
                        "SELECT DISTINCT symbol FROM market_snapshots WHERE interval='1d' ORDER BY symbol")]
                    result["benchmark_daily_snapshots"] = connection.execute(
                        "SELECT COUNT(*) FROM market_snapshots WHERE interval='1d' AND symbol='0050.TW'").fetchone()[0]
            result["status"] = "available"
    except (sqlite3.Error, OSError, ValueError):
        # Do not leak a local path, SQL, or partially read counts as reliable.
        result.update(status="unreadable", counts={name: 0 for name in TABLES},
                      daily_symbols=[], benchmark_daily_snapshots=0)
    return result


def _number(value: Any, *, positive=False) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and (value > 0 if positive else value >= 0))


def _date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
        return parsed if parsed.isoformat() == value else None
    except ValueError:
        return None


def _settings_checks(settings: Any) -> list[dict[str, Any]]:
    config = settings if isinstance(settings, dict) else {}
    costs = config.get("costs") if isinstance(config.get("costs"), dict) else {}
    cost_fields = ("commission_bps_per_side", "sell_tax_bps", "slippage_bps_per_side", "minimum_commission_twd")
    costs_ok = (all(_number(costs.get(key)) for key in cost_fields)
                and all(costs[key] <= 10000 for key in cost_fields if key.endswith("bps") or "bps_" in key)
                and isinstance(costs.get("assumptions"), str) and bool(costs["assumptions"].strip()))
    execution = config.get("execution") if isinstance(config.get("execution"), dict) else {}
    execution_ok = (execution.get("timing") == "next_tradable_open"
                    and execution.get("untradable_policy") == "skip"
                    and _number(execution.get("max_participation_pct"), positive=True)
                    and execution["max_participation_pct"] <= 100)
    validation = config.get("validation") if isinstance(config.get("validation"), dict) else {}
    dates = [_date(validation.get(key)) for key in ("train_start", "train_end", "test_start", "test_end")]
    validation_ok = (all(item is not None for item in dates) and dates[0] <= dates[1] < dates[2] <= dates[3]
                     and validation.get("parameters_frozen") is True)
    strategy = config.get("strategy") if isinstance(config.get("strategy"), dict) else {}
    strategy_ok = (all(isinstance(strategy.get(key), str) and bool(strategy[key].strip())
                       for key in ("rule_version", "entry_rule", "exit_rule", "sizing_rule", "rebalance_rule"))
                   and _number(strategy.get("initial_capital_twd"), positive=True))
    rows = (
        ("cost_model", "交易成本假設", costs_ok,
         "需明列雙邊手續費、最低手續費、賣出稅、雙邊滑價及適用商品／期間；零成本也必須說明，這不是稅率查核。"),
        ("execution_model", "下一可交易時點", execution_ok,
         "需設定 next_tradable_open、不可成交時 skip 及成交量參與上限；仍缺交易日曆、停牌與漲跌停成交驗證。"),
        ("out_of_sample", "樣本外期間", validation_ok,
         "需有效且不重疊的訓練／測試日期及參數凍結宣告；設定齊備不代表已執行樣本外檢驗。"),
        ("strategy_spec", "策略與資金規格", strategy_ok,
         "需版本化進出場、部位大小、再平衡規則與正數初始資金；文字齊備不等於已有可執行策略。"),
    )
    return [{"id": key, "label": label, "status": "configured" if ok else "missing",
             "blocking": not bool(ok), "detail": detail, "scope": "configuration_only"}
            for key, label, ok, detail in rows]


def build_report(*, path: str | None = None, settings: Any = None) -> dict[str, Any]:
    """Return explicit blockers. Settings are inspected, not persisted or run.

    This version deliberately cannot return backtest_eligible=True: the current
    adapters do not provide the provenance contracts needed for an unbiased
    Taiwan cross-sectional fundamental strategy or verified total-return 0050.
    """
    inventory = _inventory(path or research_store.DB_PATH)
    counts = inventory["counts"]
    rows = (
        ("point_in_time", "財報與營收可用時間", "missing",
         "來源出表日、期末日與本機擷取時間不是逐公司原始公告可用時間；尚無完整公告／重編版本時序，避免前視偏誤。"),
        ("historical_universe", "歷史股票池與下市股", "missing",
         "目前公司名單快照不是完整歷史成分，未涵蓋所有下市、合併及停止交易期間，避免存活者偏誤。"),
        ("corporate_actions", "公司行動與價格完整性", "unverified" if counts["market_events"] else "missing",
         "Yahoo 事件與調整收盤僅為來源觀測；尚未逐筆對帳官方分割、除權息及還原規則，缺事件不可視為沒有事件。"),
        ("benchmark_total_return", "0050 同期含息基準", "unverified" if inventory["benchmark_daily_snapshots"] else "missing",
         "尚無驗證過的 0050 配息再投資與分割總報酬序列；有 0050 K 線也不等於含息基準。"),
        ("execution_engine", "完整財報策略成交與損益引擎", "missing",
         "已有單一標的SMA價格實驗的現金帳、成本扣除與假設交易清單，但未完成歷史財報可得時點、官方交易日曆、停牌／漲跌停及多標的選股再平衡；不能把價格實驗視為完整選股回測。"),
    )
    checks = [{"id": key, "label": label, "status": status, "blocking": True,
               "detail": detail, "scope": "data_and_engine"} for key, label, status, detail in rows]
    checks.extend(_settings_checks(settings))
    if inventory["status"] != "available":
        checks.insert(0, {"id": "local_database", "label": "本機研究資料庫", "status": inventory["status"],
                          "blocking": True, "detail": "資料庫不存在或無法讀取；此次檢查不會建立、修改或更新資料。", "scope": "data_and_engine"})
    return {"version": VERSION, "generated_at": datetime.now(timezone.utc).isoformat(),
            "status": "blocked", "backtest_eligible": False, "trading_enabled": False,
            "performance": None, "inventory": inventory, "checks": checks,
            "blockers": [row["id"] for row in checks if row["blocking"]],
            "summary": "僅提供研究準備度檢查，尚不能產生可信策略回測、預期報酬或買賣建議。",
            "settings_note": "configured 僅指設定格式齊備，不代表已驗證、已執行或已儲存。"}
