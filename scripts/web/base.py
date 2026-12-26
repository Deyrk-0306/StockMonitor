"""Request trust checks, JSON helpers and static delivery."""

from __future__ import annotations

import http.server
import json
import os
import urllib.parse
from typing import Any

from .config import HOST, MAX_BODY_BYTES, log, safe_static_path as _safe_static_path


# Inline handlers need 'unsafe-inline'; connect-src still stops any script from sending data out.
CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'none'", "script-src 'unsafe-inline'", "style-src 'unsafe-inline'", "img-src 'self' data:", "connect-src 'self'",
    "frame-src https://www.tradingview-widget.com", "form-action 'none'", "base-uri 'none'", "frame-ancestors 'none'"))


def _refuse(name):
    raise ValueError(f"{name} is not JSON")


class BaseRoutes(http.server.BaseHTTPRequestHandler):
    server_version = "StockMonitor/2.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("%s - %s", self.address_string(), fmt % args)

    def _allowed_origins(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"http://{HOST}:{port}", f"http://localhost:{port}"}

    def _reject(self, message: str) -> bool:
        """Read a small unread body first, or Windows resets the connection before the 403 arrives."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if 0 < length <= MAX_BODY_BYTES:
            self.connection.settimeout(2)
            try:
                self.rfile.read(length)
            except OSError:
                pass
        self.close_connection = True
        self._send_json(403, {"error": message})
        return False

    def _trusted_request(self) -> bool:
        """Reject rebinding and cross-origin browser requests before routing."""
        port = self.server.server_address[1]
        hosts = self.headers.get_all("Host", [])
        allowed_hosts = {f"{HOST}:{port}", f"localhost:{port}"}
        if len(hosts) != 1 or hosts[0].lower() not in allowed_hosts:
            return self._reject("host not allowed")
        origins = self.headers.get_all("Origin", [])
        if len(origins) > 1 or (origins and origins[0] not in self._allowed_origins()):
            return self._reject("origin not allowed")
        fetch_sites = self.headers.get_all("Sec-Fetch-Site", [])
        if len(fetch_sites) > 1 or (
            fetch_sites
            and fetch_sites[0].lower() == "cross-site"
            and urllib.parse.urlparse(self.path).path.startswith("/api/")
        ):
            return self._reject("cross-site API request not allowed")
        return True

    def _send_common_headers(self, *, cache: str = "no-store") -> None:
        origin = self.headers.get("Origin")
        if origin in self._allowed_origins():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)

    def _send_json(self, status: int, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_common_headers()
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any] | None:
        try:
            content_len = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "invalid Content-Length"})
            return None
        if content_len <= 0:
            self._send_json(400, {"error": "empty request body"})
            return None
        if content_len > MAX_BODY_BYTES:
            self._send_json(413, {"error": "request body too large"})
            return None
        try:
            payload = json.loads(self.rfile.read(content_len), parse_constant=_refuse)
        except (ValueError, RecursionError):  # Also NaN, 5,000-digit integers and very deep nesting.
            self._send_json(400, {"error": "invalid JSON"})
            return None
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return None
        return payload

    def do_OPTIONS(self) -> None:
        if not self._trusted_request():
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self._send_common_headers()
        self.end_headers()

    def _serve_static(self, url_path: str) -> None:
        local_path = _safe_static_path(url_path)
        if local_path is None:
            self._send_json(404, {"error": "not found"})
            return
        if not os.path.isfile(local_path):
            self._send_json(404, {"error": "file not found"})
            return
        try:
            with open(local_path, "rb") as handle:
                body = handle.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._send_common_headers()
            self.end_headers()
            self.wfile.write(body)
        except OSError as exc:
            log.error("Cannot serve %s: %s", local_path, exc)
            self._send_json(500, {"error": "read error"})
