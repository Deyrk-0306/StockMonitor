"""Fixed, source-linked local PRICE experiments; never portfolio transactions."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

try:
    from . import corporate_action_audit, market_quality, market_store, research_store, strategy_replay
except ImportError:
    import corporate_action_audit, market_quality, market_store, research_store, strategy_replay


VERSION = "fixed-price-experiment-v2"
RUN_RE = re.compile(r"^[a-f0-9]{64}$")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _identity(payload):
    cache = payload.get("cache") or {}
    return {"snapshot_id": cache.get("snapshot_id"), "source_url": cache.get("source_url"),
            "content_checksum": hashlib.sha256(_json({key: value for key, value in payload.items() if key not in {"cache", "daily_quality", "official_action_audit"}}).encode()).hexdigest()}


def _audit_identity(audit):
    return {key: audit.get(key) for key in ("version", "status", "window", "records")}


def inspect_payload(symbol, payload, *, end_date=None):
    quality = market_quality.inspect_daily(symbol, payload)
    zone = ZoneInfo(quality["exchange_timezone"])
    days = [datetime.fromtimestamp(row["timestamp"], timezone.utc).astimezone(zone).date().isoformat() for row in quality["bars"]]
    if end_date is not None:
        if not isinstance(end_date, str) or date.fromisoformat(end_date).isoformat() != end_date:
            raise ValueError("explicit end_date must be YYYY-MM-DD")
        selected = [row for row, day in zip(quality["bars"], days) if day <= end_date]
        # Re-inspect the selected original rows, not only the capped issue list.
        selected_payload = json.loads(_json(payload))
        result = selected_payload["chart"]["result"][0]
        indices = [index for index, stamp in enumerate(result["timestamp"]) if datetime.fromtimestamp(stamp, timezone.utc).astimezone(zone).date().isoformat() <= end_date]
        outside = len(quality["bars"]) - len(selected)
        if indices:
            result["timestamp"] = [result["timestamp"][index] for index in indices]
            for field, values in result["indicators"]["quote"][0].items():
                if isinstance(values, list): result["indicators"]["quote"][0][field] = [values[index] for index in indices]
            adjusted = result["indicators"].get("adjclose")
            if adjusted:
                adjusted[0]["adjclose"] = [adjusted[0]["adjclose"][index] for index in indices]
            quality_selected = market_quality.inspect_daily(symbol, selected_payload)
            for key in ("bars", "confirmed_bar_count", "valid_confirmed_bar_count", "invalid_confirmed_bar_count", "invalid_bars", "status"):
                quality[key] = quality_selected[key]
        else:
            quality.update(bars=[], confirmed_bar_count=0, valid_confirmed_bar_count=0, invalid_confirmed_bar_count=0, invalid_bars=[], status="insufficient")
        quality.update(selected_end_date=end_date, outside_selected_end_count=outside,
                       selection_note="使用者明確指定截止日；只限制範圍，區間內缺漏未刪除，來源原始筆數仍保留。")
        days = [day for day in days if day <= end_date]
    events = market_store.normalize_events(payload)
    audit = corporate_action_audit.audit(symbol, events,
        source_status=quality["source"].get("status", "missing"),
        window_start=days[0] if days else None, window_end=days[-1] if days else None)
    return quality, audit, events


def create_run(symbol, range_value, settings, payload, *, benchmark_payload=None, path=None, end_date=None):
    if not isinstance(symbol, str) or not re.fullmatch(r"[0-9A-Z]{4,8}\.(TW|TWO)", symbol):
        raise ValueError("Taiwan symbol required for TWD price experiment")
    if range_value not in {"1y", "2y"} or not isinstance(settings, dict):
        raise ValueError("invalid price experiment range/settings")
    if set(settings) - set(strategy_replay.REQUIRED_SETTINGS) - {"expected_timestamps"}:
        raise ValueError("unsupported experiment assumption")
    quality, audit, events = inspect_payload(symbol, payload, end_date=end_date)
    source = payload.get("cache") or {}
    blockers = []
    if source.get("status") not in {"live", "cache"}:
        blockers.append("source_not_currently_available")
    if source.get("source_url") != market_store.source_url(symbol, range_value, "1d"):
        blockers.append("source_query_contract_mismatch")
    if payload["chart"]["result"][0].get("meta", {}).get("currency") != "TWD":
        blockers.append("TWD_quote_currency_not_confirmed")
    if audit["status"] in {"missing_source_event", "conflict", "source_unavailable", "coverage_unknown"}:
        blockers.append("official_corporate_action_" + audit["status"])
    benchmark, benchmark_quality, benchmark_audit, benchmark_reason = None, None, None, "benchmark_source_unavailable"
    if benchmark_payload is not None:
        try:
            benchmark_quality, benchmark_audit, benchmark_events = inspect_payload("0050.TW", benchmark_payload, end_date=end_date)
            if (benchmark_quality["status"] == "available"
                    and benchmark_quality["source"].get("status") in {"live", "cache"}
                    and benchmark_quality["source"].get("source_url") == market_store.source_url("0050.TW", range_value, "1d")
                    and benchmark_payload["chart"]["result"][0].get("meta", {}).get("currency") == "TWD"
                    and benchmark_audit["status"] not in {"missing_source_event", "conflict", "source_unavailable", "coverage_unknown"}
                    and not any(event["kind"] == "splits" for event in benchmark_events)):
                benchmark = benchmark_quality["bars"]
                benchmark_reason = None
            else:
                benchmark_reason = "benchmark_quality_or_corporate_action_unverified"
        except (ValueError, TypeError):
            benchmark_reason = "benchmark_source_invalid"
    report = strategy_replay.replay(quality["bars"], settings=settings,
                                   events=events if not blockers else None, benchmark_bars=benchmark)
    if blockers:
        report.update(status="blocked", blockers=blockers + report["blockers"],
                      fills=[], signals=[], skipped=[], nav=[], summary=None)
    if benchmark_reason:
        report["benchmark"] = {"price_return_pct": None, "reason": benchmark_reason,
                               "total_return": False, "corporate_actions_verified": False}
    raw_inputs = {"bars": quality["bars"], "events": events, "benchmark_bars": benchmark}
    manifest = {"version": VERSION, "engine_version": strategy_replay.VERSION,
                "audit_version": corporate_action_audit.VERSION, "symbol": symbol, "range": range_value,
                "settings": settings, "selected_end_date": end_date, "inputs": raw_inputs,
                "source_identity": _identity(payload), "source_available": source.get("status") in {"live", "cache"},
                "official_audit": _audit_identity(audit), "benchmark_reason": benchmark_reason,
                "benchmark_identity": _identity(benchmark_payload) if benchmark_payload else None}
    run_id = hashlib.sha256(_json(manifest).encode()).hexdigest()
    for item in (quality, benchmark_quality):
        if item is not None:
            item.pop("bars", None)
    run = {"run_id": run_id, "version": VERSION, "created_at": datetime.now(timezone.utc).isoformat(),
           "symbol": symbol, "range": range_value, "end_date": end_date, "settings": settings, "source": source,
           "quality": quality, "official_audit": audit, "benchmark_quality": benchmark_quality,
           "benchmark_audit": benchmark_audit, "report": report, "inputs": raw_inputs,
           "private_holdings_used": False, "trading_enabled": False}
    with closing(research_store._connect(path or research_store.DB_PATH)) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS price_experiment_runs (run_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload_json TEXT NOT NULL)")
        connection.execute("INSERT OR IGNORE INTO price_experiment_runs VALUES (?,?,?)", (run_id, run["created_at"], _json(run)))
        return json.loads(connection.execute("SELECT payload_json FROM price_experiment_runs WHERE run_id=?", (run_id,)).fetchone()[0])


def read_run(run_id, *, path=None):
    if not isinstance(run_id, str) or not RUN_RE.fullmatch(run_id):
        raise ValueError("invalid price experiment ID")
    import os
    database = path or research_store.DB_PATH
    if not os.path.isfile(database):
        return None
    from pathlib import Path
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        if not research_store._has_table(connection, "price_experiment_runs"):
            return None
        row = connection.execute("SELECT payload_json FROM price_experiment_runs WHERE run_id=?", (run_id,)).fetchone()
    return json.loads(row[0]) if row else None
