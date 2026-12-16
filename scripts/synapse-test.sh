#!/bin/sh
# Start a throwaway local Synapse homeserver for integration tests (no federation).
# Usage: scripts/synapse-test.sh DIR   -> prints the env vars for pytest
set -eu
DIR=${1:-/tmp/dotsbridge-synapse}
PORT=${SYNAPSE_PORT:-8008}
mkdir -p "$DIR"
if [ ! -f "$DIR/homeserver.yaml" ]; then
  python3 -m synapse.app.homeserver --server-name localhost --config-path "$DIR/homeserver.yaml" \
    --data-directory "$DIR" --generate-config --report-stats=no >/dev/null
  SECRET=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
  sed -i "/^registration_shared_secret/d" "$DIR/homeserver.yaml"
  echo >> "$DIR/homeserver.yaml"
  cat >> "$DIR/homeserver.yaml" <<YAML
registration_shared_secret: "$SECRET"
enable_registration: false
federation_domain_whitelist: []
suppress_key_server_warning: true
rc_message: {per_second: 1000, burst_count: 1000}
rc_registration: {per_second: 1000, burst_count: 1000}
rc_login: {address: {per_second: 1000, burst_count: 1000}, account: {per_second: 1000, burst_count: 1000}}
rc_joins: {local: {per_second: 1000, burst_count: 1000}}
rc_invites: {per_room: {per_second: 1000, burst_count: 1000}, per_user: {per_second: 1000, burst_count: 1000}}
YAML
  sed -i -e "s/port: 8008/port: $PORT/" -e "/^    - ::1$/d" "$DIR/homeserver.yaml"
fi
cd "$DIR"
python3 -m synapse.app.homeserver --config-path "$DIR/homeserver.yaml" > "$DIR/synapse.out" 2>&1 &
echo $! > "$DIR/synapse.pid"
for i in $(seq 1 60); do
  if python3 -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:$PORT/_matrix/client/versions', timeout=1)" 2>/dev/null; then
    echo "export DOTSBRIDGE_SYNAPSE_URL=http://127.0.0.1:$PORT"
    echo "export DOTSBRIDGE_SYNAPSE_SECRET=$(sed -n 's/^registration_shared_secret: "\(.*\)"/\1/p' "$DIR/homeserver.yaml" | tail -1)"
    exit 0
  fi
  sleep 1
done
echo "synapse did not start; see $DIR/synapse.out" >&2
exit 1
