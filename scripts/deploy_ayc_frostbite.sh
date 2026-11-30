#!/usr/bin/env bash
set -euo pipefail

# Export and deploy generic (boat-agnostic) AYC Frostbite Series 1 briefings to Cloudflare Pages.
# Stable production URL: https://ayc-frostbite-1.pages.dev
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

exec .venv/bin/python src/export_boat_site.py \
  --shared \
  --regatta-id "50577" \
  --project-name "ayc-frostbite-1" \
  --branch "main" \
  --site-title "AYC Frostbite Series 1 — Regatta Briefings" \
  --deploy \
  "$@"
