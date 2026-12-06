#!/bin/bash
# Secondary Mac: dispatch only. Never enable xtrace or print credentials.
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export GH_TOKEN
GH_TOKEN="$(/usr/bin/security find-generic-password -a "$USER" -s marineradar-trends-actions -w)"
HEARTBEAT_URL="$(/usr/bin/security find-generic-password -a "$USER" -s marineradar-trends-heartbeat -w)"
MODE=fast
HOUR=$(TZ=America/Los_Angeles /bin/date +%H)
MINUTE=$(/bin/date +%M)
if (( 10#$HOUR % 2 == 0 && 10#$MINUTE < 15 )); then MODE=full; fi
gh workflow run trends-pipeline.yml --repo Lascade-Co/product-actions --ref main -f "mode=$MODE" -f dry_run=false >/dev/null
# Ping only after GitHub accepts the dispatch. Private monitor URL is read at runtime.
/usr/bin/curl --fail --silent --output /dev/null --max-time 20 "$HEARTBEAT_URL"
unset GH_TOKEN HEARTBEAT_URL
