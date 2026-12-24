#!/bin/sh
# Configures the registry server through `event-spec admin`, publishes the example plan,
# and writes the credentials to $STATE_DIR/credentials.env. Runs in the event-spec CLI
# image. It reports healthy (the ready file) only when everything is configured, so
# `docker compose up --wait` returns once the stack is usable.
set -eu

: "${REGISTRY_URL:=http://registry:8080}"
: "${CAPTURE_URL:=http://capture:9000}"
: "${COLLECTOR_HEALTH_URL:=http://otel-collector:13133}"
: "${SCHEMAS_REPO:=dejanradmanovic/event-spec-example-schemas}"
: "${SCHEMAS_REF:=v1.0.0}"
: "${PUBLISH_SCHEMAS:=true}"
STATE=/state
rm -f "$STATE/ready" "$STATE/credentials.env"
mkdir -p "$STATE"

step() { printf '\n== %s\n' "$*"; }
wait_for() {
  i=0
  until wget -q -O /dev/null "$1"; do
    i=$((i + 1))
    [ "$i" -ge 60 ] && { echo "timed out waiting for $1" >&2; exit 1; }
    sleep 1
  done
}
# The value after "<label>:" in the CLI's output.
field() { sed -n "s/^$1: *//p" | head -n 1; }

step "Waiting for the OpenTelemetry collector"
wait_for "$COLLECTOR_HEALTH_URL"

step "Bootstrapping the first admin key"
# Only a server with no keys allows this, so setup runs once per registry container.
resp=$(wget -q -O - --header 'Content-Type: application/json' \
  --post-data '{"role":"admin","name":"bootstrap"}' "$REGISTRY_URL/v1/admin/keys") || {
  echo "The registry already has API keys, so setup can't bootstrap it again." >&2
  echo "Run 'docker compose down' and then 'docker compose up -d --wait' to start fresh." >&2
  exit 1
}
REGISTRY_API_KEY=$(printf '%s' "$resp" | sed -n 's/.*"key": *"\([^"]*\)".*/\1/p')
[ -n "$REGISTRY_API_KEY" ] || { echo "bootstrap returned no key: $resp" >&2; exit 1; }
export REGISTRY_API_KEY

mkdir -p /work/apps /work/destinations && cd /work
cat > event-spec.yaml <<YAML
version: 1
workspace: example-infra
registry:
  mode: server
  url: $REGISTRY_URL
  api_key: "\${REGISTRY_API_KEY}"
YAML

step "admin status"
event-spec admin status

step "admin config"
event-spec admin config set hooks_enabled true
event-spec admin config get

step "admin keys"
PUBLISHER_KEY=$(event-spec admin keys create --role publisher --name examples | field Key)
VIEWER_KEY=$(event-spec admin keys create --role viewer --name examples-viewer --expires 30d | field Key)
temp_id=$(event-spec admin keys create --role viewer --name revoked-by-setup | field ID)
event-spec admin keys revoke "$temp_id"
event-spec admin keys list

step "admin destinations"
# Amplitude, sent to the capture endpoint instead of api2.amplitude.com: Amplitude's path
# is kept under the proxy URL, so the batch API lands on /amplitude/batch.
cat > destinations/capture-amplitude.yaml <<YAML
name: capture-amplitude
provider: amplitude
config:
  api_key: "\${AMPLITUDE_API_KEY}"
  proxy_url: $CAPTURE_URL/amplitude
  batch_size: 10
  flush_interval: "1s"
YAML
cat > destinations/noop.yaml <<YAML
name: noop
provider: noop
YAML
cat > destinations/removed-by-setup.yaml <<YAML
name: removed-by-setup
provider: noop
YAML
for d in capture-amplitude noop removed-by-setup; do
  event-spec admin destinations create "destinations/$d.yaml"
done
sed -i 's/batch_size: 10/batch_size: 1/' destinations/capture-amplitude.yaml
event-spec admin destinations update destinations/capture-amplitude.yaml
event-spec admin destinations get capture-amplitude
event-spec admin destinations delete removed-by-setup --yes
event-spec admin destinations list

step "admin apps"
# One app per example project, named after the sources in the example plan.
for app in go-api:go web-app:typescript kotlin-server:kotlin ios-app:swift python-api:python; do
  name=${app%%:*}
  cat > "apps/$name.yaml" <<YAML
name: $name
platform: server
language: ${app#*:}
events:
  - "**"
destinations:
  - capture-amplitude
YAML
  event-spec admin apps create "apps/$name.yaml"
done
sed -i 's/^platform: server$/platform: web/' apps/web-app.yaml
sed -i 's/^platform: server$/platform: ios/' apps/ios-app.yaml
event-spec admin apps update apps/web-app.yaml
event-spec admin apps update apps/ios-app.yaml
event-spec admin apps get web-app
cat > apps/removed-by-setup.yaml <<YAML
name: removed-by-setup
platform: server
language: go
events:
  - "**"
YAML
event-spec admin apps create apps/removed-by-setup.yaml
event-spec admin apps delete removed-by-setup --yes
event-spec admin apps list

step "admin webhooks"
event-spec admin webhooks add "$CAPTURE_URL/webhooks"
event-spec admin webhooks add "$CAPTURE_URL/removed-by-setup"
event-spec admin webhooks list --format json > webhooks.json
temp_id=$(event-spec admin webhooks list | awk '/removed-by-setup/ { print $1 }')
event-spec admin webhooks remove "$temp_id"
event-spec admin webhooks list

if [ "$PUBLISH_SCHEMAS" = false ]; then
  step "Not publishing the example plan (PUBLISH_SCHEMAS=false): the server has no specs"
else
  step "Publishing the example plan ($SCHEMAS_REPO@$SCHEMAS_REF)"
  wget -q -O - "https://github.com/$SCHEMAS_REPO/archive/$SCHEMAS_REF.tar.gz" | tar -xz
  specs=$(find ./*/specs -name '*.yaml' | sort)
  # shellcheck disable=SC2086
  event-spec publish $specs
fi

step "admin audit"
event-spec admin audit --limit 20

cat > "$STATE/credentials.env" <<ENV
EVENT_SPEC_REGISTRY_URL=http://localhost:${REGISTRY_PORT:-8080}
EVENT_SPEC_RELAY_URL=http://localhost:${REGISTRY_PORT:-8080}
EVENT_SPEC_ADMIN_KEY=$REGISTRY_API_KEY
EVENT_SPEC_PUBLISHER_KEY=$PUBLISHER_KEY
EVENT_SPEC_VIEWER_KEY=$VIEWER_KEY
CAPTURE_URL=http://localhost:${CAPTURE_PORT:-9000}
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:${OTLP_HTTP_PORT:-4318}
JAEGER_URL=http://localhost:${JAEGER_PORT:-16686}
OTEL_FILES_DIR=${HOST_STATE_DIR:-./.state}/otel
ENV
touch "$STATE/ready"
step "Ready"
exec tail -f /dev/null
