#!/bin/bash
# Mac 原生 Proxy Console 的日常管理入口；不操作其他项目进程。
set -euo pipefail
cd "$(dirname "$0")"
exec ./native-macos.sh restart "$@"
