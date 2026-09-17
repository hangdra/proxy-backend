FROM python:3.11-slim

WORKDIR /app
COPY main.py index.html ./

# 内置官方 hysteria 客户端二进制（Hysteria v1，最后一个 v1 tag），用于 hysteria 出站节点
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
 && case "${TARGETARCH:-amd64}" in \
      arm64) A=arm64 ;; \
      arm)   A=arm ;; \
      386)   A=386 ;; \
      *)     A=amd64 ;; \
    esac \
 && curl -fL -o /usr/local/bin/hysteria \
      "https://github.com/apernet/hysteria/releases/download/v1.3.5/hysteria-linux-${A}" \
 && chmod +x /usr/local/bin/hysteria \
 && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

ENV DATA_DIR=/data \
    PYTHONUNBUFFERED=1
RUN mkdir -p /data

EXPOSE 1080 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python -c "import socket;socket.create_connection(('127.0.0.1',8080),2)" || exit 1

CMD ["python", "main.py"]