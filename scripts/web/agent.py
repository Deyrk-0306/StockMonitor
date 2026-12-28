"""Private state, research agent and daily patrol endpoints."""

from __future__ import annotations

import os
import sqlite3

from .. import announcement_store, state_store
from ..agent import advice, llm, momentum, patrol, prices, questions, runner, tools
from .config import MODEL_RE, log

JOBS = runner.Jobs()
ADVICE = advice.Daily()
MOMENTUM = momentum.Monthly()


class AgentRoutes:
    def _toolbox(self, question, strategies=()):
        return lambda book: tools.Toolbox(book, question, self._fetch_yahoo_json, self._fetch_official_month, strategies=strategies)

    def _patrol_price(self, symbol):
        return prices.latest(symbol, self._fetch_yahoo_json, self._fetch_official_month)

    @staticmethod
    def _patrol_announcements(symbols):
        """Refresh the public bulletin once, then match locally. No holdings leave."""
        announcement_store.request_update()
        found = {}
        for symbol in symbols:
            if not symbol.endswith((".TW", ".TWO")):
                continue
            profile = announcement_store.profile(symbol, limit=5)
            source = profile.get("source") or {}
            found[symbol] = [{"title": row["title"], "source": {"name": "公開資訊觀測站重大訊息", "url": source.get("dataset_url"), "as_of": source.get("source_reported_date")}}
                             for row in profile["items"]]
        return found

    def _agent_reply(self, work) -> None:
        try:
            result = work()
            self._send_json(200 if result is not None else 404, result if result is not None else {"error": "找不到資料"})
        except state_store.Conflict as exc:
            self._send_json(409, {"error": str(exc)})
        except (ValueError, TypeError, KeyError) as exc:
            self._send_json(400, {"error": str(exc) if isinstance(exc, ValueError) else "欄位不完整"})
        except (OSError, sqlite3.Error) as exc:
            log.warning("Agent storage unavailable: %s", type(exc).__name__)
            self._send_json(503, {"error": "本機資料庫暫時無法讀寫，沒有修改任何資料"})

    def _agent_get(self, path) -> None:
        if path == "/api/state":
            self._agent_reply(lambda: {**state_store.read(), "demo": bool(os.environ.get("STOCKMONITOR_DEMO"))})
        elif path == "/api/patrol":
            self._agent_reply(lambda: patrol.stored() or {"day": patrol.today(), "status": "none"})
        elif path == "/api/advice":
            self._agent_reply(ADVICE.read)
        elif path == "/api/momentum":
            self._agent_reply(MOMENTUM.read)
        elif path == "/api/agent/models":
            self._agent_reply(lambda: {"models": llm.models(), "default": llm.DEFAULT_MODEL})
        elif path.startswith("/api/agent/runs/"):
            self._agent_reply(lambda: JOBS.read(path.rsplit("/", 1)[1]))
        else:
            self._send_json(404, {"error": "API endpoint not found"})

    def _agent_post(self, path) -> None:
        body = self._read_json_body()
        if body is None:
            return
        actions = {
            "/api/state/import": lambda: state_store.import_browser(body),
            "/api/state/save": lambda: state_store.replace(body["kind"], body["value"], body["revision"]),
            "/api/state/undo": lambda: state_store.undo(body["revision"]),
            "/api/agent/ask": lambda: self._ask(body),
            "/api/agent/draft": lambda: tools.resolve_draft(body["id"], body["accept"] is True),
            "/api/patrol": lambda: patrol.run(self._patrol_price, self._patrol_announcements, force=body.get("force") is True),
        }
        actions["/api/advice"] = lambda: ADVICE.start(lambda question, book: self._toolbox(question)(book), force=body.get("force") is True,
                                                      wait=advice.wait_for(lambda: JOBS.current is not None))
        actions["/api/momentum"] = lambda: MOMENTUM.start(self._fetch_yahoo_json)
        if path in actions:
            self._agent_reply(actions[path])
        else:
            self._send_json(404, {"error": "API endpoint not found"})

    def _ask(self, body):
        question, model = body.get("question"), body.get("model") or llm.DEFAULT_MODEL
        if not isinstance(question, str) or not question.strip() or len(question) > runner.MAX_QUESTION:
            raise ValueError("請輸入 1 到 1000 字的問題")
        if not isinstance(model, str) or not MODEL_RE.fullmatch(model):
            raise ValueError("模型名稱無效")
        known = [*questions.companies().values(), *(row["name"] for row in state_store.read()["holdings"])]
        question = question.strip()
        reply = questions.order_reply(question)
        if reply is None:
            question, reply = questions.choose_market(question, known, runner.pending())
        return {"id": JOBS.start(question, model, self._toolbox(question, tools.clean_strategies(body.get("strategies"))), reply=reply)}
