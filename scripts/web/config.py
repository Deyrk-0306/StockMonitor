"""Shared limits and paths."""

from __future__ import annotations

import logging
import os
import re
import urllib.parse

HOST = "127.0.0.1"
PORT = int(os.environ.get("STOCKMONITOR_PORT", "8732"))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
APP_ID = "StockMonitor"
API_VERSION = 15
MAX_BODY_BYTES = 256 * 1024
MAX_SYMBOLS = 40
SYMBOL_RE = re.compile(r"^[A-Z0-9^.=_:-]{1,32}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
ALLOWED_RANGES = {"1d", "5d", "1wk", "1mo", "3mo", "6mo", "1y", "2y", "5y"}
ALLOWED_INTERVALS = {"1m", "5m", "15m", "30m", "60m", "1h", "1d", "1wk"}
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("stockmonitor.api")


def valid_symbol(value: str) -> bool:
    return bool(SYMBOL_RE.fullmatch(value.strip().upper()))


def safe_static_path(url_path: str) -> str | None:
    """Only the self-contained dashboard is a public static asset."""
    decoded = urllib.parse.unquote(url_path or "/")
    if decoded not in {"", "/", "/index.html"}:
        return None
    return os.path.join(PROJECT_ROOT, "index.html")
