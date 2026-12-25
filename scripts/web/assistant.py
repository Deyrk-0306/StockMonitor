"""Opt-in Codex handlers for public research packets."""

from __future__ import annotations

import sqlite3

from .. import codex_support


class AssistantRoutes:
    def _handle_codex(self, execute=False) -> None:
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            allowed = {"symbol", "task", "packet_id", "consent"} if execute else {"symbol", "task"}
            if set(payload) - allowed:
                raise ValueError("僅接受單一公開代號與研究問題，不接受持股、聊天或自訂資料。")
            if execute:
                result = codex_support.run(payload.get("symbol"), payload.get("task"), payload.get("packet_id"), payload.get("consent"))
            else:
                result = codex_support.preview(payload.get("symbol"), payload.get("task"))
            self._send_json(200, result)
        except (TypeError, ValueError) as exc:
            self._send_json(400, {"error": str(exc)})
        except codex_support.BridgeError as exc:
            self._send_json(503, {"error": str(exc)})
        except (OSError, sqlite3.DatabaseError):
            self._send_json(503, {"error": "公開資料目前無法讀取。"})
