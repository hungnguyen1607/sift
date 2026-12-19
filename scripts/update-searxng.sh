#!/usr/bin/env bash
# Engine parsers in SearXNG break when sites change their pages; update often.
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose pull searxng
docker compose up -d searxng
docker compose exec -T searxng sh -c 'cat /usr/local/searxng/searx/version_frozen.py' | grep VERSION_STRING
echo "Tip: run weekly, e.g. crontab: 0 4 * * 1 $(pwd)/scripts/update-searxng.sh"
