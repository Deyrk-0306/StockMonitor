"""Minimal client for the local Ollama chat API. Loopback only."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:11434"
DEFAULT_MODEL = "gpt-oss:20b"


class ModelError(Exception):
    """User-safe model failure."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


# Prompts contain holdings: ignore system proxies and never follow a redirect elsewhere.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _is_local(row) -> bool:
    """Ollama can also list models that run on a remote host."""
    return not (row.get("remote_host") or row.get("remote_model") or str(row.get("name", "")).endswith("cloud"))


def models(timeout=3) -> list[str]:
    try:
        with _OPENER.open(BASE + "/api/tags", timeout=timeout) as response:
            rows = json.load(response).get("models", [])
    except (OSError, ValueError):
        return []
    return [row["name"] for row in rows if _is_local(row) and "tools" in (row.get("capabilities") or [])]


def chat(model, messages, *, tools=None, schema=None, timeout=240) -> dict:
    available = models()
    if not available:
        raise ModelError("連不到本機 AI，請確認 Ollama 已啟動")
    if model not in available:
        raise ModelError("這不是已安裝的本機模型，為避免持股外傳，已拒絕使用")
    body = {"model": model, "messages": messages, "stream": False, "keep_alive": "10m",
            "options": {"num_ctx": 16384, "temperature": 0.1, "num_predict": 3000}}
    if tools:
        body["tools"] = tools
    if schema:
        body["format"] = schema
    request = urllib.request.Request(BASE + "/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            message = json.load(response).get("message")
    except urllib.error.HTTPError as exc:
        raise ModelError("找不到這個本機模型" if exc.code == 404 else "本機模型回傳錯誤") from exc
    except TimeoutError as exc:
        raise ModelError("本機模型逾時") from exc
    except (OSError, ValueError) as exc:
        raise ModelError("連不到本機 AI，請確認 Ollama 已啟動") from exc
    if not isinstance(message, dict):
        raise ModelError("本機模型回傳格式錯誤")
    return message
