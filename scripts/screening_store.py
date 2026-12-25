"""Reproducible current-data screens; stored runs never change during paging."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timezone
from typing import Any

if __package__:
    from . import fundamentals_store as fundamentals, research_store as research, factor_scoring
else:
    import fundamentals_store as fundamentals
    import research_store as research
    import factor_scoring


VERSION = "conditions-rank-v2"
WEIGHT_FIELDS = {"weight_" + key: key for key in factor_scoring.FACTORS}
RUN_RE = re.compile(r"^[a-f0-9]{64}$")
FILTERS = {
    "min_yoy": ("yoy_pct", "gte", "月營收年增率", "%"),
    "min_ytd": ("ytd_pct", "gte", "累計營收年增率", "%"),
    "min_eps": ("eps", "gte", "累計基本 EPS", "元"),
    "min_op_margin": ("op_margin_pct", "gte", "營業利益率", "%"),
    "max_liabilities": ("liabilities_assets_pct", "lte", "負債占資產", "%"),
    "max_pe": ("pe", "lte", "官方本益比", "倍"),
    "max_pb": ("pb", "lte", "官方股價淨值比", "倍"),
    "min_yield": ("yield_pct", "gte", "官方殖利率", "%"),
}
SORTS = {"symbol": None, "yoy_desc": ("yoy_pct", -1), "eps_desc": ("eps", -1),
         "pe_asc": ("pe", 1), "pb_asc": ("pb", 1), "op_margin_desc": ("op_margin_pct", -1),
         "yield_desc": ("yield_pct", -1), "score_desc": ("score", -1)}
REASONS = {
    "missing_income": "損益表未收錄", "missing_balance": "資產負債表未收錄",
    "classification_conflict": "同期會計分類衝突", "family_mismatch": "損益與資產負債分類不一致",
    "period_mismatch": "損益與資產負債期末不一致", "family_filter": "不符會計分類條件",
    "period_filter": "不符指定財報期末",
    "rank_unsupported_family": "產業評分暫限一般業", "rank_structural": "評分財報結構或期間不符",
    "rank_missing": "缺少啟用因子的原始資料", "rank_missing_sector": "缺少同業分類代碼",
    "rank_small_peer_group": "完整同業樣本不足五家",
}
for _param, (_metric, _operator, _label, _unit) in FILTERS.items():
    REASONS["missing_" + _metric] = "缺少" + _label
    REASONS["not_applicable_" + _metric] = _label + "不適用此會計分類"
    REASONS["threshold_" + _metric] = _label + "未達條件"


class ResearchNotReady(Exception):
    pass


def normalize_criteria(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) - (set(FILTERS) | set(WEIGHT_FIELDS) | {"market", "family", "q", "sector", "period_end", "sort", "rank_mode"}):
        raise ValueError("invalid screening criteria")
    result = {"market": "", "family": "ci", "q": "", "sector": "", "period_end": "", "sort": "symbol", "rank_mode": "off"}
    for key in result:
        if key in raw:
            if not isinstance(raw[key], str):
                raise ValueError("invalid " + key)
            result[key] = raw[key].strip()
    result["q"] = result["q"].upper()
    if result["market"] not in {"", "TWSE", "TPEx"} or result["family"] not in {"", *fundamentals.FAMILIES}:
        raise ValueError("invalid market or accounting family")
    if len(result["q"]) > 64 or not re.fullmatch(r"[A-Za-z0-9]{0,8}", result["sector"]) or result["sort"] not in SORTS:
        raise ValueError("invalid query, sector or sort")
    if result["rank_mode"] not in {"off", "industry"} or result["sort"] == "score_desc" and result["rank_mode"] != "industry":
        raise ValueError("請先啟用產業評分，才能按分數排序。")
    if result["rank_mode"] == "industry" and result["family"] != "ci":
        raise ValueError("產業評分目前限一般業，請選擇一般業會計分類。")
    for key in WEIGHT_FIELDS:
        value = raw.get(key, 25)
        try:
            number = float(value)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError("invalid factor weight") from exc
        if isinstance(value, bool) or not math.isfinite(number) or not 0 <= number <= 100:
            raise ValueError("因子權重需為 0–100 的有限數字。")
        result[key] = number
    if result["rank_mode"] == "industry" and not sum(result[key] for key in WEIGHT_FIELDS):
        raise ValueError("至少一個因子權重需大於零。")
    if result["period_end"]:
        try:
            parsed = date.fromisoformat(result["period_end"])
        except ValueError as exc:
            raise ValueError("invalid financial period") from exc
        if parsed.isoformat() != result["period_end"]:
            raise ValueError("use YYYY-MM-DD for financial period")
    for key in FILTERS:
        value = raw.get(key)
        if value is None or value == "":
            result[key] = None
            continue
        try:
            number = float(value)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError("invalid " + key) from exc
        if isinstance(value, bool) or not math.isfinite(number) or abs(number) > 1_000_000:
            raise ValueError("invalid " + key)
        if key in {"max_pe", "max_pb"} and number <= 0 or key in {"min_yield", "max_liabilities"} and number < 0:
            raise ValueError("invalid " + key)
        result[key] = number
    return result


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _latest_source(connection, table: str, market: str, dataset: str | None = None):
    # Table names are internal constants, never request parameters.
    ordering = "period DESC, source_reported_date DESC, id DESC" if table == "revenue_snapshots" else "source_reported_date DESC, id DESC"
    if not research._has_table(connection, table):
        return None
    clause, parameters = "market = ?", [market]
    if dataset is not None:
        clause += " AND dataset = ?"
        parameters.append(dataset)
    row = connection.execute(f"SELECT id AS snapshot_id, source_url, source_reported_date, fetched_at, checksum FROM {table} WHERE {clause} ORDER BY {ordering} LIMIT 1", parameters).fetchone()
    return {**dict(row), "market": market, **({"dataset": dataset} if dataset else {})} if row else None


def _load_snapshot(connection, criteria):
    manifest, companies, revenues = {}, [], {}
    candidates = {kind: {} for kind in ("income", "balance", "valuation")}
    sources = {}
    for market in ("TWSE", "TPEx"):
        if criteria["market"] and criteria["market"] != market:
            continue
        universe = _latest_source(connection, "universe_snapshots", market)
        if not universe:
            continue
        manifest[market + ":universe"] = universe
        companies.extend(dict(row) for row in connection.execute(
            "SELECT symbol, name, market, sector_code FROM universe_members WHERE snapshot_id = ?", (universe["snapshot_id"],)))
        revenue = _latest_source(connection, "revenue_snapshots", market)
        if revenue:
            manifest[market + ":revenue"] = revenue
            period = connection.execute("SELECT period FROM revenue_snapshots WHERE id = ?", (revenue["snapshot_id"],)).fetchone()[0]
            revenue["period"] = period
            for row in connection.execute("SELECT symbol, yoy_pct, ytd_pct FROM revenue_members WHERE snapshot_id = ?", (revenue["snapshot_id"],)):
                revenues[row["symbol"]] = {**dict(row), "period": period, "ref": market + ":revenue"}
        for dataset in fundamentals.SOURCES[market]:
            snapshot = _latest_source(connection, "fundamental_snapshots", market, dataset)
            if not snapshot:
                continue
            ref = market + ":" + dataset
            manifest[ref] = snapshot
            kind, family = fundamentals.dataset_parts(dataset)
            sources.setdefault((market, kind), []).append(snapshot)
            for row in connection.execute("SELECT symbol, period_end, basis, unit, values_json FROM fundamental_rows WHERE snapshot_id = ?", (snapshot["snapshot_id"],)):
                candidates[kind].setdefault(row["symbol"], []).append({
                    "status": "available", "source": snapshot, "family": family,
                    "family_label": fundamentals.FAMILIES.get(family), "period_end": row["period_end"],
                    "basis": row["basis"], "unit": row["unit"], "values": json.loads(row["values_json"]),
                })
    if not companies:
        raise ResearchNotReady("股票池尚未載入，請先更新台股研究資料。")
    return manifest, companies, revenues, candidates, sources


def _evaluate(company, criteria, revenues, candidates, sources):
    symbol, market = company["symbol"], company["market"]
    sections = {kind: fundamentals.select_section(candidates[kind].get(symbol, []), sources.get((market, kind), []), kind)
                for kind in candidates}
    profile = fundamentals.enrich_profile({"sections": sections, "metrics": {}})
    income, balance, valuation = (sections[kind] for kind in ("income", "balance", "valuation"))
    revenue = revenues.get(symbol, {})
    values = {"yoy_pct": revenue.get("yoy_pct"), "ytd_pct": revenue.get("ytd_pct"),
              "eps": income["values"].get("eps"), "op_margin_pct": profile["metrics"].get("operating_margin_pct"),
              "liabilities_assets_pct": profile["metrics"].get("liabilities_assets_pct"),
              "pe": valuation["values"].get("pe"), "pb": valuation["values"].get("pb"),
              "yield_pct": valuation["values"].get("dividend_yield_pct")}
    reasons, checks = [], []
    if profile["accounting_family"] == "conflict":
        reasons.append("classification_conflict")
    if income["status"] != "available" and income["status"] != "classification_conflict":
        reasons.append("missing_income")
    if balance["status"] != "available" and balance["status"] != "classification_conflict":
        reasons.append("missing_balance")
    if profile["accounting_family"] == "mixed":
        reasons.append("family_mismatch")
    if income["period_end"] and balance["period_end"] and income["period_end"] != balance["period_end"]:
        reasons.append("period_mismatch")
    if criteria["family"] and profile["accounting_family"] != criteria["family"]:
        reasons.append("family_filter")
    if criteria["period_end"] and (income["period_end"] != criteria["period_end"] or balance["period_end"] != criteria["period_end"]):
        reasons.append("period_filter")
    for parameter, (metric, operator, _, _) in FILTERS.items():
        threshold = criteria[parameter]
        if threshold is None:
            continue
        value = values[metric]
        applicability = profile["metrics_status"].get("operating_margin_pct") if metric == "op_margin_pct" else None
        status = "not_applicable" if applicability == "not_applicable" else "missing" if value is None else "passed" if (value >= threshold if operator == "gte" else value <= threshold) else "threshold"
        checks.append({"metric": metric, "operator": operator, "value": value, "threshold": threshold, "status": status})
        if status != "passed":
            reasons.append(status + "_" + metric)
    refs = {"universe": market + ":universe"}
    if revenue:
        refs["revenue"] = revenue["ref"]
    for kind, section in sections.items():
        if section.get("source"):
            refs[kind] = market + ":" + section["source"]["dataset"]
        if section.get("conflicting_sources"):
            refs[kind + "_conflicts"] = [market + ":" + source["dataset"] for source in section["conflicting_sources"]]
    return {**company, "family": profile["accounting_family"], "family_label": profile["accounting_family_label"],
            "metrics": values, "checks": checks, "reasons": reasons, "source_refs": refs,
            "dates": {"revenue_period": revenue.get("period"), "income_period_end": income["period_end"],
                      "balance_period_end": balance["period_end"], "valuation_date": valuation["period_end"]},
            "income_basis": "year_to_date", "op_margin_status": profile["metrics_status"].get("operating_margin_pct")}


def _schema(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS screening_runs (
        run_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, version TEXT NOT NULL, payload_json TEXT NOT NULL
    )""")


def create_run(raw: Any, *, path: str | None = None) -> dict[str, Any]:
    criteria = normalize_criteria(raw)
    path = path or research.DB_PATH
    if not os.path.exists(path):
        raise ResearchNotReady("研究資料尚未載入，請先更新台股研究資料。")
    with closing(research._connect(path)) as connection:
        connection.execute("BEGIN")
        manifest, companies, revenues, candidates, sources = _load_snapshot(connection, criteria)
        # All source IDs and rows are read from one SQLite transaction.
        connection.commit()
    all_rows = [_evaluate(company, criteria, revenues, candidates, sources) for company in companies]
    ranking = None
    if criteria["rank_mode"] == "industry":
        ranking = factor_scoring.rank_rows(all_rows, {name: criteria[key] for key, name in WEIGHT_FIELDS.items()})
        for row in all_rows:
            if row["rank"]["status"] != "available":
                row["reasons"].append("rank_" + row["rank"]["status"])
    rows = [row for row in all_rows if
            (not criteria["q"] or criteria["q"] in row["symbol"].upper() or criteria["q"] in row["name"].upper())
            and (not criteria["sector"] or row["sector_code"] == criteria["sector"])]
    accepted = [row for row in rows if not row["reasons"]]
    rejected = sorted((row for row in rows if row["reasons"]), key=lambda row: (row["market"], row["symbol"]))
    sort = SORTS[criteria["sort"]]
    if criteria["sort"] == "score_desc":
        accepted.sort(key=lambda row: (-row["rank"]["score"], row["market"], row["symbol"]))
    elif sort:
        metric, direction = sort
        accepted.sort(key=lambda row: (row["metrics"][metric] is None, (row["metrics"][metric] or 0) * direction, row["market"], row["symbol"]))
    else:
        accepted.sort(key=lambda row: (row["market"], row["symbol"]))
    run_id = hashlib.sha256(_json({"version": VERSION, "ranking_version": factor_scoring.VERSION if ranking else None, "criteria": criteria, "sources": manifest}).encode("utf-8")).hexdigest()
    payload = {"run_id": run_id, "version": VERSION, "created_at": datetime.now(timezone.utc).isoformat(),
               "criteria": criteria, "sources": manifest, "universe_total": len(rows), "accepted_total": len(accepted),
               "rejected_total": len(rejected), "exclusions": dict(Counter(reason for row in rejected for reason in row["reasons"])),
               "reason_labels": REASONS, "accepted": accepted, "rejected": rejected, "backtest_eligible": False,
               "ranking": ranking,
               "method": ("目前快照的產業內加權研究分數，非買進推薦；累計 EPS 非單季或 TTM，不供歷史回測。" if ranking else "透明門檻與原始指標排序；累計 EPS 非單季或 TTM，未計算加權投資分數。")}
    with closing(research._connect(path)) as connection, connection:
        _schema(connection)
        connection.execute("INSERT OR IGNORE INTO screening_runs (run_id, created_at, version, payload_json) VALUES (?, ?, ?, ?)",
                           (run_id, payload["created_at"], VERSION, _json(payload)))
        saved = json.loads(connection.execute("SELECT payload_json FROM screening_runs WHERE run_id = ?", (run_id,)).fetchone()[0])
    return page_run(saved)


def page_run(payload: dict[str, Any], *, view="accepted", limit=50, offset=0) -> dict[str, Any]:
    if view not in {"accepted", "rejected"} or not 1 <= limit <= 100 or not 0 <= offset <= 100000:
        raise ValueError("invalid screening pagination")
    result = {**{key: value for key, value in payload.items() if key not in {"accepted", "rejected"}},
              "items": payload[view][offset:offset + limit], "view": view, "limit": limit, "offset": offset}
    if payload.get("ranking"):
        result["ranking"] = {**payload["ranking"], "peer_groups": [
            {key: value for key, value in group.items() if key != "members"} for group in payload["ranking"]["peer_groups"]]}
    return result


def read_run(run_id: str, *, path: str | None = None, view="accepted", limit=50, offset=0, export=False) -> dict[str, Any] | None:
    if not isinstance(run_id, str) or not RUN_RE.fullmatch(run_id):
        raise ValueError("invalid screening run ID")
    # Validate pagination even when the run/database is absent.
    page_run({"accepted": [], "rejected": []}, view=view, limit=limit, offset=offset)
    path = path or research.DB_PATH
    if not os.path.exists(path):
        return None
    with closing(research._connect(path)) as connection:
        if not research._has_table(connection, "screening_runs"):
            return None
        row = connection.execute("SELECT payload_json FROM screening_runs WHERE run_id = ?", (run_id,)).fetchone()
    if not row:
        return None
    payload = json.loads(row[0])
    return payload if export else page_run(payload, view=view, limit=limit, offset=offset)


def compare_runs(left_id: str, right_id: str, *, path=None, view="entered", limit=50, offset=0) -> dict:
    """Read immutable runs only; rank movement describes a list, never performance."""
    if view not in {"entered", "exited", "common"} or not 1 <= limit <= 100 or not 0 <= offset <= 100000:
        raise ValueError("invalid comparison pagination")
    left = read_run(left_id, path=path, export=True)
    right = read_run(right_id, path=path, export=True)
    if left is None or right is None:
        raise LookupError("選股查詢不存在；請確認兩個版本都在這台地端服務。")
    def indexes(run):
        accepted = {row["symbol"]: row for row in run["accepted"]}
        all_rows = {row["symbol"]: row for row in run["accepted"] + run["rejected"]}
        positions = {row["symbol"]: index + 1 for index, row in enumerate(run["accepted"])}
        return accepted, all_rows, positions
    accepted_left, rows_left, positions_left = indexes(left)
    accepted_right, rows_right, positions_right = indexes(right)
    symbols_left, symbols_right = set(accepted_left), set(accepted_right)
    categories = {"entered": symbols_right - symbols_left, "exited": symbols_left - symbols_right, "common": symbols_left & symbols_right}
    def score(row):
        rank = row.get("rank") or {}
        return rank.get("score") if rank.get("status") == "available" else None
    def side(row, positions, symbol):
        return {"status": "outside_scope" if row is None else "accepted" if symbol in positions else "rejected",
                "position": positions.get(symbol), "score": score(row or {}),
                "peer_count": (row.get("rank") or {}).get("peer_count") if row else None,
                "reasons": row.get("reasons", []) if row else []}
    changes = []
    for symbol in categories[view]:
        a, b = rows_left.get(symbol), rows_right.get(symbol)
        left_side, right_side = side(a, positions_left, symbol), side(b, positions_right, symbol)
        metric_changes = [{"metric": key, "left": (a or {}).get("metrics", {}).get(key), "right": (b or {}).get("metrics", {}).get(key)}
                          for key in sorted(set((a or {}).get("metrics", {})) | set((b or {}).get("metrics", {})))
                          if (a or {}).get("metrics", {}).get(key) != (b or {}).get("metrics", {}).get(key)]
        changes.append({"symbol": symbol, "name": (b or a).get("name", symbol), "left": left_side, "right": right_side,
                        "position_change": left_side["position"] - right_side["position"] if left_side["position"] is not None and right_side["position"] is not None else None,
                        "score_change": right_side["score"] - left_side["score"] if left_side["score"] is not None and right_side["score"] is not None else None,
                        "metric_changes": metric_changes})
    changes.sort(key=lambda row: (-abs(row["position_change"] or 0), row["symbol"]))
    def summary(run):
        return {key: run.get(key) for key in ("run_id", "version", "created_at", "criteria", "universe_total", "accepted_total", "rejected_total")}
    def peers(run):
        ranking = run.get("ranking") or {}
        return sorted((group["market"], group["sector_code"], group.get("income_period_end"), group.get("revenue_period"),
                       tuple(sorted(member["symbol"] for member in group.get("members", [])))) for group in ranking.get("peer_groups", []))
    criteria_changes = [{"field": key, "left": left["criteria"].get(key), "right": right["criteria"].get(key)}
                        for key in sorted(set(left["criteria"]) | set(right["criteria"])) if left["criteria"].get(key) != right["criteria"].get(key)]
    sources = sorted(set(left["sources"]) | set(right["sources"]))
    source_changes = [{"source": key, "left": left["sources"].get(key), "right": right["sources"].get(key)} for key in sources
                      if (left["sources"].get(key) or {}).get("checksum") != (right["sources"].get(key) or {}).get("checksum")]
    left_model, right_model = left.get("ranking") or {}, right.get("ranking") or {}
    return {"left": summary(left), "right": summary(right), "counts": {key: len(value) for key, value in categories.items()},
            "criteria_changes": criteria_changes, "source_changes": source_changes,
            "same_ranking_model": bool(left_model and right_model and left_model.get("version") == right_model.get("version")),
            "same_weights": bool(left_model and right_model and left_model.get("normalized_weights_pct") == right_model.get("normalized_weights_pct")),
            "same_peer_membership": bool(left_model and right_model and peers(left) == peers(right)),
            "left_reason_labels": left.get("reason_labels", {}), "right_reason_labels": right.get("reason_labels", {}),
            "view": view, "limit": limit, "offset": offset, "total": len(changes), "items": changes[offset:offset+limit],
            "note": "新增／移出指候選名單變化，名次為篩選後清單位置，正數代表往前；不是報酬或策略績效。條件、權重、來源或同業基準不同時，分差不可直接解讀為投資品質改善。"}
