#!/usr/bin/env bash
# Offline private LLM configuration; no credentials or metadata in argv.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec python3 "$ROOT_DIR/scripts/configure-llm-cloud.py" "$@"
