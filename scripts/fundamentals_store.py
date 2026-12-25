"""Versioned Taiwan financial statements with explicit accounting families."""

from __future__ import annotations

import calendar
import hashlib
import json
import math
import os
import re
from contextlib import closing
from datetime import date, datetime, timezone
from typing import Any

if __package__:
    from . import research_store
else:
    import research_store


SOURCES = {
    "TWSE": {
        "income": "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci",
        "balance": "https://openapi.twse.com.tw/v1/opendata/t187ap07_L_ci",
        "valuation": "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL",
    },
    "TPEx": {
        "income": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci",
        "balance": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap07_O_ci",
        "valuation": "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis",
    },
}
FAMILIES = {"ci": "一般業", "basi": "銀行業", "bd": "證券期貨業", "fh": "金控業", "ins": "保險業", "mim": "異業"}
for _market in SOURCES:
    for _family in FAMILIES:
        if _family == "ci":
            continue
        for _kind, _number_code in (("income", "06"), ("balance", "07")):
            SOURCES[_market][_kind + "_" + _family] = (
                "https://openapi.twse.com.tw/v1/opendata/t187ap" + _number_code + "_L_" + _family
                if _market == "TWSE" else
                "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap" + _number_code + "_O_" + _family
            )
FIELDS = {
    "income": {
        "revenue": "營業收入", "gross_profit": "營業毛利（毛損）淨額",
        "operating_profit": "營業利益（損失）", "net_profit": "本期淨利（淨損）",
        "parent_net_profit": "淨利（淨損）歸屬於母公司業主", "eps": "基本每股盈餘（元）",
    },
    "balance": {
        "assets": "資產總計", "liabilities": "負債總計", "equity": "權益總計",
        "current_assets": "流動資產", "current_liabilities": "流動負債", "book_value_ps": "每股參考淨值",
    },
}


def dataset_parts(dataset: str) -> tuple[str, str | None]:
    if dataset == "valuation":
        return dataset, None
    parts = dataset.split("_", 1)
    return parts[0], parts[1] if len(parts) == 2 else "ci"


def _alias(item: dict[str, Any], keys: tuple[str, ...], *, required=False) -> Any:
    found = [item[key] for key in keys if key in item and str(item[key] if item[key] is not None else "").strip()]
    if len({str(value).strip() for value in found}) > 1:
        raise ValueError("conflicting financial field aliases")
    if required and not any(key in item for key in keys):
        raise ValueError("financial schema changed; required fields missing")
    return found[0] if found else None


def _statement_fields(kind: str, family: str) -> dict[str, tuple[str, ...]]:
    if family == "ci":
        return {key: (field,) for key, field in FIELDS[kind].items()}
    if kind == "balance":
        return {"assets": ("資產總計", "資產總額"), "liabilities": ("負債總計", "負債總額"),
                "equity": ("權益總計", "權益總額"), "current_assets": ("流動資產",),
                "current_liabilities": ("流動負債",), "book_value_ps": ("每股參考淨值",)}
    return {"net_profit": ("本期淨利（淨損）", "本期稅後淨利（淨損）"),
            "parent_net_profit": ("淨利（淨損）歸屬於母公司業主", "淨利（損）歸屬於母公司業主"),
            "eps": ("基本每股盈餘（元）",), "interest_net_income": ("利息淨收益",),
            "non_interest_net_income": ("利息以外淨收益", "利息以外淨損益"),
            "net_income": ("淨收益",), "revenue": ("營業收入",) if family == "ins" else ("收入",) if family == "mim" else ("收益",) if family == "bd" else ()}


def _number(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if text in {"", "-", "--", "－", "N/A", "NA", "不適用"}:
        return None
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    try:
        number = float(text)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("invalid financial number") from exc
    if isinstance(value, bool) or not math.isfinite(number):
        raise ValueError("non-finite financial number")
    return number


def normalize(market: str, dataset: str, payload: Any) -> tuple[str, list[dict[str, Any]]]:
    if market not in SOURCES or dataset not in SOURCES[market]:
        raise ValueError("invalid financial dataset")
    if not isinstance(payload, list) or not payload:
        raise ValueError("empty financial snapshot")
    kind, family = dataset_parts(dataset)
    rows, dates, symbols = [], set(), set()
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("financial row is not an object")
        code_keys = ("Code",) if market == "TWSE" and kind == "valuation" else ("公司代號", "SecuritiesCompanyCode")
        code = str(_alias(item, code_keys, required=True) or "").strip().upper()
        reported_date = research_store._roc_date(_alias(item, ("出表日期", "Date"), required=True))
        dates.add(reported_date)
        if not code and family != "ci" and kind != "valuation" and all(
            not str(value if value is not None else "").strip() for key, value in item.items() if key not in {"出表日期", "Date"}
        ):
            # TPEx publishes dated blank templates for families with no members.
            _alias(item, ("年度", "Year"), required=True)
            _alias(item, ("季別", "Season"), required=True)
            template = _statement_fields(kind, family)
            for key in ({"net_profit", "eps"} if kind == "income" else {"assets", "liabilities", "equity"}):
                _alias(item, template[key], required=True)
            continue
        if not research_store.CODE_RE.fullmatch(code) or code in symbols:
            raise ValueError("invalid or duplicate financial company")
        symbols.add(code)
        if kind == "valuation":
            fields = {"pe": "PEratio", "pb": "PBratio", "dividend_yield_pct": "DividendYield"} if market == "TWSE" else {
                "pe": "PriceEarningRatio", "pb": "PriceBookRatio", "dividend_yield_pct": "YieldRatio"
            }
            period = reported_date
            basis, unit = "exchange_published", "ratio_or_percent"
        else:
            fields = _statement_fields(kind, family)
            year, quarter = str(_alias(item, ("年度", "Year"), required=True) or "").strip(), str(_alias(item, ("季別", "Season"), required=True) or "").strip()
            if not re.fullmatch(r"\d{3}", year) or quarter not in {"1", "2", "3", "4"}:
                raise ValueError("invalid fiscal year or quarter")
            month = int(quarter) * 3
            period = date(int(year) + 1911, month, calendar.monthrange(int(year) + 1911, month)[1]).isoformat()
            if period > reported_date:
                raise ValueError("financial period is after output date")
            basis, unit = ("year_to_date" if kind == "income" else "period_end"), "TWD_thousand_except_per_share_TWD"
        if kind == "valuation":
            if not all(field in item for field in fields.values()):
                raise ValueError("financial schema changed; required fields missing")
            values = {key: _number(item.get(field)) for key, field in fields.items()}
        else:
            required = set(fields) if family == "ci" else {"net_profit", "eps"} if kind == "income" else {"assets", "liabilities", "equity"}
            values = {key: _number(_alias(item, aliases, required=key in required)) for key, aliases in fields.items()}
        if kind == "valuation":
            # The exchanges may publish zero/blank PE for an unusable denominator.
            for key in ("pe", "pb"):
                if values[key] is not None and values[key] <= 0:
                    values[key] = None
            if values["dividend_yield_pct"] is not None and values["dividend_yield_pct"] < 0:
                values["dividend_yield_pct"] = None
        rows.append({"symbol": code + research_store.SOURCES[market][1], "period_end": period,
                     "basis": basis, "unit": unit, "values": values})
    if len(dates) != 1:
        raise ValueError("mixed financial output dates")
    return dates.pop(), sorted(rows, key=lambda row: row["symbol"])


def _schema(connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS fundamental_snapshots (
            id INTEGER PRIMARY KEY,
            market TEXT NOT NULL,
            dataset TEXT NOT NULL,
            source_url TEXT NOT NULL,
            source_reported_date TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            last_checked_at TEXT NOT NULL,
            record_count INTEGER NOT NULL,
            checksum TEXT NOT NULL,
            raw_payload TEXT NOT NULL,
            UNIQUE (market, dataset, checksum)
        );
        CREATE TABLE IF NOT EXISTS fundamental_rows (
            snapshot_id INTEGER NOT NULL REFERENCES fundamental_snapshots(id),
            symbol TEXT NOT NULL,
            period_end TEXT NOT NULL,
            basis TEXT NOT NULL,
            unit TEXT NOT NULL,
            values_json TEXT NOT NULL,
            PRIMARY KEY (snapshot_id, symbol)
        );
        CREATE INDEX IF NOT EXISTS fundamental_symbol ON fundamental_rows(symbol);
    """)


def save_snapshot(market: str, dataset: str, payload: Any, *, path: str | None = None,
                  fetched_at: str | None = None) -> dict[str, Any]:
    path = path or research_store.DB_PATH
    reported_date, rows = normalize(market, dataset, payload)
    observed = fetched_at or datetime.now(timezone.utc).isoformat()
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    checksum = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    with closing(research_store._connect(path)) as connection, connection:
        _schema(connection)
        existing = connection.execute(
            "SELECT id FROM fundamental_snapshots WHERE market = ? AND dataset = ? AND checksum = ?", (market, dataset, checksum)
        ).fetchone()
        if existing:
            snapshot_id, changed = existing["id"], False
            connection.execute("UPDATE fundamental_snapshots SET last_checked_at = ? WHERE id = ?", (observed, snapshot_id))
        else:
            cursor = connection.execute(
                "INSERT INTO fundamental_snapshots (market, dataset, source_url, source_reported_date, fetched_at, last_checked_at, record_count, checksum, raw_payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (market, dataset, SOURCES[market][dataset], reported_date, observed, observed, len(rows), checksum, raw),
            )
            snapshot_id, changed = cursor.lastrowid, True
            connection.executemany(
                "INSERT INTO fundamental_rows (snapshot_id, symbol, period_end, basis, unit, values_json) VALUES (?, ?, ?, ?, ?, ?)",
                [(snapshot_id, row["symbol"], row["period_end"], row["basis"], row["unit"], json.dumps(row["values"])) for row in rows],
            )
    return {"market": market, "dataset": dataset, "snapshot_id": snapshot_id, "record_count": len(rows),
            "source_reported_date": reported_date, "changed": changed}


def _latest(connection, market: str, dataset: str):
    return connection.execute(
        "SELECT id AS snapshot_id, market, dataset, source_url, source_reported_date, fetched_at, last_checked_at, record_count FROM fundamental_snapshots WHERE market = ? AND dataset = ? ORDER BY source_reported_date DESC, id DESC LIMIT 1",
        (market, dataset),
    ).fetchone()


def coverage(*, path: str | None = None) -> dict[str, Any]:
    path = path or research_store.DB_PATH
    result = {"ready": False, "scope": "all_accounting_families_and_exchange_valuation", "markets": {}, "financial_totals": {}}
    if not os.path.exists(path):
        return result
    with closing(research_store._connect(path)) as connection:
        if not research_store._has_table(connection, "fundamental_snapshots"):
            return result
        for market in SOURCES:
            result["markets"][market] = {}
            for dataset in SOURCES[market]:
                row = _latest(connection, market, dataset)
                result["markets"][market][dataset] = {**dict(row), "status": "loaded" if row["record_count"] else "source_empty"} if row else {"record_count": 0, "status": "not_loaded"}
                result["ready"] = result["ready"] or bool(row and row["record_count"])
            result["financial_totals"][market] = {}
            for kind in ("income", "balance"):
                members: dict[str, int] = {}
                by_family = {}
                for dataset, snapshot in result["markets"][market].items():
                    dataset_kind, family = dataset_parts(dataset)
                    if dataset_kind != kind:
                        continue
                    by_family[family] = {"label": FAMILIES[family], **snapshot}
                    if "snapshot_id" in snapshot:
                        for row in connection.execute("SELECT symbol FROM fundamental_rows WHERE snapshot_id = ?", (snapshot["snapshot_id"],)):
                            members[row["symbol"]] = members.get(row["symbol"], 0) + 1
                result["financial_totals"][market][kind] = {"record_count": len(members), "by_family": by_family,
                                                          "multiple_family_symbols": sum(count > 1 for count in members.values())}
    return result


def _ratio(values: dict[str, Any], numerator: str, denominator: str, scale=100) -> float | None:
    top, bottom = values.get(numerator), values.get(denominator)
    if top is None or bottom is None or bottom <= 0:
        return None
    result = top / bottom * scale
    return result if math.isfinite(result) else None


def _section(connection, market: str, kind: str, symbol: str) -> dict[str, Any]:
    candidates, sources = [], []
    for dataset in SOURCES[market]:
        dataset_kind, family = dataset_parts(dataset)
        if dataset_kind != kind:
            continue
        snapshot = _latest(connection, market, dataset)
        if not snapshot:
            continue
        sources.append(dict(snapshot))
        row = connection.execute("SELECT period_end, basis, unit, values_json FROM fundamental_rows WHERE snapshot_id = ? AND symbol = ?", (snapshot["snapshot_id"], symbol)).fetchone()
        if row:
            candidates.append({"status": "available", "source": dict(snapshot), "family": family,
                               "family_label": FAMILIES.get(family), "period_end": row["period_end"],
                               "basis": row["basis"], "unit": row["unit"], "values": json.loads(row["values_json"])})
    return select_section(candidates, sources, kind)


def select_section(candidates: list[dict[str, Any]], sources: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    """Shared selection policy for single-company and bulk screening reads."""
    if not candidates:
        return {"status": "not_in_source", "source": next((source for source in sources if source["dataset"] == kind), sources[0] if sources else None),
                "family": None, "family_label": None, "period_end": None, "basis": None, "unit": None, "values": {}}
    candidates = sorted(candidates, key=lambda item: (item["period_end"], item["source"]["source_reported_date"], item["source"]["snapshot_id"]), reverse=True)
    best = candidates[0]
    tied = [candidate for candidate in candidates if (candidate["period_end"], candidate["source"]["source_reported_date"]) == (best["period_end"], best["source"]["source_reported_date"])]
    if len(tied) > 1:
        return {"status": "classification_conflict", "source": None, "family": None, "family_label": "分類衝突",
                "period_end": best["period_end"], "basis": None, "unit": None, "values": {},
                "conflicting_sources": [candidate["source"] for candidate in tied]}
    return best


def profile(symbol: str, *, path: str | None = None) -> dict[str, Any]:
    symbol = str(symbol).strip().upper()
    if not re.fullmatch(r"[0-9A-Z]{4,8}\.(TW|TWO)", symbol):
        raise ValueError("use a Taiwan company symbol with .TW or .TWO")
    path = path or research_store.DB_PATH
    market = "TPEx" if symbol.endswith(".TWO") else "TWSE"
    result = {"symbol": symbol, "market": market, "ready": False, "sections": {}, "metrics": {},
              "financial_scope": "all_accounting_families", "accounting_family": None, "filed_at": None, "available_at": None, "backtest_eligible": False}
    if not os.path.exists(path):
        return result
    with closing(research_store._connect(path)) as connection:
        if not research_store._has_table(connection, "fundamental_snapshots"):
            return result
        for kind in ("income", "balance", "valuation"):
            section = _section(connection, market, kind, symbol)
            result["sections"][kind] = section
            result["ready"] = result["ready"] or section["status"] == "available"
    return enrich_profile(result)


def enrich_profile(result: dict[str, Any]) -> dict[str, Any]:
    """Apply the same family-specific ratio policy to a prepared snapshot."""
    income = result["sections"].get("income", {}).get("values", {})
    balance = result["sections"].get("balance", {}).get("values", {})
    result["metrics"] = {"gross_margin_pct": _ratio(income, "gross_profit", "revenue"),
                         "operating_margin_pct": _ratio(income, "operating_profit", "revenue"),
                         "net_margin_pct": _ratio(income, "net_profit", "revenue"),
                         "liabilities_assets_pct": _ratio(balance, "liabilities", "assets"),
                         "current_ratio": _ratio(balance, "current_assets", "current_liabilities", 1)}
    result["metrics_status"] = {key: "available" if value is not None else "missing" for key, value in result["metrics"].items()}
    income_family, balance_family = result["sections"]["income"]["family"], result["sections"]["balance"]["family"]
    families = {family for family in (income_family, balance_family) if family}
    result["accounting_family"] = next(iter(families)) if len(families) == 1 else "mixed" if families else None
    result["accounting_family_label"] = FAMILIES.get(result["accounting_family"], "分類不一致" if families else "尚未收錄")
    if any(section["status"] == "classification_conflict" for section in result["sections"].values()):
        result["accounting_family"], result["accounting_family_label"] = "conflict", "分類衝突"
    not_applicable = []
    if income_family and income_family != "ci":
        not_applicable.extend(("gross_margin_pct", "operating_margin_pct", "net_margin_pct"))
    if balance_family and balance_family != "ci":
        not_applicable.append("current_ratio")
    for key in not_applicable:
        result["metrics"][key], result["metrics_status"][key] = None, "not_applicable"
    return result
