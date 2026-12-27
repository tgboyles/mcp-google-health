#!/bin/sh
# Run the server on this computer for testing.
#   scripts/run_local.sh you@example.com
# Keys are new each time and sign-ins are kept in memory, so sign in again after a restart.
set -eu
cd "$(dirname "$0")/.."
client=.secrets/web-client.json
[ $# -eq 1 ] || { echo "Usage: $0 allowed-email" >&2; exit 2; }
[ -f "$client" ] || { echo "Missing $client. See docs/setup.md." >&2; exit 1; }
[ -x .venv/bin/mcp-google-health ] || { echo "Install first. See docs/setup.md." >&2; exit 1; }

read_client() {
    .venv/bin/python -c 'import json, sys; print(json.load(open(sys.argv[1]))["web"][sys.argv[2]])' "$client" "$1"
}
GOOGLE_CLIENT_ID=$(read_client client_id)
GOOGLE_CLIENT_SECRET=$(read_client client_secret)
SIGNING_KEY=$(openssl rand -hex 32)
ENCRYPTION_KEY=$(openssl rand -hex 32)
export GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET SIGNING_KEY ENCRYPTION_KEY
export ALLOWED_EMAILS="$1" PUBLIC_URL=http://localhost:8080 PORT=8080 TOKEN_STORE=memory
exec .venv/bin/mcp-google-health
