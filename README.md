# event-spec-example-infra

Shared services for the [event-spec](https://github.com/dejanradmanovic/event-spec) example
projects, in CI and locally. With these services running, the server-side features and the
hooks' output can be checked, not just run: what the relay delivered, the retries after a
failure, the spans the OpenTelemetry hook created.

| Service | What it is |
|---|---|
| `registry` | The event-spec registry server and relay, from `ghcr.io/dejanradmanovic/event-spec-server` |
| `capture` | Records every request it receives and can fail on request. The relay's Amplitude destination sends here instead of to Amplitude |
| `otel-collector` | Receives OTLP traces and logs, sends traces to Jaeger, and writes both to files |
| `jaeger` | Stores traces, so tests can query spans, their parents and attributes |
| `setup` | Configures the server with `event-spec admin`, publishes the [example plan](https://github.com/dejanradmanovic/event-spec-example-schemas), and writes the API keys |

## Running it

Locally, with Docker:

```bash
docker compose up -d --wait     # returns once the server is configured and the plan is published
python3 tests/smoke.py          # optional: checks every service end to end
docker compose down             # stops everything; the next `up` starts from scratch
```

The server's database lives inside its container, so each `up` after a `down` starts fresh.
Setup can configure a server only once. If `up` fails with "The registry already has API keys",
run `docker compose down` first.

In GitHub Actions, from an example repository:

```yaml
steps:
  - uses: actions/checkout@v7
  - uses: dejanradmanovic/event-spec-example-infra@main
    id: infra
  - run: ./run-tests.sh   # the variables below are set for the rest of the job
```

The action takes:
- `event-spec-version`: a release such as `0.10.0`, or `latest`.
- `schemas-ref`: a tag or branch of the example plan to publish.
- `publish-schemas`: `false` starts the server with no specs, for a job that publishes its
  own (locally, `PUBLISH_SCHEMAS=false`).

Empty inputs use the versions `compose.yaml` pins. The URLs and keys are also step outputs (`steps.infra.outputs.publisher-key`).

### Versions

`compose.yaml` pins the event-spec images (`EVENT_SPEC_TAG`, default the latest release this
repository was tested with) and the example plan (`SCHEMAS_REF`, default `v1.0.0`). To run
against the latest release:

```bash
EVENT_SPEC_TAG=latest docker compose up -d --wait
```

This repository's CI runs the smoke test against both the pinned release and `latest`, on
every push and daily.

## Ports and URLs

| Service | Host URL | URL inside the compose network |
|---|---|---|
| Registry server and relay | `http://localhost:8080` | `http://registry:8080` |
| Admin UI | `http://localhost:8080/ui/` | |
| Capture endpoint | `http://localhost:9000` | `http://capture:9000` |
| OTLP/gRPC | `localhost:4317` | `otel-collector:4317` |
| OTLP/HTTP | `http://localhost:4318` | `http://otel-collector:4318` |
| Collector health | `http://localhost:13133` | |
| Jaeger UI and query API | `http://localhost:16686` | `http://jaeger:16686` |

Each host port can be changed with an environment variable: `REGISTRY_PORT`, `CAPTURE_PORT`,
`OTLP_GRPC_PORT`, `OTLP_HTTP_PORT`, `COLLECTOR_HEALTH_PORT`, `JAEGER_PORT`.

## Credentials

The server creates API keys at random, so setup writes them to `.state/credentials.env`
(`$STATE_DIR/credentials.env` when `STATE_DIR` is set). In GitHub Actions they are exported
to the job's environment and masked in the log.

| Variable | What it is |
|---|---|
| `EVENT_SPEC_REGISTRY_URL` | The registry server |
| `EVENT_SPEC_RELAY_URL` | The relay (the same server) |
| `EVENT_SPEC_ADMIN_KEY` | Admin key: manages keys, apps, destinations, webhooks and config |
| `EVENT_SPEC_PUBLISHER_KEY` | Publisher key: publishes specs and sends relay events |
| `EVENT_SPEC_VIEWER_KEY` | Viewer key: reads specs and sends relay events |
| `CAPTURE_URL` | The capture endpoint |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | The collector's OTLP/HTTP endpoint, the standard variable the OpenTelemetry SDKs read |
| `JAEGER_URL` | Jaeger |
| `OTEL_FILES_DIR` | Where the collector writes `traces.jsonl` and `logs.jsonl` |

The relay's Amplitude destination uses the key `example-amplitude-key`, so tests can check
that the relay sends it.

## Connecting an example

**Pull specs from the server.** A workspace in server registry mode:

```yaml title="event-spec.yaml"
version: 1
workspace: example-shop
registry:
  mode: server
  url: http://localhost:8080
  api_key: "${EVENT_SPEC_VIEWER_KEY}"
```

**Send events through the relay.** The example plan's `relay` destination (provider
`event-spec`) reads `EVENT_SPEC_RELAY_URL` and `EVENT_SPEC_RELAY_API_KEY`. Set the second
to `EVENT_SPEC_PUBLISHER_KEY`. Setup registers one app per example source (`go-api`,
`web-app`, `kotlin-server`, `ios-app`, `python-api`), each routed to the `capture-amplitude`
destination. A relay event names its source and its spec's `event_name`:

```bash
curl -X POST "$EVENT_SPEC_RELAY_URL/v1/track" \
  -H "Authorization: Bearer $EVENT_SPEC_PUBLISHER_KEY" -H 'Content-Type: application/json' \
  -d '{"source": "web-app", "event_name": "Product Added To Cart",
       "properties": {"product_id": "SKU-1", "quantity": 1, "price": 9.5},
       "context": {"user_id": "u-1"}}'
```

The relay then posts the event to `http://capture:9000/amplitude/batch`, the path of
Amplitude's batch API under the capture endpoint.

**Point an Amplitude provider at the capture endpoint.** To check what an SDK's own
Amplitude provider sends, set its endpoint to `$CAPTURE_URL/amplitude/batch` (or use reverse
proxy mode with `$CAPTURE_URL/amplitude`).

**Export spans and logs.** Point the OpenTelemetry SDK at `OTEL_EXPORTER_OTLP_ENDPOINT`.
Query a trace with `GET $JAEGER_URL/api/traces/<trace-id>`, or a service's traces with
`GET $JAEGER_URL/api/traces?service=<name>`. The same spans and logs are appended to
`$OTEL_FILES_DIR/traces.jsonl` and `logs.jsonl`.

## The capture endpoint

Every path outside `/_capture/` is recorded and answered with `200` and `{"code": 200}`,
which is what Amplitude's batch API returns.

| Request | What it does |
|---|---|
| `GET /_capture/requests` | Recorded requests, oldest first: method, path, query, headers (lower case), body (parsed JSON when it is JSON), and the fault it got. `?path=/amplitude` keeps those under a path |
| `DELETE /_capture/requests` | Forgets every recorded request |
| `POST /_capture/faults` | Queues a fault, see below |
| `GET /_capture/faults` / `DELETE /_capture/faults` | Lists or drops the queued faults |
| `GET /_capture/health` | `{"ok": true}` |

A fault makes the next requests under a path fail:

```bash
# The next two requests to Amplitude get 503, then one gets 429 with Retry-After: 1.
curl -X POST "$CAPTURE_URL/_capture/faults" -d '{"path": "/amplitude", "status": 503, "count": 2}'
curl -X POST "$CAPTURE_URL/_capture/faults" -d '{"path": "/amplitude", "status": 429, "count": 1, "retry_after": 1}'

# The next request waits 31 seconds before it gets 500: just past the relay's 30-second timeout.
curl -X POST "$CAPTURE_URL/_capture/faults" -d '{"path": "/amplitude", "status": 500, "count": 1, "delay_ms": 31000}'
```

The relay's Amplitude requests time out after 30 seconds, and a destination's config can't
change that, so a delay of 31 seconds (`"delay_ms": 31000`) makes one relay request time out.
The relay then retries it. An SDK's own provider may use a different timeout: check its
provider docs before choosing a delay.

Faults apply in the order they were queued, and a faulted request is still recorded.
Webhooks are delivered to `$CAPTURE_URL/webhooks`, one per published spec.

## What setup configures

Setup runs every `event-spec admin` subcommand once, so a release that breaks one of them
fails here:

| Subcommand | What setup does |
|---|---|
| `status` | Checks the server is up |
| `config` | Sets `hooks_enabled true`, then prints the config |
| `keys` | Creates the publisher and viewer keys, creates a third key and revokes it, lists the keys |
| `destinations` | Creates `capture-amplitude` and `noop`, updates `capture-amplitude`, gets it, creates and deletes a third, lists them |
| `apps` | Creates one app per example source, updates two, gets one, creates and deletes a sixth, lists them |
| `webhooks` | Adds the capture endpoint's webhook, adds and removes a second, lists them |
| `audit` | Prints the latest entries, after the plan is published |

`event-spec publish` then publishes every spec version in the example plan.
