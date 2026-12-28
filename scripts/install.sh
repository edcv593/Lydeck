#!/usr/bin/env bash
# LyDeck 一键部署脚本（适用于 Linux 服务器 / 支持 SSH 的 NAS）
# 用法示例：
#   bash <(curl -fsSL https://raw.githubusercontent.com/edcv593/Lydeck/main/scripts/install.sh)
# 非交互模式示例：
#   bash install.sh --dir /opt/lydeck --port 8090 --bind 0.0.0.0 --lan-host 192.168.1.10 --yes

set -euo pipefail

DEFAULT_VERSION="v2.18.4"
IMAGE_REPO="ghcr.io/edcv593/lydeck"
INSTALL_DIR="${LYDECK_DIR:-./lydeck}"
PANEL_PORT="${LYDECK_PORT:-8090}"
BIND_IP="${LYDECK_BIND_IP:-}"
LAN_HOST="${LYDECK_LAN_HOST:-}"
ADMIN_PASSWORD="${LYDECK_ADMIN_PASSWORD:-}"
VERSION="${LYDECK_VERSION:-$DEFAULT_VERSION}"
TZ_VALUE="${LYDECK_TZ:-Asia/Shanghai}"
DM_TRUST_PROXY="${LYDECK_TRUST_PROXY:-0}"
DM_SECURE_COOKIE="${LYDECK_SECURE_COOKIE:-0}"
APP_BIND_IP="${LYDECK_APP_BIND_IP:-}"
NON_INTERACTIVE=0

usage() {
  cat <<'EOF'
LyDeck 一键部署脚本

用法：
  install.sh [选项]

选项：
  --dir <目录>          安装目录（默认：./lydeck）
  --port <端口>         面板宿主机端口（默认：8090）
  --bind <地址>         监听地址：0.0.0.0（局域网/NAS）或 127.0.0.1（VPS+反代）
  --lan-host <IP/域名>  宿主机局域网 IP 或访问主机名（默认自动检测）
  --password <密码>     初始管理员密码（留空则自动生成高强度随机密码）
  --version <标签>      镜像版本标签（默认：v2.18.4，注意不可填 latest）
  --proxy               启用反向代理安全模式（bind=127.0.0.1, TRUST_PROXY=1, SECURE_COOKIE=1）
  --tz <时区>           容器时区（默认：Asia/Shanghai）
  -y, --yes             非交互模式，全部采用参数或安全默认值
  -h, --help            显示此帮助信息
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dir) INSTALL_DIR="$2"; shift 2 ;;
    --port) PANEL_PORT="$2"; shift 2 ;;
    --bind) BIND_IP="$2"; shift 2 ;;
    --lan-host) LAN_HOST="$2"; shift 2 ;;
    --password) ADMIN_PASSWORD="$2"; shift 2 ;;
    --version) VERSION="$2"; shift 2 ;;
    --tz) TZ_VALUE="$2"; shift 2 ;;
    --proxy)
      BIND_IP="127.0.0.1"
      DM_TRUST_PROXY="1"
      DM_SECURE_COOKIE="1"
      shift
      ;;
    -y|--yes) NON_INTERACTIVE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数：$1" >&2; usage >&2; exit 1 ;;
  esac
done

if [ "$VERSION" = "latest" ]; then
  echo "错误：LyDeck 官方镜像不提供 :latest 标签，请指定具体版本号（如 $DEFAULT_VERSION）。" >&2
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "错误：未检测到 docker 命令，请先安装 Docker Engine。" >&2
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "错误：未检测到 Docker Compose v2（docker compose），请升级 Docker 或安装 compose 插件。" >&2
  exit 1
fi

detect_lan_ip() {
  local ip=""
  if command -v ip >/dev/null 2>&1; then
    ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}') || true
  fi
  if [ -z "$ip" ] && command -v hostname >/dev/null 2>&1; then
    ip=$(hostname -I 2>/dev/null | awk '{print $1}') || true
  fi
  printf '%s' "${ip:-127.0.0.1}"
}

generate_password() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 16
  elif [ -r /dev/urandom ]; then
    tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24
  else
    python3 -c 'import secrets; print(secrets.token_hex(16))'
  fi
}

DETECTED_IP="$(detect_lan_ip)"
[ -n "$LAN_HOST" ] || LAN_HOST="$DETECTED_IP"

if [ "$NON_INTERACTIVE" -eq 0 ] && [ -t 0 ]; then
  echo "=============================================="
  echo "  LyDeck 一键部署向导 ($VERSION)"
  echo "=============================================="
  read -r -p "安装目录 [${INSTALL_DIR}]: " input
  [ -n "$input" ] && INSTALL_DIR="$input"

  read -r -p "访问端口 [${PANEL_PORT}]: " input
  [ -n "$input" ] && PANEL_PORT="$input"

  if [ -z "$BIND_IP" ]; then
    echo "部署场景："
    echo "  1) NAS / 局域网直接访问（监听 0.0.0.0:${PANEL_PORT}）"
    echo "  2) Linux / VPS + HTTPS 反向代理（仅监听 127.0.0.1:${PANEL_PORT}，启用安全 Cookie）"
    read -r -p "请选择 [1/2，默认 1]: " mode
    if [ "$mode" = "2" ]; then
      BIND_IP="127.0.0.1"
      DM_TRUST_PROXY="1"
      DM_SECURE_COOKIE="1"
    else
      BIND_IP="0.0.0.0"
    fi
  fi

  read -r -p "宿主机局域网 IP / 主机名 (LAN_HOST) [${LAN_HOST}]: " input
  [ -n "$input" ] && LAN_HOST="$input"

  if [ -z "$ADMIN_PASSWORD" ]; then
    read -r -p "初始管理员密码（直接回车自动生成随机强密码）: " input
    [ -n "$input" ] && ADMIN_PASSWORD="$input"
  fi
else
  [ -n "$BIND_IP" ] || BIND_IP="0.0.0.0"
fi

if [ -z "$APP_BIND_IP" ]; then
  if [ "$BIND_IP" = "0.0.0.0" ]; then
    APP_BIND_IP="0.0.0.0"
  else
    APP_BIND_IP="127.0.0.1"
  fi
fi

mkdir -p "$INSTALL_DIR/data"
cd "$INSTALL_DIR"

GENERATED_PW=0
if [ -f .env ]; then
  echo "检测到已有 .env，将保留现有配置与密码。"
else
  if [ -z "$ADMIN_PASSWORD" ]; then
    ADMIN_PASSWORD="$(generate_password)"
    GENERATED_PW=1
  fi
  umask 077
  cat > .env <<EOF
ADMIN_PASSWORD=${ADMIN_PASSWORD}
LAN_HOST=${LAN_HOST}
BIND_IP=${BIND_IP}
PANEL_PORT=${PANEL_PORT}
TZ=${TZ_VALUE}
DM_TRUST_PROXY=${DM_TRUST_PROXY}
DM_SECURE_COOKIE=${DM_SECURE_COOKIE}
APP_BIND_IP=${APP_BIND_IP}
EOF
  chmod 600 .env
fi

if [ -f compose.yaml ]; then
  echo "检测到已有 compose.yaml，已跳过覆盖（如需更新镜像请直接编辑 compose.yaml 或使用面板内置更新）。"
else
  cat > compose.yaml <<EOF
services:
  center:
    image: ${IMAGE_REPO}:${VERSION}
    restart: unless-stopped
    ports:
      - "\${BIND_IP:-0.0.0.0}:\${PANEL_PORT:-8090}:8090"
    environment:
      TZ: \${TZ:-Asia/Shanghai}
      ADMIN_PASSWORD: \${ADMIN_PASSWORD:?Set ADMIN_PASSWORD}
      LAN_HOST: \${LAN_HOST:-localhost}
      DM_TRUST_PROXY: \${DM_TRUST_PROXY:-0}
      DM_SECURE_COOKIE: \${DM_SECURE_COOKIE:-0}
      APP_BIND_IP: \${APP_BIND_IP:-127.0.0.1}
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ./data:/data
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/login', timeout=5)"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 15s
EOF
fi

echo "正在校验 Compose 配置..."
docker compose config --quiet

echo "正在拉取镜像 ${IMAGE_REPO}:${VERSION} 并启动 LyDeck..."
docker compose up -d

ACCESS_HOST="$LAN_HOST"
if [ "$BIND_IP" = "127.0.0.1" ]; then
  ACCESS_HOST="127.0.0.1"
fi

echo ""
echo "=============================================="
echo "  LyDeck 部署完成！"
echo "=============================================="
echo "  安装目录：$(pwd)"
echo "  访问地址：http://${ACCESS_HOST}:${PANEL_PORT}/login"
echo "  登录账号：admin"
if [ "$GENERATED_PW" -eq 1 ]; then
  echo "  初始密码：${ADMIN_PASSWORD}（已写入 .env，请妥善保存并在登录后修改）"
elif [ -n "$ADMIN_PASSWORD" ]; then
  echo "  初始密码：你指定的密码（已写入 .env）"
else
  echo "  初始密码：沿用原有 .env 或数据库中的密码"
fi
if [ "$BIND_IP" = "127.0.0.1" ]; then
  echo "  安全提示：当前仅监听 127.0.0.1，请配置 Caddy/Nginx HTTPS 反向代理后远程访问。"
fi
echo "=============================================="
