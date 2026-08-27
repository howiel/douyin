#!/bin/bash
# 启动/停止 Worker 后台进程
# 用法: ./start_worker.sh [start|stop|status|restart]

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="$SCRIPT_DIR/worker.pid"
LOG_FILE="$SCRIPT_DIR/worker.log"

case "${1:-start}" in
  start)
    if [ -f "$PID_FILE" ] && kill -0 "$(cat $PID_FILE)" 2>/dev/null; then
      echo "Worker 已在运行 (PID: $(cat $PID_FILE))"
      exit 0
    fi
    cd "$SCRIPT_DIR"
    nohup ./venv/bin/python3 worker.py > "$LOG_FILE" 2>&1 &
    echo $! > "$PID_FILE"
    echo "Worker 已启动 (PID: $(cat $PID_FILE))"
    echo "日志: tail -f $LOG_FILE"
    ;;
  stop)
    if [ -f "$PID_FILE" ]; then
      kill "$(cat $PID_FILE)" 2>/dev/null
      rm -f "$PID_FILE"
      echo "Worker 已停止"
    else
      echo "Worker 未运行"
    fi
    ;;
  status)
    if [ -f "$PID_FILE" ] && kill -0 "$(cat $PID_FILE)" 2>/dev/null; then
      echo "Worker 运行中 (PID: $(cat $PID_FILE))"
      echo "最近日志:"
      tail -5 "$LOG_FILE" 2>/dev/null
    else
      echo "Worker 未运行"
    fi
    ;;
  restart)
    "$0" stop
    sleep 1
    "$0" start
    ;;
  *)
    echo "用法: $0 [start|stop|status|restart]"
    exit 1
    ;;
esac
