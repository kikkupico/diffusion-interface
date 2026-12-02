#!/usr/bin/env bash
# Starts (or reuses) the Diffusion Interface server for the current workspace. See start_server.py --help.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
exec python3 "${SCRIPT_DIR}/start_server.py" "$@"
