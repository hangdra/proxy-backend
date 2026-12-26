FROM python:3.11-slim

WORKDIR /app
COPY main.py index.html singbox_support.py routing_support.py runtime_state.py rule_traffic.py managed_clients.py node_formats.py health_probe.py ./

# 内置官方 hysteria 客户端二进制（Hysteria v1.3.5，静态链接），用于 hysteria 出站节点。
# 该二进制为架构相关（当前仓库内为 linux/arm64）。如需其它架构，请从
#   https://github.com/apernet/hysteria/releases/download/v1.3.5/hysteria-linux-<arch>
# 下载对应版本并重命名为 ./hysteria-bin 后重新构建。
COPY hysteria-bin /usr/local/bin/hysteria
RUN chmod +x /usr/local/bin/hysteria

# 内置 sing-box（当前为 v1.14.4 linux/arm64），用于 VLESS / VMess / Hysteria2 /
# Trojan / Shadowsocks 等出站节点。其它架构请从 https://github.com/SagerNet/sing-box/releases
# 下载对应二进制并重命名为 ./singbox-bin。
COPY singbox-bin /usr/local/bin/sing-box
RUN chmod +x /usr/local/bin/sing-box

ENV DATA_DIR=/data \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai
RUN mkdir -p /data

EXPOSE 1080 1081 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python -c "import socket;socket.create_connection(('127.0.0.1',8080),2)" || exit 1

CMD ["python", "main.py"]
