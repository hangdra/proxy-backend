#!/bin/bash
# Project-local native macOS service; never modifies system proxy settings.
set -euo pipefail
cd "$(dirname "$0")"
exec python3 -B native_macos.py "$@"
