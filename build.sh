#!/usr/bin/env bash
# ============================================================
#  构建并启动控制台镜像
#
#  默认流程：
#    1. 用当前日期时间生成 IMAGE_TAG，构建 proxy-console:latest
#       （同时额外打一个 proxy-console:YYYYMMDD-HHMMSS 日期标签）
#    2. 停止并移除之前已启动的旧容器（如果有）
#    3. 用刚构建的镜像启动新容器
#
#  可选参数（可同时使用，执行顺序：构建/启动 → 清理 → 打包）：
#    -c, --clean          删除历史版本生成的 proxy-console 标签
#                         （保留 latest、本次日期标签和运行中容器所用的镜像）
#    -p, --pack [架构]    运行 ./pack-windows.sh 生成 Windows 发行包
#                         架构可写 amd64（默认）/ x64 / x86_64 / arm64
#    -h, --help           显示帮助
#
#  示例：
#    ./build.sh                   # 只构建并启动
#    ./build.sh --clean           # 构建启动后再删掉旧的日期标签镜像
#    ./build.sh --pack            # 构建启动后再打 Windows x64 包
#    ./build.sh --pack arm64      # 打 Windows on ARM 包
#    ./build.sh -c -p             # 清理和打包都做
#
#  旧镜像会保留自己的日期标签，不会变成 <none>。
#  也可以自己指定标签：
#    IMAGE_TAG=2026-12-12-fix1 ./build.sh
# ============================================================
set -euo pipefail
cd "$(dirname "$0")"

CLEAN_IMAGES=0
PACK=0
PACK_ARCH="${PACK_ARCH:-amd64}"

usage() {
  cat <<'USAGE'
用法: ./build.sh [选项]

  -c, --clean          删除历史版本生成的镜像标签
                       （保留 proxy-console:latest、本次日期标签和运行中容器所用的镜像）
  -p, --pack [架构]    运行 ./pack-windows.sh 生成 Windows 发行包
                       架构：amd64（默认，也可写 x64 / x86_64）或 arm64
  -h, --help           显示本帮助

不带任何选项时只做：构建镜像 → 停旧容器 → 启动新容器。
带选项时，会在启动新容器之后按 --clean、--pack 的顺序继续执行。
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -c|--clean)
      CLEAN_IMAGES=1
      shift
      ;;
    -p|--pack)
      PACK=1
      shift
      if [[ $# -gt 0 ]]; then
        case "$1" in
          amd64|x64|x86_64|arm64) PACK_ARCH="$1"; shift ;;
        esac
      fi
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数：$1" >&2
      echo >&2
      usage >&2
      exit 1
      ;;
  esac
done

# 原生 LaunchAgent 与 Docker 共用同一 data 目录和监听端口，不能同时启用。
if [[ "$(uname -s)" == "Darwin" && "$(uname -m)" == "arm64" && -f native_macos.py && -d runtime/macos-native ]]; then
  python3 -B native_macos.py _check-docker-build
fi

IMAGE_TAG="${IMAGE_TAG:-$(date +%Y%m%d-%H%M%S)}"
export IMAGE_TAG

TOTAL=$((3 + CLEAN_IMAGES + PACK))
STEP=0
step() { STEP=$((STEP + 1)); echo "==> ${STEP}/${TOTAL} $*"; }

step "构建镜像 proxy-console:latest（日期标签：${IMAGE_TAG}）"
docker compose build

# docker compose down 会停止并移除当前 compose 项目里的旧容器；
# 如果还存在同名但不在当前项目里的容器（例如旧 compose 项目或手动启动的），
# 再按固定容器名兜底停止并删除，避免 up 时端口/名称冲突。
step "停止并移除旧容器"
docker compose down --remove-orphans || true
if docker container inspect proxy-console >/dev/null 2>&1; then
  docker stop proxy-console >/dev/null 2>&1 || true
  docker rm -f proxy-console >/dev/null 2>&1 || true
fi

step "启动新容器"
docker compose up -d --no-build

if [[ "$CLEAN_IMAGES" == "1" ]]; then
  # 历史标签可能和 latest/本次标签指向同一个 IMAGE ID（例如构建缓存命中，或旧标签
  # 曾被重新打到同一镜像上）。因此必须按“标签”删除，不能按 IMAGE ID 判断，否则旧标签
  # 会因为 ID 相同而被误保留。
  step "删除历史版本标签（保留 latest 与 ${IMAGE_TAG}）"

  keep_tags=$'\n'"proxy-console:latest"$'\n'"proxy-console:${IMAGE_TAG}"$'\n'
  keep_ids=""
  for ref in proxy-console:latest "proxy-console:${IMAGE_TAG}"; do
    id="$(docker images --format '{{.ID}}' "$ref" 2>/dev/null || true)"
    [[ -n "$id" ]] && keep_ids+=$'\n'"$id"
  done

  # 正常情况下容器就是用 latest 启动的；如果容器仍在用别的旧镜像，至少保留它的标签，
  # 避免正在使用的镜像变成 <none>。若该镜像 ID 已被 latest/本次标签覆盖，则不额外保留。
  container_id=""
  cid="$(docker container inspect proxy-console --format '{{.Image}}' 2>/dev/null || true)"
  if [[ -n "$cid" ]]; then
    cid="${cid#sha256:}"
    cid="${cid:0:12}"
    if [[ $'\n'"$keep_ids"$'\n' != *$'\n'"$cid"$'\n'* ]]; then
      container_id="$cid"
    fi
  fi

  removed=0
  while read -r repo tag id; do
    [[ -n "$id" ]] || continue
    ref="${repo}:${tag}"
    if [[ $keep_tags == *$'\n'"$ref"$'\n'* ]] \
       || { [[ -n "$container_id" ]] && [[ "$id" == "$container_id" ]]; }; then
      echo "    保留 ${ref} (${id})"
      continue
    fi
    echo "    删除 ${ref} (${id})"
    if docker rmi "$ref" >/dev/null 2>&1; then
      removed=$((removed + 1))
    else
      echo "    [warn] 删除失败（镜像可能仍被其他容器占用）：${ref}" >&2
    fi
  done < <(docker images --format '{{.Repository}} {{.Tag}} {{.ID}}' proxy-console 2>/dev/null || true)

  echo "    已删除 ${removed} 个历史标签；如需回收未使用层可再执行 docker image prune"
fi

if [[ "$PACK" == "1" ]]; then
  step "生成 Windows 发行包（./pack-windows.sh ${PACK_ARCH}）"
  ./pack-windows.sh "$PACK_ARCH"
fi

echo
echo "==> 容器状态："
docker compose ps
echo
echo "==> 当前 proxy-console 镜像（latest 与日期标签通常指向同一个 IMAGE ID，只占一份空间）："
docker images proxy-console \
  --format 'table {{.Repository}}\t{{.Tag}}\t{{.ID}}\t{{.CreatedAt}}\t{{.Size}}' || true
