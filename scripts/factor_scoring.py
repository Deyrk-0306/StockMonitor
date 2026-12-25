"""Transparent current-data peer percentiles, not a validated investment model."""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections import defaultdict

VERSION = "industry-percentile-v1"
MIN_PEERS = 5
FACTORS = {
    "quality": {"label": "獲利率", "metrics": (("op_margin_pct", 1),)},
    "growth": {"label": "營收成長", "metrics": (("yoy_pct", 1), ("ytd_pct", 1))},
    "value": {"label": "官方估值", "metrics": (("pe", -1), ("pb", -1))},
    "defensive": {"label": "負債防禦", "metrics": (("liabilities_assets_pct", -1),)},
}
STRUCTURAL = {"missing_income", "missing_balance", "classification_conflict", "family_mismatch", "period_mismatch"}


def rank_rows(rows, weights):
    """Peers are defined BEFORE query/name/threshold filters; never fill missing values."""
    if set(weights) != set(FACTORS) or any(isinstance(w, bool) or not isinstance(w, (int, float)) or not math.isfinite(w) or not 0 <= w <= 100 for w in weights.values()):
        raise ValueError("invalid factor weights")
    active = {key: weight for key, weight in weights.items() if weight > 0}
    total = sum(active.values())
    if not active:
        raise ValueError("at least one factor must be active")
    required = {metric for key in active for metric, _ in FACTORS[key]["metrics"]}
    groups = defaultdict(list)
    for row in rows:
        missing = [key for key in sorted(required) if row["metrics"].get(key) is None or not math.isfinite(row["metrics"][key])]
        period = row.get("dates", {}).get("income_period_end")
        revenue_period = row.get("dates", {}).get("revenue_period") if "growth" in active else None
        status = "unsupported_family" if row.get("family") != "ci" else "structural" if STRUCTURAL.intersection(row["reasons"]) else "missing" if missing else "missing_sector" if not row.get("sector_code") else "ready"
        row["rank"] = {"status": status, "score": None, "missing_metrics": missing, "factors": {}, "peer_count": 0}
        if status == "ready":
            key = (row["market"], row["sector_code"], period, revenue_period)
            groups[key].append(row)
    peer_groups = []
    for key, peers in sorted(groups.items()):
        group = {"market": key[0], "sector_code": key[1], "income_period_end": key[2], "revenue_period": key[3], "eligible_count": len(peers)}
        # The export carries raw peer inputs, making a single-company query auditable.
        group["members"] = [{"symbol": row["symbol"], "metrics": {metric: row["metrics"][metric] for metric in sorted(required)}} for row in sorted(peers, key=lambda row: row["symbol"])]
        peer_groups.append(group)
        arrays = {metric: sorted(row["metrics"][metric] for row in peers) for metric in required}
        for row in peers:
            row["rank"]["peer_count"] = len(peers)
            row["rank"]["peer_group"] = {name: value for name, value in group.items() if name not in {"members", "eligible_count"}}
            if len(peers) < MIN_PEERS:
                row["rank"]["status"] = "small_peer_group"
                continue
            factors = {}
            for name, weight in active.items():
                metric_scores = []
                for metric, direction in FACTORS[name]["metrics"]:
                    array, value = arrays[metric], row["metrics"][metric]
                    below, end = bisect_left(array, value), bisect_right(array, value)
                    percentile = (below + (end - below - 1) / 2) / (len(peers) - 1) * 100
                    score = percentile if direction > 0 else 100 - percentile
                    metric_scores.append({"metric": metric, "raw": value, "direction": "higher_better" if direction > 0 else "lower_better", "percentile": score})
                factor_score = sum(item["percentile"] for item in metric_scores) / len(metric_scores)
                factors[name] = {"label": FACTORS[name]["label"], "score": factor_score, "input_weight": weight,
                                 "normalized_weight_pct": weight / total * 100,
                                 "contribution": factor_score * weight / total, "metrics": metric_scores}
            row["rank"].update(status="available", score=sum(factor["contribution"] for factor in factors.values()), factors=factors)
    return {"version": VERSION, "weights": weights, "normalized_weights_pct": {name: value / total * 100 for name, value in weights.items()},
            "minimum_peers": MIN_PEERS, "peer_groups": peer_groups,
            "peer_basis": "同市場／產業代碼／損益期末；啟用成長時亦同營收月份。一般業且啟用指標完整，於搜尋及硬條件過濾之前建立同業群。",
            "formula": "各原始指標以同業中位名次轉 0–100 百分位；同分平均名次，全群同值為 50。因子內指標等權，因子間依使用者權重加總。",
            "limitations": "只比較目前公開快照；非買進推薦，未驗證預測力。不含 ROIC、TTM 盈餘、現金轉換、動能、波動或流動性；不適用金融業／ETF，不供歷史回測。"}
