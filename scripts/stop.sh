#!/usr/bin/env bash
# sprite 平台停止（命令行入口）
# 用法：./scripts/stop.sh qq      停QQ适配器（不动 NapCat，同桌面平台页语义）
#       ./scripts/stop.sh bili    停B站扫描
#       ./scripts/stop.sh all     两侧都停
#       ./scripts/stop.sh napcat  额外停掉 NapCat 本体（screen会话 + 残留QQ进程）
# 停止经 PlatformManager：pidfd + SIGINT，身份校验不过则拒绝结束进程，绝不 kill -9 适配器。
set -e
cd "$(dirname "$0")/.."
PY=.venv/bin/python
NAPCAT_DIR="${NAPCAT_DIR:-/root/Napcat}"

stop_napcat() {
  NAPCAT_SCREENS=$(sudo screen -ls 2>/dev/null | grep -oE "[0-9]+\.napcat")
  if [ -n "$NAPCAT_SCREENS" ]; then
    for s in $NAPCAT_SCREENS; do sudo screen -S "$s" -X quit 2>/dev/null && echo "[NapCat] 已停止会话 $s"; done
  else
    echo "[NapCat] 无screen会话"
  fi
  QQBIN="$NAPCAT_DIR/opt/QQ"/qq
  if pgrep -f "$QQBIN" > /dev/null 2>&1; then
    sudo kill -9 $(pgrep -f "$QQBIN") 2>/dev/null && echo "[NapCat] 已清理残留QQ进程"
  fi
}

case "${1:-}" in
  qq)     $PY scripts/platform.py stop qq ;;
  bili)   $PY scripts/platform.py stop bilibili ;;
  all)    $PY scripts/platform.py stop qq || true; $PY scripts/platform.py stop bilibili || true ;;
  napcat) stop_napcat ;;
  *)      echo "用法: ./scripts/stop.sh qq | bili | all | napcat"; exit 1 ;;
esac
