"""Quotes, charts, official closes and refresh jobs."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

import requests

from .. import market_store, official_price_store, price_experiment_store
from .. import state_store
from .config import ALLOWED_INTERVALS, ALLOWED_RANGES, MAX_SYMBOLS, PROJECT_ROOT, log, valid_symbol as _valid_symbol


class MarketRoutes:
    @staticmethod
    def _fetch_yahoo_json(url: str, timeout: int = 15) -> dict[str, Any]:
        request = urllib.request.Request(url, headers={"User-Agent": "StockMonitor/1.4"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def _fetch_yahoo_price(self, symbol: str) -> dict[str, Any] | None:
        encoded = urllib.parse.quote(symbol, safe="")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=5d&interval=1d"
        try:
            data = self._fetch_yahoo_json(url, timeout=10)
            result = data.get("chart", {}).get("result", [None])[0]
            if not result:
                return None
            meta = result.get("meta", {})
            quotes = result.get("indicators", {}).get("quote", [{}])[0]
            adjusted = result.get("indicators", {}).get("adjclose") or []
            closes = (adjusted[0].get("adjclose") if adjusted else None) or quotes.get("close", [])
            opens = quotes.get("open", [])
            timestamps = result.get("timestamp", [])
            valid = [
                (timestamp, close, opens[index] if index < len(opens) else None)
                for index, (timestamp, close) in enumerate(zip(timestamps, closes))
                if close is not None
            ]
            if not valid:
                return None
            price = valid[-1][1]
            previous = valid[-2][1] if len(valid) > 1 else price
            open_price = valid[-1][2] if valid[-1][2] is not None else previous
            change = price - previous
            return {
                "price": round(price, 4),
                "change": round(change, 4),
                "change_pct": round((change / previous) * 100, 4) if previous else 0,
                "prev_close": round(previous, 4),
                "open": round(open_price, 4) if open_price is not None else None,
                "currency": meta.get("currency") or (
                    "TWD" if symbol.endswith((".TW", ".TWO")) else "USD"
                ),
                "exchange": meta.get("exchangeName", ""),
                "52w_high": meta.get("fiftyTwoWeekHigh"),
                "52w_low": meta.get("fiftyTwoWeekLow"),
            }
        except Exception as exc:
            log.warning("Yahoo quote failed for %s: %s", symbol, exc)
            return None

    def _handle_quote(self, query: dict[str, list[str]]) -> None:
        raw_symbols = query.get("symbols", [""])[0]
        symbols = list(dict.fromkeys(part.strip().upper() for part in raw_symbols.split(",") if part.strip()))
        if not symbols:
            self._send_json(400, {"error": "missing symbols parameter"})
            return
        if len(symbols) > MAX_SYMBOLS or any(not _valid_symbol(symbol) for symbol in symbols):
            self._send_json(400, {"error": f"provide at most {MAX_SYMBOLS} valid symbols"})
            return

        results: dict[str, Any] = {}
        failed = []
        for symbol in symbols:
            price = self._fetch_yahoo_price(symbol)
            if price:
                results[symbol] = price
            else:
                failed.append(symbol)
            time.sleep(0.1)
        status = "live" if not failed else ("partial" if results else "unavailable")
        self._send_json(
            200,
            {
                "quotes": results,
                "failed": failed,
                "status": status,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    def _handle_chart(self, query: dict[str, list[str]]) -> None:
        symbol = query.get("symbol", [""])[0].strip().upper()
        range_value = query.get("range", ["6mo"])[0]
        interval = query.get("interval", ["1d"])[0]
        if not _valid_symbol(symbol):
            self._send_json(400, {"error": "invalid or missing symbol"})
            return
        force_refresh = query.get("refresh", ["0"])[0]
        if range_value not in ALLOWED_RANGES or interval not in ALLOWED_INTERVALS or force_refresh not in {"0", "1"}:
            self._send_json(400, {"error": "unsupported range or interval"})
            return
        try:
            payload = market_store.get_chart(symbol, range_value, interval, self._fetch_yahoo_json, force=force_refresh == "1")
            if interval == "1d" and payload.get("cache", {}).get("fetched_at"):
                try:
                    quality, audit, _ = price_experiment_store.inspect_payload(symbol, payload)
                    quality.pop("bars", None)
                    payload["daily_quality"] = quality
                    payload["official_action_audit"] = audit
                except (ValueError, TypeError):
                    payload["daily_quality"] = {"status": "unavailable", "note": "無法確認日線品質；不推定完整。"}
            self._send_json(200, payload)
        except Exception as exc:
            log.warning("Yahoo chart failed for %s: %s", symbol, exc)
            self._send_json(502, {"error": "chart data is unavailable"})

    def _handle_official_price(self, query=None, update=False) -> None:
        validated = False
        try:
            if update:
                if urllib.parse.urlparse(self.path).query:
                    raise ValueError("不接受更新查詢參數")
                body = self._read_json_body()
                if body is None:
                    return
                if set(body) != {"symbol", "month", "consent_public_symbol"} or body["consent_public_symbol"] is not True:
                    raise ValueError("只接受公開代號、月份與明確同意，不接受持股／成本或自訂來源")
                official_price_store.key(body["symbol"], body["month"])
                validated = True
                result = official_price_store.refresh(body["symbol"], body["month"], True, self._fetch_official_month)
            else:
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query, keep_blank_values=True)
                if set(query or {}) != {"symbol", "month"} or any(len(v) != 1 for v in query.values()):
                    raise ValueError("只接受各一個symbol與month")
                result = official_price_store.read(query["symbol"][0], query["month"][0])
            self._send_json(200, result)
        except (ValueError, TypeError) as exc:
            self._send_json(502 if validated else 400, {"error": str(exc)})
        except sqlite3.Error:
            self._send_json(503, {"error": "官方公開行情快照無法讀寫；未修改私人帳本"})
        except OSError:
            self._send_json(502 if update else 503, {"error": "官方來源或本機快照暫時無法讀取；保留既有版本，不自動重試"})

    @staticmethod
    def _fetch_official_month(url):
        if not re.fullmatch(r"https://www\.twse\.com\.tw/exchangeReport/STOCK_DAY\?response=json&date=[0-9]{6}01&stockNo=[0-9]{4}", url):
            raise ValueError("官方來源網址不符，未查詢")
        with requests.get(url, headers={"User-Agent": "StockMonitor/1.4", "Accept": "application/json"}, timeout=15, stream=True, allow_redirects=False) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("官方來源轉址或狀態不符，未採用")
            parts, size = [], 0
            for chunk in response.iter_content(16384):
                size += len(chunk)
                if size > official_price_store.MAX_BYTES:
                    raise ValueError("官方來源回應過大，未採用")
                parts.append(chunk)
            return json.loads(b"".join(parts).decode("utf-8"))

    def _serve_json_file(self, filename: str) -> None:
        path = os.path.join(state_store.private_dir(), filename)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                self._send_json(200, json.load(handle))
        except FileNotFoundError:
            self._send_json(200, {"status": "unavailable", **({"holdings": []} if filename == "data.json" else {"data": {}})})
        except (OSError, json.JSONDecodeError) as exc:
            log.error("Cannot read %s: %s", filename, exc)
            self._send_json(500, {"error": f"{filename} is unreadable"})

    def _handle_dividends(self) -> None:
        self._serve_json_file("dividend.json")

    def _handle_portfolio(self) -> None:
        self._serve_json_file("data.json")

    def _handle_status(self, *, research: bool = False) -> None:
        cls = type(self)
        prefix = "research_refresh" if research else "refresh"
        with getattr(cls, prefix + "_lock"):
            process = getattr(cls, prefix + "_process")
            if process is not None:
                exit_code = process.poll()
                if exit_code is not None:
                    setattr(cls, prefix + "_process", None)
                    setattr(cls, prefix + "_last_exit_code", exit_code)
            refreshing = getattr(cls, prefix + "_process") is not None
            last_exit_code = getattr(cls, prefix + "_last_exit_code")
        self._send_json(200, {
            "status": "refreshing" if refreshing else "ready",
            "last_exit_code": last_exit_code,
        })

    def _handle_refresh(self, *, research: bool = False) -> None:
        cls = type(self)
        script = os.path.join(PROJECT_ROOT, "fetch_data.py")
        prefix = "research_refresh" if research else "refresh"
        with getattr(cls, prefix + "_lock"):
            process = getattr(cls, prefix + "_process")
            if process is not None:
                exit_code = process.poll()
                if exit_code is None:
                    self._send_json(409, {"error": "refresh already running"})
                    return
                setattr(cls, prefix + "_process", None)
                setattr(cls, prefix + "_last_exit_code", exit_code)
            try:
                process = subprocess.Popen(
                    [sys.executable, script] + (["--research-all"] if research else []),
                    cwd=PROJECT_ROOT,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            except OSError as exc:
                log.error("Could not start refresh: %s", exc)
                self._send_json(500, {"error": "could not start refresh"})
                return
            setattr(cls, prefix + "_process", process)
            setattr(cls, prefix + "_last_exit_code", None)
        self._send_json(202, {"status": "refresh started", "pid": process.pid})
