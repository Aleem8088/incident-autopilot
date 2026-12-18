"""A deliberately flaky HTTP service for the demo (standard library only).

* ``GET /``             fails with HTTP 500 at the current error rate
* ``GET /metrics``      Prometheus counters: demo_http_requests_total{code}
* ``POST /admin/chaos?error_rate=0.6``  inject failures
* ``POST /admin/reset`` go back to the known-good config (error rate 0); this is the
  endpoint the demo runbook calls as its first remediation step
* ``GET /healthz``

A background thread sends itself ~20 requests per second so there is always traffic.
"""

from __future__ import annotations

import contextlib
import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("PORT", "8000"))

_lock = threading.Lock()
_state = {"error_rate": float(os.environ.get("ERROR_RATE", "0"))}
_counts: dict[str, int] = {"200": 0, "500": 0}
_resets = 0


class Handler(BaseHTTPRequestHandler):
    server_version = "flaky-app/1"

    def log_message(self, format: str, *args: object) -> None:
        if not self.path.startswith(("/metrics", "/healthz")) and self.path != "/":
            super().log_message(format, *args)

    def _send(self, code: int, body: str, ctype: str = "application/json") -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/":
            with _lock:
                failing = random.random() < _state["error_rate"]
                code = "500" if failing else "200"
                _counts[code] += 1
            self._send(int(code), json.dumps({"ok": not failing}))
        elif path == "/metrics":
            with _lock:
                lines = [
                    "# HELP demo_http_requests_total Requests served by flaky-app.",
                    "# TYPE demo_http_requests_total counter",
                    *(f'demo_http_requests_total{{code="{c}"}} {n}' for c, n in _counts.items()),
                    "# HELP demo_error_rate Configured failure probability.",
                    "# TYPE demo_error_rate gauge",
                    f"demo_error_rate {_state['error_rate']}",
                    "# HELP demo_resets_total Calls to /admin/reset.",
                    "# TYPE demo_resets_total counter",
                    f"demo_resets_total {_resets}",
                ]
            self._send(200, "\n".join(lines) + "\n", "text/plain; version=0.0.4")
        elif path == "/healthz":
            self._send(200, '{"status":"ok"}')
        else:
            self._send(404, '{"error":"not found"}')

    def do_POST(self) -> None:
        global _resets
        url = urlsplit(self.path)
        if url.path == "/admin/chaos":
            try:
                rate = float(parse_qs(url.query).get("error_rate", ["0.6"])[0])
            except ValueError:
                self._send(400, '{"error":"error_rate must be a number"}')
                return
            with _lock:
                _state["error_rate"] = min(max(rate, 0.0), 1.0)
            self._send(200, json.dumps(_state))
        elif url.path == "/admin/reset":
            with _lock:
                _state["error_rate"] = 0.0
                _resets += 1
            self._send(200, json.dumps({**_state, "reset": True}))
        else:
            self._send(404, '{"error":"not found"}')


def traffic() -> None:
    while True:
        # 500s raise HTTPError (a URLError); they are counted server-side already.
        with contextlib.suppress(urllib.error.URLError, OSError):
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=2).read()
        time.sleep(0.05)


if __name__ == "__main__":
    threading.Thread(target=traffic, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
