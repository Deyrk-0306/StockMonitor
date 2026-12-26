"""Loopback HTTP server for StockMonitor: routing only.

Handlers live in scripts/web, grouped by domain.
"""

from __future__ import annotations

import http.server
import os
import subprocess
import sys
import threading
import urllib.parse

if not __package__:  # started as "python scripts/api_server.py"
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import scripts  # noqa: F401
    __package__ = "scripts"

import time  # noqa: E402,F401
import requests  # noqa: E402,F401

from . import (announcement_store, backtest_readiness, cashflow_store, codex_support, fundamentals_store, institutional_store, ledger_history,  # noqa: E402,F401
               ledger_market_refresh, ledger_store, ledger_valuation, market_store, official_price_store,
               portfolio_risk, price_experiment_store, research_store, screening_store, war_room)
from .web.agent import AgentRoutes  # noqa: E402
from .web.assistant import AssistantRoutes  # noqa: E402
from .web.base import BaseRoutes  # noqa: E402
from .web.config import API_VERSION, APP_ID, HOST, MAX_BODY_BYTES, MAX_SYMBOLS, PORT, PROJECT_ROOT, log, safe_static_path as _safe_static_path, valid_symbol as _valid_symbol  # noqa: E402,F401
from .web.market import MarketRoutes  # noqa: E402
from .web.private import PrivateRoutes  # noqa: E402
from .web.research import ResearchRoutes  # noqa: E402

AGENT_PREFIXES = ("/api/state", "/api/agent", "/api/patrol", "/api/advice", "/api/momentum")


class QuoteAPIHandler(MarketRoutes, ResearchRoutes, PrivateRoutes, AgentRoutes, AssistantRoutes, BaseRoutes):
    refresh_lock = threading.Lock()
    refresh_process: subprocess.Popen[bytes] | None = None
    refresh_last_exit_code: int | None = None
    research_refresh_lock = threading.Lock()
    research_refresh_process: subprocess.Popen[bytes] | None = None
    research_refresh_last_exit_code: int | None = None

    def do_GET(self) -> None:
        if not self._trusted_request():
            return
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        routes = {
            "/api/ledger": lambda: self._handle_ledger("read"),
            "/api/ledger/export": lambda: self._handle_ledger("export"),
            "/api/ledger/valuation": lambda: self._handle_ledger("valuation"),
            "/api/ledger/history": lambda: self._handle_ledger("history"),
            "/api/research/official-price": lambda: self._handle_official_price(query),
            "/api/health": lambda: self._send_json(200, {
                "status": "ok",
                "app": APP_ID,
                "api_version": API_VERSION,
                "project_root": PROJECT_ROOT,
            }),
            "/api/quote": lambda: self._handle_quote(query),
            "/api/chart": lambda: self._handle_chart(query),
            "/api/dividends": self._handle_dividends,
            "/api/portfolio": self._handle_portfolio,
            "/api/status": self._handle_status,
            "/api/research/coverage": self._handle_research_coverage,
            "/api/research/universe": lambda: self._handle_research_universe(query),
            "/api/research/revenue": lambda: self._handle_research_revenue(query),
            "/api/research/fundamentals": lambda: self._handle_fundamentals(query),
            "/api/research/fundamentals/coverage": self._handle_fundamentals_coverage,
            "/api/research/cashflows": lambda: self._handle_cashflows(query),
            "/api/research/cashflows/coverage": self._handle_cashflows_coverage,
            "/api/research/compare": lambda: self._handle_screen_compare(query),
            "/api/research/status": lambda: self._handle_status(research=True),
            "/api/research/institutional": lambda: self._handle_workbench_profile(query, institutional_store.profile),
            "/api/research/backtest-readiness": lambda: self._handle_readiness(),
            "/api/research/announcements": lambda: self._handle_workbench_profile(query, announcement_store.profile),
            "/api/research/codex/status": lambda: self._send_json(200, codex_support.status()),
        }
        if parsed.path.startswith(AGENT_PREFIXES):
            self._agent_get(parsed.path)
        elif parsed.path in {"/api/research/official-price/update", "/api/ledger/market-refresh", "/api/ledger/preview", "/api/ledger/commit", "/api/research/codex/preview", "/api/research/codex/summary"}:
            self._send_json(405, {"error": "POST required"})
        elif parsed.path == "/api/research/war-room":
            self._handle_war_room(query)
        elif parsed.path in {"/api/refresh", "/api/research/refresh", "/api/research/screens", "/api/research/institutional/update", "/api/research/portfolio-risk", "/api/research/announcements/update", "/api/research/price-experiment", "/api/research/war-room/refresh"}:
            self.send_response(405)
            self.send_header("Allow", "POST")
            self._send_common_headers()
            self.end_headers()
        elif parsed.path.startswith("/api/research/screens/"):
            self._handle_screen_read(parsed.path, query)
        elif parsed.path.startswith("/api/research/price-experiments/"):
            self._handle_price_read(parsed.path)
        elif parsed.path in routes:
            routes[parsed.path]()
        elif parsed.path.startswith("/api/"):
            self._send_json(404, {"error": "API endpoint not found"})
        else:
            self._serve_static(parsed.path)

    def do_POST(self) -> None:
        if not self._trusted_request():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith(AGENT_PREFIXES):
            self._agent_post(parsed.path)
        elif parsed.path == "/api/research/official-price/update":
            self._handle_official_price(update=True)
        elif parsed.path == "/api/ledger/market-refresh":
            self._handle_ledger("market-refresh")
        elif parsed.path in {"/api/ledger/preview", "/api/ledger/commit"}:
            self._handle_ledger("commit" if parsed.path.endswith("/commit") else "preview")
        elif parsed.path in {"/api/research/codex/preview", "/api/research/codex/summary"}:
            self._handle_codex(parsed.path.endswith("/summary"))
        elif parsed.path == "/api/research/war-room/refresh":
            self._handle_war_refresh()
        elif parsed.path == "/api/refresh":
            self._handle_refresh()
        elif parsed.path == "/api/research/refresh":
            self._handle_refresh(research=True)
        elif parsed.path == "/api/research/screens":
            self._handle_screen_create()
        elif parsed.path == "/api/research/institutional/update":
            self._handle_institutional_update()
        elif parsed.path == "/api/research/portfolio-risk":
            self._handle_portfolio_risk()
        elif parsed.path == "/api/research/announcements/update":
            self._handle_announcement_update()
        elif parsed.path == "/api/research/price-experiment":
            self._handle_price_experiment()
        else:
            # Windows resets the connection if a reply is sent with the body unread.
            length = self.headers.get("Content-Length", "0")
            self.rfile.read(min(int(length), MAX_BODY_BYTES) if length.isdigit() else 0)
            self._send_json(404, {"error": "API endpoint not found"})


class LocalThreadingHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True


def main() -> None:
    server = LocalThreadingHTTPServer((HOST, PORT), QuoteAPIHandler)
    print(f"StockMonitor running at http://{HOST}:{PORT}")
    print("Local-only server; press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
