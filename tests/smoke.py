"""Smoke test for the example infrastructure: run after `docker compose up -d --wait`.

Reads the credentials the setup service wrote and checks, end to end, what the example
projects rely on: relay delivery to Amplitude (through the capture endpoint), validation,
retries on injected faults, publish webhooks, and OTLP traces and logs. Standard library
only. Usage: python3 tests/smoke.py [path/to/credentials.env]
"""

import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

STATE = Path(os.environ.get("STATE_DIR", Path(__file__).resolve().parent.parent / ".state"))
CREDS = Path(sys.argv[1]) if len(sys.argv) > 1 else STATE / "credentials.env"
ENV = dict(line.split("=", 1) for line in CREDS.read_text().splitlines() if "=" in line)
RELAY, CAPTURE = ENV["EVENT_SPEC_RELAY_URL"], ENV["CAPTURE_URL"]
OTLP, JAEGER = ENV["OTEL_EXPORTER_OTLP_ENDPOINT"], ENV["JAEGER_URL"]
failures: list[str] = []
# The relay's Amplitude request timeout: event-spec's provider default, which a relay
# destination's config doesn't change.
RELAY_TIMEOUT_S = 30


def call(method: str, url: str, body: object = None, key: str | None = None) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode()


def check(name: str, ok: bool, detail: object = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f": {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def wait_until(fn, timeout: float = 20.0):
    deadline = time.time() + timeout
    while True:
        result = fn()
        if result or time.time() > deadline:
            return result
        time.sleep(0.5)


def amplitude_events(marker: str) -> list[dict]:
    """The events with insert_id == marker that reached the capture endpoint, one per attempt."""
    _, reqs = call("GET", f"{CAPTURE}/_capture/requests?path=/amplitude")
    hits = []
    for r in reqs:
        body = r["body"] if isinstance(r["body"], dict) else {}
        for ev in body.get("events", []):
            if ev.get("event_properties", {}).get("smoke_marker") == marker:
                hits.append({"request": r, "event": ev})
    return hits


def track(marker: str, **props: object) -> tuple[int, object]:
    properties = {"product_id": "SKU-1", "quantity": 1, "price": 9.5, "smoke_marker": marker}
    properties.update(props)
    return call(
        "POST",
        f"{RELAY}/v1/track",
        {
            "source": "web-app",
            "event_name": "Product Added To Cart",
            "properties": properties,
            "context": {"user_id": "smoke-user"},
        },
        ENV["EVENT_SPEC_PUBLISHER_KEY"],
    )


# Relay delivery: the relay validates, then sends to the capture-amplitude destination.
call("DELETE", f"{CAPTURE}/_capture/faults")
marker = secrets.token_hex(4)
status, body = track(marker)
check("relay accepts a valid event", 200 <= status < 300, (status, body))
hits = wait_until(lambda: amplitude_events(marker))
check("relay delivers it to Amplitude's batch API", bool(hits), "nothing captured")
if hits:
    req, ev = hits[0]["request"], hits[0]["event"]
    check("on Amplitude's path", req["path"] == "/amplitude/batch", req["path"])
    check("with the destination's API key", req["body"].get("api_key") == "example-amplitude-key")
    check("with the user", ev.get("user_id") == "smoke-user", ev.get("user_id"))
    check("with the event name", ev.get("event_type") == "Product Added To Cart", ev.get("event_type"))

# Validation: quantity has maximum 99, and product_id is required.
status, body = track(secrets.token_hex(4), quantity=500)
check("relay rejects a value above the maximum", status == 400, (status, body))
status, body = track(secrets.token_hex(4), product_id=None)
check("relay rejects a missing required property", status == 400, (status, body))

# Retries: the next two Amplitude requests fail with 503, then one 429 with Retry-After.
call("POST", f"{CAPTURE}/_capture/faults", {"path": "/amplitude", "status": 503, "count": 2})
marker = secrets.token_hex(4)
track(marker)
hits = wait_until(lambda: (h := amplitude_events(marker)) and h[-1]["request"]["fault"] is None and h, 60)
check("the provider retries after 5xx and then delivers", bool(hits) and len(hits) >= 3,
      [h["request"]["fault"] for h in amplitude_events(marker)])

call("POST", f"{CAPTURE}/_capture/faults", {"path": "/amplitude", "status": 429, "count": 1, "retry_after": 1})
marker = secrets.token_hex(4)
track(marker)
hits = wait_until(lambda: (h := amplitude_events(marker)) and h[-1]["request"]["fault"] is None and h, 60)
check("the provider retries after 429 and then delivers", bool(hits) and len(hits) >= 2,
      [h["request"]["fault"] for h in amplitude_events(marker)])
# Timeouts: the relay's Amplitude requests time out after 30 seconds (RELAY_TIMEOUT_S), so
# a request held just past that times out, and the provider retries and then delivers.
call("POST", f"{CAPTURE}/_capture/faults",
     {"path": "/amplitude", "status": 500, "count": 1, "delay_ms": (RELAY_TIMEOUT_S + 1) * 1000})
marker = secrets.token_hex(4)
track(marker)
hits = wait_until(lambda: (h := amplitude_events(marker)) and h[-1]["request"]["fault"] is None and h,
                  RELAY_TIMEOUT_S + 30)
check("the provider retries after a timeout and then delivers", bool(hits) and len(hits) >= 2,
      [h["request"]["fault"] for h in amplitude_events(marker)])
call("DELETE", f"{CAPTURE}/_capture/faults")

# Webhooks: setup published the example plan, and every publish notifies the webhook.
_, hooks = call("GET", f"{CAPTURE}/_capture/requests?path=/webhooks")
names = {h["body"]["event"]["name"] for h in hooks if isinstance(h["body"], dict) and "event" in h["body"]}
check("publish webhooks reach the capture endpoint", "product_added_to_cart" in names, sorted(names))

# OpenTelemetry: a span and a log record through the collector.
trace_id, span_id = secrets.token_hex(16), secrets.token_hex(8)
now = time.time_ns()
resource = {"attributes": [{"key": "service.name", "value": {"stringValue": "infra-smoke"}}]}
status, _ = call("POST", f"{OTLP}/v1/traces", {"resourceSpans": [{"resource": resource, "scopeSpans": [{"spans": [
    {"traceId": trace_id, "spanId": span_id, "name": "smoke", "kind": 1,
     "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 1_000_000)}]}]}]})
check("the collector accepts OTLP traces", status == 200, status)
found = wait_until(lambda: call("GET", f"{JAEGER}/api/traces/{trace_id}")[0] == 200, 30)
check("the span is queryable in Jaeger", bool(found))
status, _ = call("POST", f"{OTLP}/v1/logs", {"resourceLogs": [{"resource": resource, "scopeLogs": [{"logRecords": [
    {"timeUnixNano": str(now), "severityText": "INFO", "body": {"stringValue": f"smoke {trace_id}"}}]}]}]})
check("the collector accepts OTLP logs", status == 200, status)
for kind in ("traces", "logs"):
    path = STATE / "otel" / f"{kind}.jsonl"
    found = wait_until(lambda: path.exists() and trace_id in path.read_text(), 15)
    check(f"the collector writes {kind} to {path.name}", bool(found))

print(f"\n{len(failures)} failure(s)" if failures else "\nall checks passed")
sys.exit(1 if failures else 0)
