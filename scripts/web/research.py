"""Public research, screening and experiment handlers."""

from __future__ import annotations

import re
import sqlite3
from datetime import date

from .. import announcement_store, backtest_readiness, cashflow_store, fundamentals_store, institutional_store, market_store, price_experiment_store, research_store, screening_store, war_room
from .config import log


class ResearchRoutes:
    def _handle_price_experiment(self) -> None:
        payload = self._read_json_body()
        if payload is None:
            return
        inputs_validated = False
        try:
            if set(payload) - {"symbol", "range", "settings", "refresh", "acknowledge_price_only", "end_date"}:
                raise ValueError("unsupported experiment field")
            symbol = payload.get("symbol")
            interval = payload.get("range", "1y")
            settings = payload.get("settings")
            if not isinstance(symbol, str) or not re.fullmatch(r"[0-9A-Z]{4,8}\.(TW|TWO)", symbol):
                raise ValueError("Taiwan symbol required")
            if interval not in {"1y", "2y"} or not isinstance(settings, dict) or payload.get("acknowledge_price_only") is not True:
                raise ValueError("explicit price-only acknowledgment, range and assumptions required")
            if "refresh" in payload and not isinstance(payload["refresh"], bool):
                raise ValueError("refresh must be boolean")
            from_types = price_experiment_store.strategy_replay
            if set(settings) - set(from_types.REQUIRED_SETTINGS):
                raise ValueError("unsupported experiment assumption")
            # Validate costs before any source fetch, without accepting caller OHLCV.
            from_types._settings(settings)
            selected_end = payload.get("end_date")
            if selected_end is not None and (not isinstance(selected_end, str) or date.fromisoformat(selected_end).isoformat() != selected_end):
                raise ValueError("end_date must be YYYY-MM-DD")
            inputs_validated = True
            source = market_store.get_chart(symbol, interval, "1d", self._fetch_yahoo_json, force=payload.get("refresh", False))
            benchmark = None
            try:
                benchmark = source if symbol == "0050.TW" else market_store.get_chart("0050.TW", interval, "1d", self._fetch_yahoo_json)
            except Exception:
                pass  # Missing benchmark remains missing; never zero.
            self._send_json(200, price_experiment_store.create_run(symbol, interval, settings, source, benchmark_payload=benchmark, end_date=selected_end))
        except (TypeError, ValueError) as exc:
            self._send_json(503 if inputs_validated else 400, {"error": "price source validation unavailable" if inputs_validated else str(exc)})
        except Exception as exc:
            log.warning("Price experiment unavailable: %s", type(exc).__name__)
            self._send_json(503, {"error": "price experiment source or local storage unavailable"})

    def _handle_price_read(self, url_path) -> None:
        match = re.fullmatch(r"/api/research/price-experiments/([a-f0-9]{64})(?:/export)?", url_path)
        if not match:
            self._send_json(400, {"error": "invalid price experiment ID"})
            return
        try:
            run = price_experiment_store.read_run(match[1])
            self._send_json(200 if run else 404, run or {"error": "price experiment not found"})
        except (OSError, ValueError, sqlite3.DatabaseError):
            self._send_json(503, {"error": "local price experiment unavailable"})

    def _handle_workbench_profile(self, query, reader) -> None:
        try:
            self._send_json(200, reader(query.get("symbol", [""])[0]))
        except (TypeError, ValueError) as exc:
            self._send_json(400, {"error": str(exc)})
        except (OSError, sqlite3.DatabaseError) as exc:
            log.warning("Workbench source unavailable: %s", type(exc).__name__)
            self._send_json(503, {"error": "local research source unavailable"})

    def _handle_institutional_update(self) -> None:
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            result = institutional_store.update_market(payload.get("market"), requested_date=payload.get("requested_date"))
            self._send_json(200 if result.get("ok") else 503, result)
        except (TypeError, ValueError) as exc:
            self._send_json(400, {"error": str(exc)})

    def _handle_announcement_update(self) -> None:
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            if set(payload) - {"markets"}:
                raise ValueError("only markets may be provided")
            markets = payload.get("markets")
            if markets is not None and (not isinstance(markets, list) or not markets or any(not isinstance(market, str) or market not in {"TWSE", "TPEx"} for market in markets)):
                raise ValueError("markets must be a nonempty list of TWSE/TPEx")
            result = announcement_store.request_update(markets=markets)
            self._send_json(200 if result.get("status") == "success" else 503, result)
        except (TypeError, ValueError) as exc:
            self._send_json(400, {"error": str(exc)})
        except (OSError, sqlite3.DatabaseError):
            self._send_json(503, {"error": "announcement source unavailable"})

    def _handle_war_room(self, query) -> None:
        try:
            if set(query) - {"symbols"} or any(len(v) != 1 for v in query.values()):
                raise ValueError("only one symbols query allowed")
            raw = query.get("symbols", [""])[0]
            self._send_json(200, war_room.profile(raw.split(",") if raw else []))
        except (TypeError, ValueError) as exc:
            self._send_json(400, {"error": str(exc)})
        except (OSError, sqlite3.DatabaseError):
            self._send_json(503, {"error": "war room storage unavailable"})

    def _handle_war_refresh(self) -> None:
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            if set(payload) - {"sources"}:
                raise ValueError("only sources may be provided")
            result = war_room.refresh(sources=payload.get("sources"))
            self._send_json(200, result)
        except (TypeError, ValueError) as exc:
            self._send_json(400, {"error": str(exc)})
        except (OSError, sqlite3.DatabaseError):
            self._send_json(503, {"error": "war room refresh unavailable"})

    def _handle_readiness(self) -> None:
        try:
            self._send_json(200, backtest_readiness.build_report())
        except (OSError, ValueError, sqlite3.DatabaseError) as exc:
            log.warning("Readiness unavailable: %s", type(exc).__name__)
            self._send_json(503, {"error": "readiness inspection unavailable"})

    def _handle_research_coverage(self) -> None:
        try:
            self._send_json(200, research_store.universe_coverage())
        except (OSError, ValueError, sqlite3.DatabaseError) as exc:
            log.warning("Research coverage unavailable: %s", exc)
            self._send_json(503, {"error": "research database is unavailable"})

    def _handle_research_universe(self, query: dict[str, list[str]]) -> None:
        try:
            limit = int(query.get("limit", ["50"])[0])
            offset = int(query.get("offset", ["0"])[0])
            market = query.get("market", [""])[0]
            search = query.get("q", [""])[0]
            result = research_store.list_universe(market=market, query=search, limit=limit, offset=offset)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except (OSError, sqlite3.DatabaseError) as exc:
            log.warning("Research universe unavailable: %s", exc)
            self._send_json(503, {"error": "research database is unavailable"})
            return
        self._send_json(200, result)

    def _handle_research_revenue(self, query: dict[str, list[str]]) -> None:
        try:
            limit = int(query.get("limit", ["50"])[0])
            offset = int(query.get("offset", ["0"])[0])
            market = query.get("market", [""])[0]
            search = query.get("q", [""])[0]
            raw_yoy = query.get("min_yoy", [""])[0]
            raw_ytd = query.get("min_ytd", [""])[0]
            result = research_store.screen_revenue(
                market=market, query=search, min_yoy=float(raw_yoy) if raw_yoy else None,
                min_ytd=float(raw_ytd) if raw_ytd else None, limit=limit, offset=offset,
            )
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except (OSError, sqlite3.DatabaseError) as exc:
            log.warning("Revenue screen unavailable: %s", exc)
            self._send_json(503, {"error": "research database is unavailable"})
            return
        self._send_json(200, result)

    def _handle_screen_create(self) -> None:
        criteria = self._read_json_body()
        if criteria is None:
            return
        try:
            result = screening_store.create_run(criteria)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except screening_store.ResearchNotReady as exc:
            self._send_json(503, {"error": str(exc)})
            return
        except (OSError, sqlite3.DatabaseError) as exc:
            log.warning("Screening failed: %s", exc)
            self._send_json(503, {"error": "screening database is unavailable"})
            return
        self._send_json(200, result)

    def _handle_screen_read(self, path: str, query: dict[str, list[str]]) -> None:
        parts = path.removeprefix("/api/research/screens/").split("/")
        if len(parts) not in {1, 2} or len(parts) == 2 and parts[1] != "export":
            self._send_json(404, {"error": "screening endpoint not found"})
            return
        try:
            result = screening_store.read_run(parts[0], view=query.get("view", ["accepted"])[0],
                                             limit=int(query.get("limit", ["50"])[0]), offset=int(query.get("offset", ["0"])[0]),
                                             export=len(parts) == 2)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except (OSError, sqlite3.DatabaseError) as exc:
            log.warning("Stored screen unavailable: %s", exc)
            self._send_json(503, {"error": "screening database is unavailable"})
            return
        self._send_json(200 if result else 404, result or {"error": "screening run not found"})

    def _handle_fundamentals(self, query: dict[str, list[str]]) -> None:
        try:
            result = fundamentals_store.profile(query.get("symbol", [""])[0])
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except (OSError, sqlite3.DatabaseError) as exc:
            log.warning("Fundamentals unavailable: %s", exc)
            self._send_json(503, {"error": "fundamentals database is unavailable"})
            return
        self._send_json(200, result)

    def _handle_fundamentals_coverage(self) -> None:
        try:
            self._send_json(200, fundamentals_store.coverage())
        except (OSError, sqlite3.DatabaseError) as exc:
            log.warning("Fundamentals coverage unavailable: %s", exc)
            self._send_json(503, {"error": "fundamentals database is unavailable"})

    def _handle_screen_compare(self, query: dict[str, list[str]]) -> None:
        try:
            result = screening_store.compare_runs(query.get("left", [""])[0], query.get("right", [""])[0],
                                                  view=query.get("view", ["entered"])[0],
                                                  limit=int(query.get("limit", ["50"])[0]), offset=int(query.get("offset", ["0"])[0]))
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except LookupError as exc:
            self._send_json(404, {"error": str(exc)})
            return
        except (OSError, sqlite3.DatabaseError) as exc:
            log.warning("Screen comparison unavailable: %s", exc)
            self._send_json(503, {"error": "screening comparison is unavailable"})
            return
        self._send_json(200, result)

    def _handle_cashflows(self, query: dict[str, list[str]]) -> None:
        try:
            self._send_json(200, cashflow_store.profile(query.get("symbol", [""])[0]))
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except (OSError, sqlite3.DatabaseError) as exc:
            log.warning("Cash flows unavailable: %s", exc)
            self._send_json(503, {"error": "cash-flow database is unavailable"})

    def _handle_cashflows_coverage(self) -> None:
        try:
            self._send_json(200, cashflow_store.coverage())
        except (OSError, sqlite3.DatabaseError) as exc:
            log.warning("Cash-flow coverage unavailable: %s", exc)
            self._send_json(503, {"error": "cash-flow database is unavailable"})
