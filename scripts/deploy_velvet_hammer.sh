#!/usr/bin/env bash
set -euo pipefail

# Export and deploy Velvet Hammer's isolated static briefings to Cloudflare Pages.
# Stable production URL: https://velvet-hammer-briefings.pages.dev
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

exec .venv/bin/python src/export_boat_site.py \
  --boat-name "Velvet Hammer" \
  --deploy \
  "$@"
