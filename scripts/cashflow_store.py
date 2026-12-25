"""Versioned MOPS cash-flow summaries and transparent trailing-12-month arithmetic.

The summary has no capital expenditure detail: never label OCF + ICF as FCF.
Query periods are request metadata, not filing timestamps or point-in-time data.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import math
import os
import re
from contextlib import closing
from datetime import date, datetime, timezone
from html.parser import HTMLParser

if __package__:
    from . import research_store, fundamentals_store
else:
    import research_store, fundamentals_store

SOURCE_URL = "https://mopsov.twse.com.tw/mops/web/ajax_t163sb20"
PAGE_URL = "https://mopsov.twse.com.tw/mops/web/t163sb20"
MARKETS = {"TWSE": ("sii", "上市", ".TW"), "TPEx": ("otc", "上櫃", ".TWO")}
FIELDS = {
    "operating": "營業活動之淨現金流入（流出）",
    "investing": "投資活動之淨現金流入（流出）",
    "financing": "籌資活動之淨現金流入（流出）",
    "fx_effect": "匯率變動對現金及約當現金之影響",
    "net_change": "本期現金及約當現金增加（減少）數",
    "cash_begin": "期初現金及約當現金餘額",
    "cash_end": "期末現金及約當現金餘額",
}
FLOW_KEYS = ("operating", "investing", "financing")


def period_end(year: int, quarter: int) -> str:
    if isinstance(year, bool) or isinstance(quarter, bool) or not isinstance(year, int) or not isinstance(quarter, int) or not 2013 <= year <= 2200 or quarter not in (1, 2, 3, 4):
        raise ValueError("invalid cash-flow year or quarter")
    month = quarter * 3
    return date(year, month, calendar.monthrange(year, month)[1]).isoformat()


def request_parameters(market: str, year: int, quarter: int) -> dict:
    period_end(year, quarter)
    if market not in MARKETS:
        raise ValueError("invalid cash-flow market")
    return {"step": "1", "firstin": "true", "off": "1", "isQuery": "Y",
            "TYPEK": MARKETS[market][0], "year": str(year - 1911), "season": f"{quarter:02d}"}


class _Tables(HTMLParser):
    """Read plain table cell text without a browser or an extra dependency."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self.stack, self.text = [], [], []
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.ignored += 1
        if tag == "table":
            self.stack.append({"rows": [], "row": None, "cell": None})
        elif self.stack:
            table = self.stack[-1]
            if tag == "tr":
                table["row"] = []
            elif tag in {"td", "th"}:
                table["cell"] = []

    def handle_data(self, data):
        if self.ignored:
            return
        self.text.append(data)
        if self.stack and self.stack[-1]["cell"] is not None:
            self.stack[-1]["cell"].append(data)

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.ignored = max(0, self.ignored - 1)
        if not self.stack:
            return
        table = self.stack[-1]
        if tag in {"td", "th"} and table["cell"] is not None:
            if table["row"] is not None:
                table["row"].append(re.sub(r"\s+", "", "".join(table["cell"])))
            table["cell"] = None
        elif tag == "tr" and table["row"] is not None:
            table["rows"].append(table["row"])
            table["row"] = None
        elif tag == "table":
            self.tables.append(self.stack.pop()["rows"])


def normalize(market: str, year: int, quarter: int, html: str) -> list[dict]:
    request_parameters(market, year, quarter)
    if not isinstance(html, str) or not html or len(html) > 12_000_000:
        raise ValueError("invalid cash-flow response")
    parser = _Tables()
    parser.feed(html)
    text = re.sub(r"\s+", "", "".join(parser.text))
    if "單位：新台幣仟元" not in text or MARKETS[market][1] + "公司第" + "一二三四"[quarter - 1] + "季資料" not in text:
        raise ValueError("cash-flow response has wrong market, quarter, unit or an access error")
    headers = ["公司代號", "公司名稱", *FIELDS.values()]
    rows, symbols = [], set()
    for table in parser.tables:
        if not table or table[0][:1] != ["公司代號"]:
            continue
        if table[0] != headers:
            raise ValueError("cash-flow schema changed")
        for cells in table[1:]:
            if cells == headers:
                continue
            if len(cells) != len(headers) or not research_store.CODE_RE.fullmatch(cells[0]) or cells[0] in symbols:
                raise ValueError("invalid or duplicate cash-flow row")
            symbols.add(cells[0])
            values = {key: fundamentals_store._number(value) for key, value in zip(FIELDS, cells[2:])}
            rows.append({"symbol": cells[0] + MARKETS[market][2], "name": cells[1], "values": values})
    if not rows:
        raise ValueError("cash-flow response contains no companies")
    return sorted(rows, key=lambda row: row["symbol"])


def _schema(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS cashflow_snapshots (
            id INTEGER PRIMARY KEY, market TEXT NOT NULL, period_end TEXT NOT NULL,
            source_url TEXT NOT NULL, request_json TEXT NOT NULL, fetched_at TEXT NOT NULL,
            last_checked_at TEXT NOT NULL, record_count INTEGER NOT NULL,
            checksum TEXT NOT NULL, raw_html TEXT NOT NULL,
            UNIQUE (market, period_end, checksum)
        );
        CREATE TABLE IF NOT EXISTS cashflow_rows (
            snapshot_id INTEGER NOT NULL REFERENCES cashflow_snapshots(id),
            symbol TEXT NOT NULL, name TEXT NOT NULL, values_json TEXT NOT NULL,
            PRIMARY KEY (snapshot_id, symbol)
        );
        CREATE INDEX IF NOT EXISTS cashflow_symbol ON cashflow_rows(symbol);
    """)


def save_snapshot(market, year, quarter, html, *, path=None, fetched_at=None):
    rows = normalize(market, year, quarter, html)
    period = period_end(year, quarter)
    observed = fetched_at or datetime.now(timezone.utc).isoformat()
    checksum = hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()
    with closing(research_store._connect(path or research_store.DB_PATH)) as connection, connection:
        _schema(connection)
        existing = connection.execute("SELECT id FROM cashflow_snapshots WHERE market=? AND period_end=? AND checksum=?", (market, period, checksum)).fetchone()
        if existing:
            snapshot_id = existing["id"]
            connection.execute("UPDATE cashflow_snapshots SET last_checked_at=? WHERE id=?", (observed, snapshot_id))
        else:
            cursor = connection.execute("INSERT INTO cashflow_snapshots (market, period_end, source_url, request_json, fetched_at, last_checked_at, record_count, checksum, raw_html) VALUES (?,?,?,?,?,?,?,?,?)",
                                        (market, period, SOURCE_URL, json.dumps(request_parameters(market, year, quarter)), observed, observed, len(rows), checksum, html))
            snapshot_id = cursor.lastrowid
            connection.executemany("INSERT INTO cashflow_rows VALUES (?,?,?,?)", [(snapshot_id, row["symbol"], row["name"], json.dumps(row["values"], allow_nan=False)) for row in rows])
    return {"market": market, "period_end": period, "snapshot_id": snapshot_id, "record_count": len(rows), "changed": not bool(existing)}


def refresh_periods(market, *, path=None):
    """Use the dominant latest general-industry income period, not a guessed release date."""
    if market not in MARKETS:
        raise ValueError("invalid market")
    path = path or research_store.DB_PATH
    if not os.path.exists(path):
        raise ValueError("請先更新台股財報，才能確認現金流查詢期末。")
    with closing(research_store._connect(path)) as connection:
        if not research_store._has_table(connection, "fundamental_snapshots"):
            raise ValueError("請先更新台股財報。")
        snapshot = fundamentals_store._latest(connection, market, "income")
        row = connection.execute("SELECT period_end, COUNT(*) AS n FROM fundamental_rows WHERE snapshot_id=? GROUP BY period_end ORDER BY n DESC, period_end DESC LIMIT 1", (snapshot["snapshot_id"],)).fetchone() if snapshot else None
    if not row:
        raise ValueError("缺少可用損益表期末，暫不猜測現金流期間。")
    anchor = date.fromisoformat(row["period_end"])
    current = (anchor.year, anchor.month // 3)
    return [current] if current[1] == 4 else [current, (anchor.year - 1, 4), (anchor.year - 1, current[1])]


def _source(row):
    result = dict(row)
    result["request_parameters"] = json.loads(result.pop("request_json"))
    result.update(source_reported_date=None, filed_at=None, available_at=None, period_basis="request_parameters", basis="year_to_date", unit="TWD_thousand")
    return result


def coverage(*, path=None):
    result = {"ready": False, "markets": {}}
    path = path or research_store.DB_PATH
    if not os.path.exists(path):
        return result
    with closing(research_store._connect(path)) as connection:
        if not research_store._has_table(connection, "cashflow_snapshots"):
            return result
        for market in MARKETS:
            rows = connection.execute("""SELECT id AS snapshot_id, market, period_end, source_url, request_json, fetched_at, last_checked_at, record_count, checksum
                FROM cashflow_snapshots AS s WHERE market=? AND id=(SELECT id FROM cashflow_snapshots AS latest
                    WHERE latest.market=s.market AND latest.period_end=s.period_end ORDER BY last_checked_at DESC, id DESC LIMIT 1)
                ORDER BY period_end DESC""", (market,)).fetchall()
            result["markets"][market] = [_source(row) for row in rows]
            result["ready"] = result["ready"] or bool(rows)
    return result


def calculate_ttm(period: str, components: dict) -> dict:
    """Do not sum YTD quarters or annualize half-year figures."""
    end = date.fromisoformat(period)
    quarter = end.month // 3
    if period_end(end.year, quarter) != period:
        raise ValueError("period must be a calendar quarter end")
    requirements = {"current_ytd": (period, 1)}
    if quarter != 4:
        requirements.update(prior_year_full=(f"{end.year - 1}-12-31", 1), prior_year_ytd=(period_end(end.year - 1, quarter), -1))
    for label, (required, _) in requirements.items():
        component = components.get(label)
        if component and component.get("period_end") != required:
            raise ValueError("cash-flow component period mismatch")
    values, statuses, missing = {}, {}, []
    for key in FLOW_KEYS:
        terms = [components.get(label, {}).get("values", {}).get(key) for label in requirements]
        if any(value is None for value in terms):
            values[key], statuses[key] = None, "missing"
            missing.extend(label + ":" + key for label, value in zip(requirements, terms) if value is None)
        elif not all(isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) for value in terms):
            raise ValueError("invalid cash-flow component")
        else:
            total = sum(value * sign for value, (_, sign) in zip(terms, requirements.values()))
            if not math.isfinite(total):
                raise ValueError("non-finite trailing cash flow")
            values[key], statuses[key] = total, "available"
    start = date(end.year, 1, 1) if quarter == 4 else date(end.year - 1, end.month + 1, 1)
    return {"period_start": start.isoformat(),
            "period_end": period, "values": values, "statuses": statuses, "missing_components": missing,
            "requirements": {label: required for label, (required, _) in requirements.items()},
            "formula": "全年值" if quarter == 4 else "本年累計 + 前一年全年 − 前一年同期累計"}


def profile(symbol, *, path=None):
    symbol = str(symbol).strip().upper()
    if not re.fullmatch(r"[0-9A-Z]{4,8}\.(TW|TWO)", symbol):
        raise ValueError("use a Taiwan company symbol with .TW or .TWO")
    market = "TPEx" if symbol.endswith(".TWO") else "TWSE"
    result = {"symbol": symbol, "market": market, "ready": False, "current": None, "ttm": None, "components": {},
              "backtest_eligible": False, "fcf": None, "fcf_status": "capex_not_in_summary",
              "limitations": "期間依公開彙總查詢參數；取得時間不是申報時間。歷史數值可能重編或分類變更，尚未核對合併範圍及重編一致性；不供歷史回測。無資本支出明細，不能計算自由現金流。金融業現金流應同類比較。"}
    path = path or research_store.DB_PATH
    if not os.path.exists(path):
        return result
    with closing(research_store._connect(path)) as connection:
        if not research_store._has_table(connection, "cashflow_snapshots"):
            return result
        connection.execute("BEGIN")
        # Prefer this company's income period so stale cash-flow rows cannot silently stand in.
        income = fundamentals_store._section(connection, market, "income", symbol) if research_store._has_table(connection, "fundamental_snapshots") else {}
        target = income.get("period_end")
        if not target:
            row = connection.execute("SELECT MAX(period_end) AS period FROM cashflow_snapshots WHERE market=?", (market,)).fetchone()
            target = row["period"]
        if not target:
            return result
        ttm = calculate_ttm(target, {})
        for label, period in ttm["requirements"].items():
            snapshot = connection.execute("SELECT id AS snapshot_id, market, period_end, source_url, request_json, fetched_at, last_checked_at, record_count, checksum FROM cashflow_snapshots WHERE market=? AND period_end=? ORDER BY last_checked_at DESC, id DESC LIMIT 1", (market, period)).fetchone()
            row = connection.execute("SELECT values_json FROM cashflow_rows WHERE snapshot_id=? AND symbol=?", (snapshot["snapshot_id"], symbol)).fetchone() if snapshot else None
            result["components"][label] = {"period_end": period, "status": "available" if row else "company_not_in_source" if snapshot else "snapshot_missing", "values": json.loads(row["values_json"]) if row else {}, "source": _source(snapshot) if snapshot else None}
        result["current"] = result["components"]["current_ytd"]
        result["ready"] = result["current"]["status"] == "available"
        result["ttm"] = calculate_ttm(target, result["components"])
    return result
