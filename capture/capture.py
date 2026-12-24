"""Capture endpoint: records every HTTP request it receives and can fail on request.

Every path outside /_capture/ is recorded and answered with 200 and {"code": 200}, the
response Amplitude's batch API gives, unless a fault matches. The control API:

  GET    /_capture/health            {"ok": true}
  GET    /_capture/requests          recorded requests, oldest first; ?path=/prefix filters
  DELETE /_capture/requests          forget every recorded request
  POST   /_capture/faults            queue a fault, see below
  GET    /_capture/faults            the queued faults
  DELETE /_capture/faults            drop every queued fault

A fault is JSON: {"path": "/amplitude", "status": 503, "count": 2, "retry_after": 1,
"delay_ms": 0}. The next `count` requests whose path starts with `path` get it: they wait
`delay_ms` (a delay longer than the client's timeout simulates a timeout), then get
`status`, with a Retry-After header when `retry_after` is set. Faults apply in the order
they were queued. A faulted request is still recorded, with the fault it got.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

LOCK = threading.Lock()
REQUESTS: list[dict] = []
FAULTS: list[dict] = []


def take_fault(path: str) -> dict | None:
    with LOCK:
        for fault in FAULTS:
            if path.startswith(fault.get("path", "/")) and fault["remaining"] > 0:
                fault["remaining"] -= 1
                return dict(fault)
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"{self.command} {self.path} -> {args[1] if len(args) > 1 else ''}", flush=True)

    def reply(self, status: int, body: object, headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def control(self, url) -> None:
        if url.path == "/_capture/health":
            return self.reply(200, {"ok": True})
        if url.path == "/_capture/requests":
            if self.command == "DELETE":
                with LOCK:
                    REQUESTS.clear()
                return self.reply(200, {"cleared": True})
            prefix = parse_qs(url.query).get("path", ["/"])[0]
            with LOCK:
                return self.reply(200, [r for r in REQUESTS if r["path"].startswith(prefix)])
        if url.path == "/_capture/faults":
            if self.command == "POST":
                try:
                    fault = json.loads(self.read_body() or b"{}")
                    fault["status"] = int(fault.get("status", 500))
                    fault["remaining"] = int(fault.get("count", 1))
                except (ValueError, TypeError) as e:
                    return self.reply(400, {"error": str(e)})
                with LOCK:
                    FAULTS.append(fault)
                return self.reply(201, fault)
            if self.command == "DELETE":
                with LOCK:
                    FAULTS.clear()
                return self.reply(200, {"cleared": True})
            with LOCK:
                return self.reply(200, FAULTS)
        return self.reply(404, {"error": "unknown control path"})

    def handle_any(self) -> None:
        url = urlsplit(self.path)
        if url.path.startswith("/_capture/"):
            return self.control(url)
        raw = self.read_body()
        try:
            body: object = json.loads(raw) if raw else None
        except ValueError:
            body = raw.decode("utf-8", "replace")
        fault = take_fault(url.path)
        with LOCK:
            REQUESTS.append(
                {
                    "id": len(REQUESTS) + 1,
                    "time": time.time(),
                    "method": self.command,
                    "path": url.path,
                    "query": url.query,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                    "fault": fault,
                }
            )
        if fault:
            time.sleep(fault.get("delay_ms", 0) / 1000)
            headers = {}
            if fault.get("retry_after") is not None:
                headers["Retry-After"] = str(fault["retry_after"])
            return self.reply(fault["status"], {"error": "fault injected by capture"}, headers)
        return self.reply(200, {"code": 200})

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any


if __name__ == "__main__":
    print("capture listening on :9000", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()
