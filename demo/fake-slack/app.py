"""A stand-in for a Slack incoming webhook (standard library only).

* ``POST /services/<anything>`` accepts ``{"text": ...}`` like Slack does. With
  ``FAIL_FIRST_ATTEMPT=1`` every other POST gets a 503, so every notification needs
  one retry; that makes the notifier's retry/backoff path visible in the demo.
* ``GET /messages`` returns what was accepted, plus how many POSTs were refused.
"""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "9000"))
FAIL_FIRST_ATTEMPT = os.environ.get("FAIL_FIRST_ATTEMPT", "1") == "1"

_lock = threading.Lock()
_messages: list[dict[str, object]] = []
_posts = 0
_refused = 0


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: str) -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        global _posts, _refused
        if not self.path.startswith("/services/"):
            self._send(404, '{"error":"not found"}')
            return
        length = int(self.headers.get("Content-Length", "0"))
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
            text = payload["text"]
        except (ValueError, KeyError):
            self._send(400, '{"error":"invalid_payload"}')
            return
        with _lock:
            _posts += 1
            if FAIL_FIRST_ATTEMPT and _posts % 2 == 1:
                _refused += 1
                self._send(503, '{"error":"try again"}')
                return
            _messages.append({"text": text, "received_at": time.time()})
        print(f"[fake-slack] {text}", flush=True)
        self._send(200, "ok")

    def do_GET(self) -> None:
        if self.path == "/messages":
            with _lock:
                body = json.dumps({"messages": _messages, "refused": _refused})
            self._send(200, body)
        elif self.path == "/healthz":
            self._send(200, '{"status":"ok"}')
        else:
            self._send(404, '{"error":"not found"}')

    def log_message(self, format: str, *args: object) -> None:
        return


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
