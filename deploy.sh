#!/bin/bash
# 部署脚本 - 在目标服务器上运行

set -e

echo "=== Douyin Transcribe Service 部署 ==="

# 1. 安装系统依赖
echo "[1/3] 安装系统依赖..."
if command -v apt-get &> /dev/null; then
    sudo apt-get update && sudo apt-get install -y ffmpeg
elif command -v yum &> /dev/null; then
    sudo yum install -y epel-release && sudo yum install -y ffmpeg
fi

# 2. 安装 Python 依赖
echo "[2/3] 安装 Python 依赖..."
pip3 install -r requirements.txt

# 3. 预下载 whisper 模型
echo "[3/3] 预下载 Whisper 模型..."
python3 -c "
import ssl
ssl._create_default_https_context = ssl._create_unverified_context
import whisper
whisper.load_model('base')
"

echo ""
echo "=== 部署完成 ==="
echo ""
echo "启动服务:"
echo "  uvicorn main:app --host 0.0.0.0 --port 8000"
echo ""
echo "或用 Docker:"
echo "  docker compose up -d"
echo ""
echo "测试 API:"
echo "  curl -X POST http://localhost:8000/transcribe \\
    -H 'Content-Type: application/json' \\
    -d '{"url": "https://www.douyin.com/video/xxxxx", "model": "base"}'
