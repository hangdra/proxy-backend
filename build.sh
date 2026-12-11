#!/usr/bin/env bash
# ============================================================
#  构建并启动控制台镜像
#
#  与直接 docker compose up -d --build 的区别：
#  这里先用当前日期时间生成 IMAGE_TAG，再交给 docker compose。
#  每次构建都会得到 proxy-console:YYYYMMDD-HHMMSS 这样的日期标签，
#  旧镜像保留自己的日期标签，不会变成 <none>；服务本身仍使用 latest。
#
#  也可以自己指定标签：
#    IMAGE_TAG=2026-12-12-fix1 ./build.sh
# ============================================================
set -euo pipefail
cd "$(dirname "$0")"

IMAGE_TAG="${IMAGE_TAG:-$(date +%Y%m%d-%H%M%S)}"
export IMAGE_TAG

echo "==> 构建并启动 proxy-console:latest（日期标签：${IMAGE_TAG}）"
docker compose up -d --build

echo
echo "==> 当前 proxy-console 镜像："
docker images proxy-console \
  --format 'table {{.Repository}}\t{{.Tag}}\t{{.CreatedAt}}\t{{.Size}}' || true
