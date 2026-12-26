#!/usr/bin/env bash
# ============================================================
#  生成 Windows 免安装发行包（在 macOS / Linux 上执行，不需要 Docker）
#
#    ./pack-windows.sh            # Windows x64（默认，产物后缀 x86_x64）
#    ./pack-windows.sh arm64      # Windows on ARM
#
#  可用环境变量：
#    GITHUB_MIRROR          GitHub 下载镜像，默认 https://ghfast.top/
#    HYSTERIA_VERSION       默认 1.3.5
#    SINGBOX_VERSION        默认 1.14.4
#    PYTHON_EMBED_VERSION   默认 3.12.7
#    INCLUDE_DATA=1         把本机 data/config.json 一起打进包里
#                           （含明文节点/控制台密码，默认不打）
# ============================================================
set -euo pipefail
cd "$(dirname "$0")"

# 入参用习惯写法（amd64/x64/x86_64），产物后缀统一成更好懂的 x86_x64；
# 上游 release 资产名仍然是 amd64，所以两者分开保留。
case "${1:-amd64}" in
  amd64|x64|x86_64)  UP_ARCH=amd64; ARCH=x86_x64 ;;
  arm64)             UP_ARCH=arm64; ARCH=arm64   ;;
  *) echo "用法: $0 [amd64|arm64]（amd64 也可写作 x64/x86_64）" >&2; exit 1 ;;
esac

MIRROR="${GITHUB_MIRROR:-https://ghfast.top/}"
HY_VER="${HYSTERIA_VERSION:-1.3.5}"
SB_VER="${SINGBOX_VERSION:-1.14.4}"
PY_VER="${PYTHON_EMBED_VERSION:-3.12.7}"

PREFIX="ProxyConsole-Windows-${ARCH}"
OUT="dist/${PREFIX}"
CACHE="dist/.cache/${UP_ARCH}"
mkdir -p "$CACHE"

HY_URL="https://github.com/apernet/hysteria/releases/download/v${HY_VER}/hysteria-windows-${UP_ARCH}.exe"
SB_URL="https://github.com/SagerNet/sing-box/releases/download/v${SB_VER}/sing-box-${SB_VER}-windows-${UP_ARCH}.zip"
PY_URL="https://www.python.org/ftp/python/${PY_VER}/python-${PY_VER}-embed-${UP_ARCH}.zip"
PY_MIRROR_URL="https://registry.npmmirror.com/-/binary/python/${PY_VER}/python-${PY_VER}-embed-${UP_ARCH}.zip"

log() { printf '\n==> %s\n' "$*"; }

download() {  # download <dest> <url> [备用 url...]
  local dest="$1"; shift
  if [[ -s "$dest" ]]; then
    log "复用缓存 $(basename "$dest")"
    return 0
  fi
  local url
  for url in "$@"; do
    log "下载 $url"
    if curl -fL --retry 2 --retry-delay 2 --connect-timeout 20 --max-time 3600 \
         -o "$dest.part" "$url"; then
      mv "$dest.part" "$dest"
      return 0
    fi
    rm -f "$dest.part"
  done
  echo "下载失败：$*" >&2
  return 1
}

log "开始生成 ${PREFIX}（hysteria v${HY_VER} / sing-box v${SB_VER} / Python ${PY_VER}）"

download "$CACHE/hysteria.exe" "${MIRROR}${HY_URL}" "$HY_URL"
download "$CACHE/sing-box.zip" "${MIRROR}${SB_URL}" "$SB_URL"
download "$CACHE/python-embed.zip" "$PY_URL" "$PY_MIRROR_URL"

log "校验下载内容"
[[ "$(head -c 2 "$CACHE/hysteria.exe")" == "MZ" ]] \
  || { echo "hysteria.exe 不是有效的 Windows 可执行文件" >&2; exit 1; }
unzip -tq "$CACHE/sing-box.zip" >/dev/null || { echo "sing-box 压缩包损坏" >&2; exit 1; }
unzip -tq "$CACHE/python-embed.zip" >/dev/null || { echo "Python 运行时压缩包损坏" >&2; exit 1; }

log "组装目录 $OUT"
rm -rf "$OUT"
mkdir -p "$OUT/bin" "$OUT/data" "$OUT/runtime"
cp main.py index.html singbox_support.py routing_support.py runtime_state.py rule_traffic.py managed_clients.py node_formats.py health_probe.py start.bat stop.bat README-Windows.md THIRD-PARTY.md "$OUT/"
cp licenses/hysteria-LICENSE.md "$OUT/bin/LICENSE-hysteria.md"
cp licenses/jsqr-LICENSE.txt "$OUT/bin/LICENSE-jsQR.txt"

# 可选：把当前节点的配置一起打进包里（默认不打，避免明文凭据随意外发）
if [[ "${INCLUDE_DATA:-0}" == "1" ]]; then
  if [[ -f data/config.json ]]; then
    cp data/config.json "$OUT/data/config.json"
    log "已附加本机 data/config.json（含明文节点 / 控制台密码，注意分发范围）"
  else
    echo "[warn] INCLUDE_DATA=1，但 data/config.json 不存在，已跳过" >&2
  fi
fi

# cmd 对 LF 结尾的 .bat 处理 goto/标签并不可靠，统一转成 CRLF
python3 - "$OUT/start.bat" "$OUT/stop.bat" <<'PY'
import sys

for path in sys.argv[1:]:
    data = open(path, "rb").read().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    open(path, "wb").write(data)
PY

# sing-box 的 exe 依赖同目录的 libcronet.dll，整个压缩包内容一起放到 bin\
rm -rf "$OUT/.sb"
mkdir -p "$OUT/.sb"
unzip -q "$CACHE/sing-box.zip" -d "$OUT/.sb"
SB_EXE="$(find "$OUT/.sb" -type f -name 'sing-box.exe' -print -quit)"
[[ -n "$SB_EXE" ]] || { echo "sing-box 压缩包里没有 sing-box.exe" >&2; exit 1; }
cp "$(dirname "$SB_EXE")"/* "$OUT/bin/"
rm -rf "$OUT/.sb"

cp "$CACHE/hysteria.exe" "$OUT/bin/hysteria.exe"

unzip -q "$CACHE/python-embed.zip" -d "$OUT/runtime"
cp licenses/python-LICENSE.txt "$OUT/runtime/LICENSE.txt"
PTH="$(find "$OUT/runtime" -maxdepth 1 -name 'python*._pth' -print -quit)"
[[ -n "$PTH" ]] || { echo "Python embed 包里没有 ._pth 文件" >&2; exit 1; }
# embeddable Python 的 ._pth 是隔离模式，必须显式把程序目录加进 sys.path，
# 否则 main.py 里 import singbox_support 会失败。
if ! grep -qx '\.\.' "$PTH"; then
  printf '\n..\n' >> "$PTH"
fi

log "打包 zip"
# macOS 的 zip 会把文件扩展属性写成 __MACOSX 垃圾条目
if command -v xattr >/dev/null 2>&1; then
  xattr -cr "$OUT" 2>/dev/null || true
fi
( cd dist && rm -f "${PREFIX}.zip" && zip -qr -X "${PREFIX}.zip" "${PREFIX}" )
if command -v sha256sum >/dev/null 2>&1; then
  ( cd dist && sha256sum "${PREFIX}.zip" > "${PREFIX}.zip.sha256" )
else
  ( cd dist && shasum -a 256 "${PREFIX}.zip" > "${PREFIX}.zip.sha256" )
fi

log "完成"
du -sh "$OUT" "dist/${PREFIX}.zip" 2>/dev/null || true
echo "输出：dist/${PREFIX}.zip"
echo "校验：dist/${PREFIX}.zip.sha256"
