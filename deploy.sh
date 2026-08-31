#!/bin/bash
# Douyin Transcribe Service — 一键完整部署脚本（Ubuntu/Debian）
# 用法:
#   1) 交互式:        sudo ./deploy.sh
#   2) 指定域名部署:  DOMAIN=c.ppchatapp.com sudo -E ./deploy.sh
#   3) 仅本机部署:    NO_NGINX=1 sudo -E ./deploy.sh
#
# 部署产物:
#   - /opt/douyin_service/           代码目录
#   - /opt/douyin_service/venv/      Python 虚拟环境
#   - /opt/douyin_service/.env       环境变量（含 DASHSCOPE_API_KEY 等）
#   - /opt/douyin_service/logs/      运行日志
#   - systemd: douyin-api + douyin-worker（开机自启）
#   - 可选: Nginx 反代 + Let's Encrypt HTTPS

set -euo pipefail

# ---------- 可配置参数（支持环境变量覆盖） ----------
INSTALL_DIR="${INSTALL_DIR:-/opt/douyin_service}"
RUN_USER="${RUN_USER:-$(id -un 2>/dev/null || echo root)}"
API_HOST="${API_HOST:-127.0.0.1}"       # 有 Nginx 反代时建议只监听本地
API_PORT="${API_PORT:-8000}"
DOMAIN="${DOMAIN:-}"                     # 留空则跳过 Nginx/HTTPS
NO_NGINX="${NO_NGINX:-0}"                # =1 强制跳过 Nginx/HTTPS
DASHSCOPE_API_KEY="${DASHSCOPE_API_KEY:-${ALIYUN_API_KEY:-${DEEPSEEK_API_KEY:-}}}"
# SMAX (g31.ssmax.net) 优先接口：只要 SMAX_API_KEY 非空就优先走；失败回退到 DashScope
SMAX_API_KEY="${SMAX_API_KEY:-}"
SMAX_URL="${SMAX_URL:-http://g31.ssmax.net:8317/v1/chat/completions}"
SMAX_MODEL="${SMAX_MODEL:-qwen3.8-flash}"
SMAX_REASONING_EFFORT="${SMAX_REASONING_EFFORT:-xhigh}"
SMAX_TIMEOUT="${SMAX_TIMEOUT:-90}"

# ---------- 颜色输出 ----------
if [ -t 1 ]; then
  RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'
else
  RED=''; GREEN=''; YELLOW=''; CYAN=''; NC=''
fi
info(){ printf "${CYAN}[INFO]${NC} %s\n" "$*"; }
ok(){   printf "${GREEN}[ OK ]${NC} %s\n" "$*"; }
warn(){ printf "${YELLOW}[WARN]${NC} %s\n" "$*"; }
err(){  printf "${RED}[FAIL]${NC} %s\n" "$*" >&2; }

# ---------- 必须 root ----------
if [ "$(id -u)" -ne 0 ]; then
  err "请用 sudo 运行: sudo $0"
  exit 1
fi

DISTRO="$(lsb_release -is 2>/dev/null || echo unknown)"
if [ "$DISTRO" != "Ubuntu" ] && [ "$DISTRO" != "Debian" ]; then
  warn "检测到系统: $DISTRO，仅在 Ubuntu/Debian 上经过完整验证"
fi

echo ""
echo "=============================================="
echo "  Douyin Transcribe Service 一键部署"
echo "=============================================="
echo "  安装目录   : $INSTALL_DIR"
echo "  运行用户   : $RUN_USER"
echo "  API 监听   : $API_HOST:$API_PORT"
echo "  域名(HTTPS): ${DOMAIN:-(未设置，跳过 Nginx/HTTPS)}"
echo "=============================================="
echo ""

# ------------------------------------------------------------------
# 1. 安装系统依赖
# ------------------------------------------------------------------
STEP=1
TOTAL=7
[ -n "$DOMAIN" ] && [ "$NO_NGINX" != "1" ] && TOTAL=8
info "[$STEP/$TOTAL] 安装系统依赖 (ffmpeg / python3-venv / git ${DOMAIN:+ / nginx / certbot})..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
PKGS=(
  python3-pip python3-venv python3-dev
  ffmpeg git curl ca-certificates
)
if [ -n "$DOMAIN" ] && [ "$NO_NGINX" != "1" ]; then
  PKGS+=(nginx certbot python3-certbot-nginx)
fi
apt-get install -y -qq "${PKGS[@]}" >/dev/null
ok "系统依赖安装完成"
python3 --version
ffmpeg -version 2>&1 | head -1
[ -n "$DOMAIN" ] && [ "$NO_NGINX" != "1" ] && { nginx -v 2>&1; certbot --version 2>&1; }

# ------------------------------------------------------------------
# 2. 创建目录、克隆代码（已有就跳过）
# ------------------------------------------------------------------
STEP=$((STEP+1))
info "[$STEP/$TOTAL] 准备代码目录..."
mkdir -p "$(dirname "$INSTALL_DIR")"
if [ -d "$INSTALL_DIR/.git" ]; then
  info "目录已存在 git 仓库，执行 git pull..."
  cd "$INSTALL_DIR"
  sudo -u "$RUN_USER" git pull --ff-only || warn "git pull 失败，使用本地版本继续"
else
  if [ -f "$(dirname "$0")/main.py" ]; then
    info "从当前脚本所在目录复制代码..."
    mkdir -p "$INSTALL_DIR"
    cp -a "$(dirname "$0")/." "$INSTALL_DIR"/
  else
    info "从 GitHub 克隆 howiel/douyin..."
    git clone --depth=1 https://github.com/howiel/douyin.git "$INSTALL_DIR"
  fi
fi
chown -R "$RUN_USER:$RUN_USER" "$INSTALL_DIR"
cd "$INSTALL_DIR"
ok "代码就绪: $INSTALL_DIR"
ls -la "$INSTALL_DIR"

# ------------------------------------------------------------------
# 3. 创建 venv + 安装 Python 依赖
# ------------------------------------------------------------------
STEP=$((STEP+1))
info "[$STEP/$TOTAL] 创建 venv 并安装 Python 依赖..."
if [ ! -d venv ]; then
  sudo -u "$RUN_USER" python3 -m venv venv
fi
sudo -u "$RUN_USER" bash -lc '
  source venv/bin/activate
  pip install --upgrade pip --quiet
  pip install -r requirements.txt --quiet
'
ok "Python 依赖安装完成"
sudo -u "$RUN_USER" bash -lc 'source venv/bin/activate && pip show fastapi uvicorn openai-whisper | grep -E "^(Name|Version):"'

# ------------------------------------------------------------------
# 4. 预下载 Whisper base 模型
# ------------------------------------------------------------------
STEP=$((STEP+1))
info "[$STEP/$TOTAL] 预下载 Whisper base 模型..."
sudo -u "$RUN_USER" bash -lc '
  source venv/bin/activate
  python3 - << "PY"
import ssl
ssl._create_default_https_context = ssl._create_unverified_context
import whisper
m = whisper.load_model("base")
print("Whisper base model OK:", m.dims.n_audio_state)
PY
'
ok "Whisper 模型下载完成"

# ------------------------------------------------------------------
# 5. 写 .env、启动脚本
# ------------------------------------------------------------------
STEP=$((STEP+1))
info "[$STEP/$TOTAL] 写入 .env 与启动脚本..."
sudo -u "$RUN_USER" mkdir -p logs
if [ ! -f .env ]; then
  sudo -u "$RUN_USER" tee .env >/dev/null << ENVEOF
# Douyin Transcribe Service 环境变量
# SMAX (g31.ssmax.net) 优先 LLM 接口（推荐）
# 填入后 worker 会先调 SMAX，失败再回退到下面的 DashScope
SMAX_API_KEY=${SMAX_API_KEY}
# SMAX_URL=${SMAX_URL}
# SMAX_MODEL=${SMAX_MODEL}
# SMAX_REASONING_EFFORT=${SMAX_REASONING_EFFORT}
# SMAX_TIMEOUT=${SMAX_TIMEOUT}
# 阿里云百炼 DashScope（兼容别名 ALIYUN_API_KEY / DEEPSEEK_API_KEY）
DASHSCOPE_API_KEY=${DASHSCOPE_API_KEY}
# 可选覆盖默认模型: qwen3.7-plus / qwen3.6-plus / kimi-k2.5 / glm-5 / MiniMax-M2.5
# DASHSCOPE_MODEL=qwen3.7-plus
# DASHSCOPE_URL=https://coding.dashscope.aliyuncs.com/v1/chat/completions
# CHECK_INTERVAL=1800
ENVEOF
fi

# run_api.sh
cat > run_api.sh << 'EOF'
#!/bin/bash
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
mkdir -p logs
set -a
[ -f .env ] && source .env
set +a
source venv/bin/activate
exec uvicorn main:app --host "__API_HOST__" --port "__API_PORT__" --log-level info
EOF
sed -i "s|__API_HOST__|$API_HOST|g; s|__API_PORT__|$API_PORT|g" run_api.sh

# run_worker.sh
cat > run_worker.sh << 'EOF'
#!/bin/bash
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
mkdir -p logs
set -a
[ -f .env ] && source .env
set +a
source venv/bin/activate
exec python3 -u worker.py
EOF
chmod +x run_api.sh run_worker.sh
chown "$RUN_USER:$RUN_USER" .env run_api.sh run_worker.sh
ok "运行脚本就绪"

# ------------------------------------------------------------------
# 6. 部署 systemd 服务（开机自启）
# ------------------------------------------------------------------
STEP=$((STEP+1))
info "[$STEP/$TOTAL] 部署 systemd 服务 douyin-api + douyin-worker..."
cat > /etc/systemd/system/douyin-api.service << SVC
[Unit]
Description=Douyin Transcribe API Service
After=network.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=-$INSTALL_DIR/.env
ExecStart=$INSTALL_DIR/venv/bin/uvicorn main:app --host $API_HOST --port $API_PORT --log-level info
Restart=always
RestartSec=5
StandardOutput=append:$INSTALL_DIR/logs/api.log
StandardError=append:$INSTALL_DIR/logs/api.log

[Install]
WantedBy=multi-user.target
SVC

cat > /etc/systemd/system/douyin-worker.service << SVC
[Unit]
Description=Douyin Transcribe Worker
After=network.target douyin-api.service

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=-$INSTALL_DIR/.env
ExecStart=$INSTALL_DIR/venv/bin/python3 -u worker.py
Restart=always
RestartSec=5
StandardOutput=append:$INSTALL_DIR/logs/worker.log
StandardError=append:$INSTALL_DIR/logs/worker.log

[Install]
WantedBy=multi-user.target
SVC

systemctl daemon-reload
systemctl enable douyin-api.service douyin-worker.service
systemctl restart douyin-api.service douyin-worker.service
sleep 4
ok "systemd 服务已启动"
systemctl --no-pager -l status douyin-api.service | head -10
echo "---"
systemctl --no-pager -l status douyin-worker.service | head -10

# ------------------------------------------------------------------
# 7. Nginx 反代 + Let's Encrypt HTTPS（可选）
# ------------------------------------------------------------------
if [ -n "$DOMAIN" ] && [ "$NO_NGINX" != "1" ]; then
  STEP=$((STEP+1))
  info "[$STEP/$TOTAL] 配置 Nginx 反代 + HTTPS (域名: $DOMAIN)..."

  # 7a. 写 Nginx 站点
  cat > "/etc/nginx/sites-available/$DOMAIN" << NGINX
server {
    listen 80;
    listen [::]:80;
    server_name $DOMAIN;
    client_max_body_size 50M;

    location / {
        proxy_pass http://$API_HOST:$API_PORT;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 300s;
        proxy_connect_timeout 30s;
    }
}
NGINX
  ln -sf "/etc/nginx/sites-available/$DOMAIN" "/etc/nginx/sites-enabled/$DOMAIN"
  rm -f /etc/nginx/sites-enabled/default
  nginx -t
  systemctl reload nginx

  # 7b. 打开防火墙 80/443
  if command -v ufw >/dev/null 2>&1; then
    ufw allow 80/tcp  >/dev/null 2>&1 || true
    ufw allow 443/tcp >/dev/null 2>&1 || true
  fi

  # 7c. certbot 申请并启用证书，自动开启 HTTP->HTTPS 301 跳转
  CERTBOT_EMAIL_FLAG="--register-unsafely-without-email"
  certbot --nginx -d "$DOMAIN" \
    --non-interactive \
    --agree-tos \
    $CERTBOT_EMAIL_FLAG \
    --redirect >/tmp/certbot.log 2>&1 || {
      warn "certbot 执行失败，详情见 /tmp/certbot.log"
      cat /tmp/certbot.log >&2 || true
    }
  systemctl reload nginx
  ok "Nginx + HTTPS 配置完成"

  # 如 API_HOST=127.0.0.1 则关闭 8000 对外暴露
  if [ "$API_HOST" = "127.0.0.1" ] && command -v ufw >/dev/null 2>&1; then
    ufw delete allow ${API_PORT}/tcp >/dev/null 2>&1 || true
  fi
fi

# ------------------------------------------------------------------
# 8. 健康检查
# ------------------------------------------------------------------
echo ""
info "健康检查..."
sleep 2
HTTP_CODE=$(curl -s -o /tmp/health_body.json -w "%{http_code}" \
  --resolve "$DOMAIN:127.0.0.1" \
  "http://127.0.0.1:${API_PORT}/health" 2>/dev/null || echo "000")
echo -n "  本机 API (http://$API_HOST:$API_PORT/health) : "
[ "$HTTP_CODE" = "200" ] && ok "HTTP 200 -> $(cat /tmp/health_body.json)" || { err "HTTP $HTTP_CODE"; cat /tmp/health_body.json; }

if [ -n "$DOMAIN" ] && [ "$NO_NGINX" != "1" ]; then
  HTTPS_CODE=$(curl -s -o /tmp/https_health.json -w "%{http_code}" -k \
    --resolve "$DOMAIN:443:127.0.0.1" \
    "https://$DOMAIN/health" 2>/dev/null || echo "000")
  echo -n "  HTTPS (https://$DOMAIN/health)        : "
  [ "$HTTPS_CODE" = "200" ] && ok "HTTP 200 -> $(cat /tmp/https_health.json)" || { err "HTTP $HTTPS_CODE"; cat /tmp/https_health.json; }
fi

# ------------------------------------------------------------------
# 汇总
# ------------------------------------------------------------------
echo ""
echo "============================================================"
ok "部署完成！"
echo "============================================================"
echo ""
echo "  代码目录 : $INSTALL_DIR"
echo "  环境变量 : $INSTALL_DIR/.env  （建议填入 SMAX_API_KEY；兜底填 DASHSCOPE_API_KEY / ALIYUN_API_KEY）"
echo "  日志目录 : $INSTALL_DIR/logs/{api,worker}.log"
echo ""
echo "  服务管理:"
echo "    sudo systemctl status  douyin-api douyin-worker"
echo "    sudo systemctl restart douyin-api douyin-worker"
echo "    sudo journalctl -u douyin-api -f    # 实时看 API 日志"
echo ""
if [ -n "$DOMAIN" ] && [ "$NO_NGINX" != "1" ]; then
  echo "  HTTPS 地址: https://$DOMAIN/"
  echo "  证书续期  : certbot 已配置自动续期 (systemd timer / cron)"
  echo "              手动测试: sudo certbot renew --dry-run"
  echo ""
fi
echo "  立即设置 SMAX 优先 Key（推荐；失败会自动回退到 DashScope）:"
echo "    sudo sh -c 'echo \"SMAX_API_KEY=sk-你的SMAX-KEY\" >> $INSTALL_DIR/.env'"
echo "    sudo sh -c 'echo \"DASHSCOPE_API_KEY=sk-sp-你的KEY\" >> $INSTALL_DIR/.env'"
echo "    sudo systemctl restart douyin-worker douyin-api"
echo ""
