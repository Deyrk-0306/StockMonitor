"""Local-only ledger and portfolio risk handlers."""

from __future__ import annotations

import re
import sqlite3
import urllib.parse

from .. import ledger_history, ledger_market_refresh, ledger_store, ledger_valuation, portfolio_risk, research_store


class PrivateRoutes:
    def _handle_ledger(self, action) -> None:
        try:
            if urllib.parse.urlparse(self.path).query:
                raise ValueError("帳本不接受查詢參數")
            if action == "history":
                result = ledger_history.read()
            elif action == "valuation":
                result = ledger_valuation.read()
            elif action in {"read", "export"}:
                result = ledger_store.profile() if action == "read" else ledger_store.export_backup()
            else:
                payload = self._read_json_body()
                if payload is None:
                    return
                if action == "preview":
                    if set(payload) != {"action", "payload"}:
                        raise ValueError("帳本預覽欄位無效")
                    result = ledger_store.preview(payload["action"], payload["payload"])
                elif action == "market-refresh":
                    if set(payload) != {"revision", "offset", "consent_public_symbols"}:
                        raise ValueError("只允許批次、版本與公開代號同意，不接受持股／成本或自訂來源")
                    result = ledger_market_refresh.refresh(payload["revision"], payload["offset"], payload["consent_public_symbols"], self._fetch_yahoo_json)
                else:
                    result = ledger_store.commit(payload)
            self._send_json(200, result)
        except ledger_store.Conflict as exc:
            self._send_json(409, {"error": str(exc)})
        except (ValueError, TypeError) as exc:
            self._send_json(400, {"error": str(exc)})
        except (OSError, sqlite3.Error):
            self._send_json(503, {"error": "本機帳本或公開行情快照無法讀取；未產生替代估值" if action in {"valuation", "history"} else "本機私有帳本無法讀寫；未改用公開資料或清空帳本"})

    def _handle_portfolio_risk(self) -> None:
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            result = portfolio_risk.build_portfolio_risk(payload.get("holdings"), fx_rates=payload.get("fx_rates"), histories=payload.get("histories"), min_returns=payload.get("min_returns", 20))
            enriched = []
            for holding in payload["holdings"]:
                item = dict(holding) if isinstance(holding, dict) else holding
                if isinstance(item, dict) and not item.get("industry") and isinstance(item.get("symbol"), str):
                    symbol = item["symbol"].upper()
                    if re.fullmatch(r"[0-9A-Z]{4,8}\.(TW|TWO)", symbol):
                        try:
                            matches = research_store.list_universe(query=symbol, limit=100).get("items", [])
                            member = next((row for row in matches if row["symbol"] == symbol), None)
                            if member and member.get("sector_code"):
                                item["industry"] = member["market"] + " 產業代碼 " + member["sector_code"]
                        except (OSError, ValueError, sqlite3.DatabaseError):
                            pass  # Unknown remains unknown; no made-up sector.
                enriched.append(item)
            if enriched != payload["holdings"]:
                result = portfolio_risk.build_portfolio_risk(enriched, fx_rates=payload.get("fx_rates"), histories=payload.get("histories"), min_returns=payload.get("min_returns", 20))
            result["industry_note"] = "未提供分類者僅核對本機台股公司主檔；按市場與產業代碼分組，美股／ETF 未知不推定穿透曝險。"
            self._send_json(200, result)
        except (TypeError, ValueError, OverflowError) as exc:
            self._send_json(400, {"error": str(exc)})
