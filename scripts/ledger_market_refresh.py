"""Explicit, consented public-symbol chart refresh. Never send ledger quantities."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

if __package__:
    from . import ledger_store, market_store
else:
    import ledger_store, market_store

BATCH_SIZE = 8
MAX_POSITIONS = 40


def refresh(revision, offset, consent, fetch, *, path=None, market_path=None):
    if consent is not True or not isinstance(revision, str) or len(revision) != 64:
        raise ValueError("需先讀取帳本並同意只傳公開代號")
    if type(offset) is not int or offset < 0 or offset >= MAX_POSITIONS or offset % BATCH_SIZE:
        raise ValueError("行情批次無效")
    profile = ledger_store.profile(path=path)
    if profile["revision"] != revision:
        raise ledger_store.Conflict("帳本已變更，請重新讀取並核對公開代號")
    positions = [p for p in profile["positions"] if Decimal(p["quantity"]) > 0][:MAX_POSITIONS]
    symbols = list(dict.fromkeys(p["symbol"] for p in positions[offset:offset+BATCH_SIZE]))
    if not symbols:
        raise ValueError("此批次沒有有效部位，不查詢預設持股")
    def update(symbol):
        try:
            data = market_store.get_chart(symbol, "3mo", "1d", fetch, path=market_path, force=True)
            cache = data.get("cache", {})
            return {"symbol": symbol, "status": "updated" if cache.get("status") == "live" else "failed_kept_snapshot",
                    "fetched_at": cache.get("fetched_at"), "snapshot_id": cache.get("snapshot_id")}
        except Exception:
            return {"symbol": symbol, "status": "failed_or_missing", "fetched_at": None, "snapshot_id": None}
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(update, symbols))
    changed = ledger_store.profile(path=path)["revision"] != revision
    return {"ledger_revision": revision, "ledger_changed": changed, "offset": offset,
            "next_offset": offset+BATCH_SIZE if offset+BATCH_SIZE < len(positions) else None,
            "results": results, "status": "success" if all(r["status"] == "updated" for r in results) else "partial_or_failed",
            "note": "僅向Yahoo查詢本批公開代號的日線；未送出股數、成本、現金或備註。不保證每檔取得可用估值欄位，不更改帳本／持股，不自動重試或接券商。最多前40個部位，每批8檔。"}
