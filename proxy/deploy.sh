#!/usr/bin/env bash
# 部署 radio_proxy.py 到远端主机（systemd）
# 用法: ./deploy.sh root@192.168.1.7 [端口] [对外地址]
set -euo pipefail
HOST="${1:-root@192.168.1.7}"
PORT="${2:-18080}"
PUBLIC="${3:-http://${HOST#*@}:${PORT}}"
DIR=/opt/radio-proxy
HERE="$(cd "$(dirname "$0")" && pwd)"

ssh "$HOST" "mkdir -p $DIR"
scp "$HERE/radio_proxy.py" "$HERE/ui.html" "$HERE/../radiotk.py" "$HOST:$DIR/"
scp "$HERE/../data/stations.json" "$HOST:$DIR/stations.json"
scp "$HERE/radio-proxy.service" "$HOST:/etc/systemd/system/radio-proxy.service"
ssh "$HOST" "sed -i 's|RADIO_PROXY_PORT=.*|RADIO_PROXY_PORT=$PORT|; s|RADIO_PROXY_PUBLIC=.*|RADIO_PROXY_PUBLIC=$PUBLIC|' /etc/systemd/system/radio-proxy.service && systemctl daemon-reload && systemctl restart radio-proxy && systemctl --no-pager --lines=3 status radio-proxy"
