#!/usr/bin/env bash
# sprite 平台启动（命令行入口）
# 用法：./scripts/start.sh qq            启动QQ适配器（自动先拉 NapCat 并等它就绪）
#       ./scripts/start.sh bili          启动B站单轮扫描（跑完自动退出；同桌面平台页语义）
#       ./scripts/start.sh bili --post   B站单轮真实发布（默认为 --dry-run 预演）
#       ./scripts/start.sh all           两侧都启动
# 启停语义与桌面工作台共用 PlatformManager（单实例、身份校验停止），不再各自实现一套。
set -e
cd "$(dirname "$0")/.."
NAPCAT_DIR="${NAPCAT_DIR:-/root/Napcat}"
BOT_QQ="${BOT_QQ:-}"
PY=.venv/bin/python

kill_napcat_strays() {
  for s in $(sudo screen -ls 2>/dev/null | grep -oE "[0-9]+\.napcat"); do
    sudo screen -S "$s" -X quit 2>/dev/null
  done
  QQBIN="$NAPCAT_DIR/opt/QQ"/qq
  sudo kill -9 $(pgrep -f "$QQBIN") 2>/dev/null
  sleep 1
}

ensure_napcat() {
  if sudo ss -tln | grep -q ":3001"; then echo "[NapCat] 已在运行"; return 0; fi
  kill_napcat_strays
  echo "[NapCat] 启动中（首次需等待自动登录）…"
  QARG=""; [ -n "$BOT_QQ" ] && QARG="-q $BOT_QQ"
  sudo screen -dmS napcat xvfb-run -a "$NAPCAT_DIR/opt/QQ/qq" --no-sandbox $QARG
  for _ in $(seq 1 40); do
    if sudo ss -tln | grep -q ":3001"; then echo "[NapCat] ✅ 就绪 (ws://127.0.0.1:3001)"; return 0; fi
    sleep 1
  done
  echo "[NapCat] ⚠️ 40秒内未就绪。可能小号掉线，开 WebUI 检查：http://localhost:6099/webui" >&2
  return 1
}

start_qq()   { ensure_napcat || exit 1; $PY scripts/platform.py start qq; }
start_bili() { $PY scripts/platform.py start bilibili "$@"; }

case "${1:-}" in
  qq)     start_qq ;;
  bili)   shift; start_bili "$@" ;;
  all)    start_qq; start_bili ;;
  *)      echo "用法: ./scripts/start.sh qq | bili [--post] | all"; exit 1 ;;
esac
