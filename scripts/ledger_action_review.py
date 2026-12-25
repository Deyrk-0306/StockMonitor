"""Bounded read-only comparison prompts, never corporate-action certification."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from fractions import Fraction

MAX_ROWS = 80
TAIPEI = timezone(timedelta(hours=8))
NOTE = ("只比對已保存來源與有效帳本中的拆併股，不是全市場公告或完整事件核對。"
        "日期／比率相符仍須人工確認生效日語義、原部位及券商處理，不能視為官方驗證；"
        "來源無事件可能只是缺資料。起算前事件不應直接重複套入期初部位。"
        "不自動新增、作廢或調整任何股數／價格，也不解除歷史估值阻擋。"
        "不把除息日當配息入帳日；股票股利、減資與現金替代尚未涵蓋。")


def compare(records, sources, *, today):
    manual = [r for r in records if not r["voided"] and r["kind"] == "split" and r["currency"] == "TWD"]
    first = min((r["date"] for r in records if not r["voided"] and (r["currency"] == "TWD" or r.get("to_currency") == "TWD")), default=None)
    rows, paired = [], set()
    for source in sources:
        symbol = source["symbol"]
        events = source.get("split_events", [])
        days = [datetime.fromtimestamp(e["timestamp"], timezone.utc).astimezone(TAIPEI).date().isoformat() for e in events]
        counts = Counter(days)
        for event, day in zip(events, days):
            matches = [r for r in manual if r["symbol"] == symbol and r["date"] == day]
            status = "source_only_needs_review"
            if day > today:
                status = "future_source_event"
            elif first and day < first:
                status = "source_before_book_start"
            elif counts[day] > 1:
                status = "multiple_source_events_same_day"
            elif len(matches) == 1:
                row = matches[0]
                ratio = Fraction(str(event["numerator"]))/Fraction(str(event["denominator"]))
                status = "same_date_ratio_needs_review" if ratio == Fraction(row["split_new"])/Fraction(row["split_old"]) else "ratio_conflict"
            if matches:
                paired.update(r["id"] for r in matches)
            rows.append({"symbol": symbol, "date": day, "status": status,
                         "source_new": str(event["numerator"]), "source_old": str(event["denominator"]),
                         "ledger_new": matches[0]["split_new"] if len(matches) == 1 else None,
                         "ledger_old": matches[0]["split_old"] if len(matches) == 1 else None,
                         "snapshot_id": source["snapshot_id"], "source_url": source["source_url"], "fetched_at": source["fetched_at"]})
    for row in manual:
        if row["id"] not in paired:
            rows.append({"symbol": row["symbol"], "date": row["date"], "status": "ledger_only_coverage_unknown",
                         "source_new": None, "source_old": None, "ledger_new": row["split_new"], "ledger_old": row["split_old"],
                         "snapshot_id": None, "source_url": None, "fetched_at": None})
    rows.sort(key=lambda r: (r["date"], r["symbol"], r["status"]))
    return {"version": "ledger-action-review-v1", "rows": rows[:MAX_ROWS], "total_observed_rows": len(rows),
            "truncated": len(rows) > MAX_ROWS or any(s.get("split_events_truncated", False) for s in sources),
            "complete_event_history": False, "changes_applied": False, "note": NOTE}
