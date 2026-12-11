#!/usr/bin/env bash
# ============================================================
#  构建并启动控制台镜像
#
#  流程：
#    1. 用当前日期时间生成 IMAGE_TAG，构建 proxy-console:latest
#       （同时额外打一个 proxy-console:YYYYMMDD-HHMMSS 日期标签）
#    2. 停止并移除之前已启动的旧容器（如果有）
#    3. 用刚构建的镜像启动新容器
#
#  旧镜像会保留自己的日期标签，不会变成 <none>。
#  也可以自己指定标签：
#    IMAGE_TAG=2026-12-12-fix1 ./build.sh
# ============================================================
set -euo pipefail
cd "$(dirname "$0")"

IMAGE_TAG="${IMAGE_TAG:-$(date +%Y%m%d-%H%M%S)}"
export IMAGE_TAG

echo "==> 1/3 构建镜像 proxy-console:latest（日期标签：${IMAGE_TAG}）"
docker compose build

# docker compose down 会停止并移除当前 compose 项目里的旧容器；
# 如果还存在同名但不在当前项目里的容器（例如旧 compose 项目或手动启动的），
# 再按固定容器名兜底停止并删除，避免 up 时端口/名称冲突。
echo "==> 2/3 停止并移除旧容器"
docker compose down --remove-orphans || true
if docker container inspect proxy-console >/dev/null 2>&1; then
  docker stop proxy-console >/dev/null 2>&1 || true
  docker rm -f proxy-console >/dev/null 2>&1 || true
fi

echo "==> 3/3 启动新容器"
docker compose up -d --no-build

echo
echo "==> 容器状态："
docker compose ps
echo
echo "==> 当前 proxy-console 镜像（latest 与日期标签通常指向同一个 IMAGE ID，只占一份空间）："
docker images proxy-console \
  --format 'table {{.Repository}}\t{{.Tag}}\t{{.ID}}\t{{.CreatedAt}}\t{{.Size}}' || true
