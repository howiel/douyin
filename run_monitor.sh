#!/bin/bash
# Douyin Monitor Daemon
# 负责调度 local_monitor.py，实现定时运行和自动重启

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$SCRIPT_DIR"

echo "🚀 Douyin Monitor 守护进程启动..."
echo "📁 工作目录: $SCRIPT_DIR"
echo "⏱ 检查间隔: 15-20 分钟 (随机)"
echo "🌙 休息时间: 北京时间 00:00 - 08:00"
echo "-----------------------------------"

while true; do
    # 1. 检查北京时间
    BJ_HOUR=$(TZ='Asia/Shanghai' date +%-H)
    BJ_TIME=$(TZ='Asia/Shanghai' date +%H:%M)
    
    if [ "$BJ_HOUR" -ge 0 ] && [ "$BJ_HOUR" -lt 8 ]; then
        echo "🌙 北京时间 $BJ_TIME, 处于休息时间 (0-8 点)，跳过检查。"
        echo "💤 10 分钟后重试..."
        sleep 600
        continue
    fi

    # 2. 执行 Python 脚本
    echo ""
    echo "⏰ 北京时间 $BJ_TIME, 开始执行检查..."
    python3 local_monitor.py
    
    # 如果 Python 脚本意外退出（比如被 Ctrl+C 或报错），稍微等一下再重启
    # 正常退出是 0，如果是其他值说明可能出错了
    if [ $? -ne 0 ]; then
        echo "⚠️ 脚本异常退出，等待 60 秒后重试..."
        sleep 60
    fi

    # 3. 随机休眠 15-20 分钟
    # 15分钟=900秒, 20分钟=1200秒
    # RANDOM % 301 生成 0-300 的随机数
    SLEEP_TIME=$(( (RANDOM % 301) + 900 ))
    
    echo ""
    echo "💤 脚本运行完毕，即将休眠 $(( SLEEP_TIME / 60 )) 分钟..."
    sleep $SLEEP_TIME
done
