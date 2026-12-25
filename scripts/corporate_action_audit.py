"""Pure, bounded comparison of observed source events with curated official facts.

This is not an event feed, price adjustment, portfolio mutation, or certification.
The only default case is 0050's 2025 split, manually checked against TWSE sources.
"""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
import math
import re


VERSION = "corporate-action-audit-v1"
_RECORDS = ({
    "record_id": "TWSE-0050-2025-split-4-to-1-v1", "symbol": "0050.TW", "kind": "splits",
    "numerator": 4, "denominator": 1, "ratio_basis": "new_units_per_old_unit",
    "comparison_date": "2025-06-18", "date_basis": "new_units_first_trading_day",
    "timezone": "Asia/Taipei", "last_old_units_trading_date": "2025-06-10",
    "suspension_start": "2025-06-11", "suspension_end": "2025-06-17",
    "new_units_exchange_record_date": "2025-06-18", "nav_operation_date": "2025-06-11",
    "ex_date": None, "verified_on": "2026-10-23", "verification": "manual_bounded_official_record",
    "sources": [
        {"url": "https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d696b406fc0196ce27c2e90063.pdf", "provider": "臺灣證券交易所", "published_date": "2025-05-14", "locator": "第1頁", "role": "exchange_split_schedule", "sha256": "33a58af2b6377f381d250406ed750999756508c2d96f7a2f45443201d50cbcb7"},
        {"url": "https://www.twse.com.tw/zh/ETFortune/announcement?company=A00005&date=20250617&fund=0050&seq=1&type=other", "provider": "元大投信申報／TWSE ETF e添富", "published_date": "2025-06-17", "locator": "說明第3項之一、三及第4項", "role": "issuer_final_units_and_resumption_schedule"},
    ],
},)
LIMITATIONS = "僅核對列出的人工查證個案，不是完整公司行動清單。matched 僅表示指定比率與日期錨點相符，非已驗證還原價格、配息再投資或含息報酬；不得自動改持股、成本或K線。公告的恢復交易／換發基準日不是通用除權息日，來源日期語義未核實時不強行視為相同。"


def verified_records():
    """Return a detached copy; callers cannot mutate the curated evidence registry."""
    return deepcopy(list(_RECORDS))


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("audit date must be YYYY-MM-DD")
    return date.fromisoformat(value).isoformat()


def _ratio(numerator, denominator):
    for value in (numerator, denominator):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError("split ratio must have two positive finite numbers")
    return Fraction(str(numerator)) / Fraction(str(denominator))


def _observed(event):
    if not isinstance(event, dict):
        raise ValueError("observed event must be an object")
    kind = event.get("kind")
    if kind not in {"splits", "dividends"}:
        raise ValueError("unsupported observed event kind")
    # market_store.normalize_events emits timestamp; raw Yahoo uses date.
    stamp = event.get("timestamp", event.get("date"))
    if isinstance(stamp, bool) or not isinstance(stamp, int):
        raise ValueError("observed event needs integer Unix seconds")
    try:
        day = datetime.fromtimestamp(stamp, timezone(timedelta(hours=8))).date().isoformat()
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("invalid observed event timestamp") from exc
    result = {"kind": kind, "date": day, "timestamp": stamp, "date_basis": "source_event_timestamp_in_Asia_Taipei"}
    if kind == "splits":
        _ratio(event.get("numerator"), event.get("denominator"))
        result.update(numerator=event["numerator"], denominator=event["denominator"])
    return result


def audit(symbol, observed_events, *, source_status="available", window_start=None, window_end=None, evidence_records=None):
    """Compare a single observed snapshot, without IO or mutation.

    observed_events: market_store.normalize_events(payload) list, or None when no
    source response exists. [] means a successfully parsed source had no events.
    Both ISO window bounds must be supplied to assert a missing expected event.
    They describe the source query's coverage, never inferred from unrelated bars.
    source_status is available/live/cache/stale/unavailable/missing. Stale is retained
    evidence after a failed refresh, not a successful absence confirmation.
    """
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9^.=_:-]{1,32}", symbol):
        raise ValueError("invalid audit symbol")
    if source_status not in {"available", "live", "cache", "stale", "unavailable", "missing"}:
        raise ValueError("invalid observed source status")
    if (window_start is None) != (window_end is None):
        raise ValueError("both source window bounds required")
    if window_start is not None and _day(window_start) > _day(window_end):
        raise ValueError("reversed source window")
    records = verified_records() if evidence_records is None else deepcopy(evidence_records)
    if not isinstance(records, list) or len(records) > 100:
        raise ValueError("evidence_records must be a bounded list")
    records = [record for record in records if isinstance(record, dict) and record.get("symbol") == symbol]
    output = {"version": VERSION, "symbol": symbol, "status": "out_of_scope", "source_status": source_status,
              "window": {"start": window_start, "end": window_end}, "records": [],
              "backtest_eligible": False, "adjustments_applied": False, "complete_event_history": False,
              "limitations": LIMITATIONS}
    if not records:
        output["reason"] = "no_curated_official_case_for_symbol"
        return output
    unavailable = observed_events is None or source_status in {"stale", "unavailable", "missing"}
    if observed_events is not None and (not isinstance(observed_events, list) or len(observed_events) > 50000):
        raise ValueError("observed_events must be a bounded list or None")
    events = [] if unavailable else [_observed(item) for item in observed_events]
    for record in records:
        if record.get("kind") != "splits" or record.get("date_basis") != "new_units_first_trading_day" or not record.get("sources"):
            raise ValueError("unsupported or untraceable curated evidence")
        expected_day = _day(record.get("comparison_date"))
        expected_ratio = _ratio(record.get("numerator"), record.get("denominator"))
        item = {"evidence": record, "status": "not_evaluated", "observed": []}
        if unavailable:
            item.update(status="source_unavailable", reason="no_successful_current_observation")
        elif window_start is None:
            item.update(status="coverage_unknown", reason="query_window_not_supplied")
        elif not window_start <= expected_day <= window_end:
            item.update(status="out_of_scope", reason="official_case_outside_observed_query_window")
        else:
            # Compare date first; do not mistake unrelated splits for this case.
            same_day = [event for event in events if event["kind"] == "splits" and event["date"] == expected_day]
            if same_day:
                item["observed"] = same_day
                consistent = all(_ratio(event["numerator"], event["denominator"]) == expected_ratio for event in same_day)
                item.update(status="matched" if consistent else "conflict", reason="ratio_and_trading_date_anchor_match" if consistent else "ratio_conflict_at_trading_date_anchor")
            else:
                # Operational/NAV/suspension dates are not automatically equal to
                # first-trading dates. Flag for manual semantics review, not repair.
                schedule_days = {record.get(key) for key in ("nav_operation_date", "suspension_start", "new_units_exchange_record_date")}
                ambiguous = [event for event in events if event["kind"] == "splits" and event["date"] in schedule_days]
                item["observed"] = ambiguous
                item.update(status="conflict" if ambiguous else "missing_source_event", reason="date_semantics_need_review" if ambiguous else "official_case_not_listed_by_successful_source_in_window")
        output["records"].append(item)
    states = {item["status"] for item in output["records"]}
    output["status"] = next((status for status in ("source_unavailable", "conflict", "missing_source_event", "coverage_unknown", "matched", "out_of_scope") if status in states), "out_of_scope")
    return output
