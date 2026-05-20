#!/usr/bin/env bash
#===============================================================================
# 串口管理工具 - 交互式管理脚本
# 支持 ARM/X86 + Armbian/Debian/Ubuntu/RHEL/CentOS/Fedora/Arch
# 用法: bash start.sh
#===============================================================================

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SERVICE_FILE="/etc/systemd/system/serial-mgt-web.service"
SERVICE_NAME="serial-mgt-web.service"

RED='\033[31m'
GREEN='\033[32m'
YELLOW='\033[33m'
BLUE='\033[34m'
CYAN='\033[36m'
BOLD='\033[1m'
RESET='\033[0m'

log_info()  { echo -e "${BLUE}[*]${RESET} $1"; }
log_ok()    { echo -e "${GREEN}[+]${RESET} $1"; }
log_warn()  { echo -e "${YELLOW}[!]${RESET} $1"; }
log_err()   { echo -e "${RED}[✗]${RESET} $1"; }

# ============================================================================
# 包管理器检测
# ============================================================================
detect_pkg_manager() {
    if command -v apt-get &>/dev/null; then
        PKG_MGR="apt"
        PKG_INSTALL="apt-get install -y -qq"
        PKG_UPDATE="apt-get update -qq"
    elif command -v dnf &>/dev/null; then
        PKG_MGR="dnf"
        PKG_INSTALL="dnf install -y -q"
        PKG_UPDATE="dnf check-update &>/dev/null || true"
    elif command -v yum &>/dev/null; then
        PKG_MGR="yum"
        PKG_INSTALL="yum install -y -q"
        PKG_UPDATE="yum check-update &>/dev/null || true"
    elif command -v pacman &>/dev/null; then
        PKG_MGR="pacman"
        PKG_INSTALL="pacman -S --noconfirm"
        PKG_UPDATE="pacman -Sy --noconfirm"
    elif command -v apk &>/dev/null; then
        PKG_MGR="apk"
        PKG_INSTALL="apk add --no-cache"
        PKG_UPDATE="apk update"
    else
        PKG_MGR="none"
    fi
}

run_install() {
    local cmd="$PKG_INSTALL $*"
    if [ "$(id -u)" -eq 0 ]; then
        $cmd
    elif command -v sudo &>/dev/null; then
        sudo $cmd
    else
        $cmd 2>/dev/null || { log_err "安装失败，请以 root 运行: $*"; return 1; }
    fi
}

# ============================================================================
# 依赖安装
# ============================================================================
install_deps() {
    clear -x 2>/dev/null || true
    echo ""
    echo -e "${CYAN}${BOLD}  安装依赖${RESET}"
    echo ""

    detect_pkg_manager

    PYTHON="python3"
    PIP="$PYTHON -m pip"

    # python3
    if ! command -v python3 &>/dev/null; then
        log_warn "python3 未安装，正在安装..."
        case "$PKG_MGR" in
            apt)    run_install python3 ;;
            dnf|yum) run_install python3 ;;
            pacman) run_install python ;;
            apk)    run_install python3 ;;
            *)      log_err "无法自动安装 python3，请手动安装。"; return 1 ;;
        esac
    fi
    log_ok "python3: $(python3 --version 2>&1)"

    # pip
    if ! $PYTHON -m pip --version &>/dev/null 2>&1; then
        log_warn "pip 未安装，正在安装..."
        case "$PKG_MGR" in
            apt)    run_install python3-pip ;;
            dnf|yum) run_install python3-pip ;;
            pacman) run_install python-pip ;;
            apk)    run_install py3-pip ;;
            *)      $PYTHON -m ensurepip --upgrade 2>/dev/null || { log_err "pip 安装失败"; return 1; } ;;
        esac
    fi
    log_ok "pip: $($PIP --version 2>&1)"

    # pyserial
    if ! $PIP show pyserial &>/dev/null 2>&1; then
        log_info "安装 pyserial..."
        $PIP install pyserial --break-system-packages 2>/dev/null \
            || $PIP install pyserial 2>/dev/null \
            || $PIP install --user pyserial 2>/dev/null \
            || {
                case "$PKG_MGR" in
                    apt)    run_install python3-serial ;;
                    dnf|yum) run_install python3-pyserial ;;
                    pacman) run_install python-pyserial ;;
                    apk)    run_install py3-pyserial ;;
                    *)      log_err "pyserial 安装失败"; return 1 ;;
                esac
            }
    fi
    log_ok "pyserial"

    # flask
    if ! $PIP show flask &>/dev/null 2>&1; then
        log_info "安装 flask..."
        $PIP install flask --break-system-packages 2>/dev/null \
            || $PIP install flask 2>/dev/null \
            || $PIP install --user flask 2>/dev/null \
            || {
                case "$PKG_MGR" in
                    apt)    run_install python3-flask ;;
                    dnf|yum) run_install python3-flask ;;
                    pacman) run_install python-flask ;;
                    apk)    run_install py3-flask ;;
                    *)      log_err "flask 安装失败"; return 1 ;;
                esac
            }
    fi
    log_ok "flask"

    echo ""
    log_ok "所有依赖安装完成。"
    echo ""
    read -p "按 Enter 返回菜单..."
}

# ============================================================================
# CLI 启动
# ============================================================================
start_cli() {
    clear -x 2>/dev/null || true
    echo ""
    log_info "启动 CLI 版..."
    cd "$SCRIPT_DIR"
    python3 serial_mgt.py 2>&1 || {
        echo ""
        log_err "CLI 启动失败。请先安装依赖: 返回主菜单选择 [6] 安装依赖"
        echo ""
        read -p "按 Enter 返回菜单..."
    }
}

# ============================================================================
# Web 单次启动
# ============================================================================
start_web() {
    clear -x 2>/dev/null || true
    echo ""
    log_info "启动 Web 版 (单次运行)..."
    echo "  访问地址: ${CYAN}http://0.0.0.0:5000${RESET}"
    echo "  按 Ctrl+C 停止"
    echo ""
    cd "$SCRIPT_DIR"
    python3 serial_mgt_web.py 2>&1 || {
        echo ""
        log_err "Web 启动失败。请先安装依赖: 返回主菜单选择 [6] 安装依赖"
        echo ""
        read -p "按 Enter 返回菜单..."
    }
}

# ============================================================================
# 安装为 systemd 服务
# ============================================================================
install_service() {
    clear -x 2>/dev/null || true
    echo ""
    echo -e "${CYAN}${BOLD}  安装 Web 为系统服务${RESET}"
    echo ""

    # 检查依赖
    PYTHON_BIN="$(command -v python3)"
    if [ -z "$PYTHON_BIN" ]; then
        log_err "未找到 python3，请先安装依赖。"
        echo ""
        read -p "按 Enter 返回菜单..."
        return
    fi

    if [ -f "$SERVICE_FILE" ]; then
        log_warn "服务文件已存在: $SERVICE_FILE"
        echo ""
        read -p "覆盖安装? [y/N]: " yn
        case "$yn" in
            [yY]|[yY][eE][sS]) ;;
            *) log_info "已取消。"; echo ""; read -p "按 Enter 返回菜单..."; return ;;
        esac

        # 先停掉旧服务
        if command -v systemctl &>/dev/null; then
            sudo systemctl stop "$SERVICE_NAME" 2>/dev/null || true
            sudo systemctl disable "$SERVICE_NAME" 2>/dev/null || true
        fi
    fi

    local USER="${SUDO_USER:-$(whoami)}"

    cat << EOF | sudo tee "$SERVICE_FILE" > /dev/null
[Unit]
Description=Serial Port Manager Web Service
After=network.target

[Service]
Type=simple
User=$USER
WorkingDirectory=$SCRIPT_DIR
ExecStart=$PYTHON_BIN $SCRIPT_DIR/serial_mgt_web.py
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal
Environment=SERIAL_MGT_PORT=5000

[Install]
WantedBy=multi-user.target
EOF

    sudo systemctl daemon-reload
    sudo systemctl enable "$SERVICE_NAME"
    sudo systemctl start "$SERVICE_NAME"

    echo ""
    log_ok "服务已安装并启动。"
    echo ""
    echo "  状态:          sudo systemctl status $SERVICE_NAME"
    echo "  停止:          在主菜单选择 [5] 停止服务"
    echo "  查看日志:      journalctl -u $SERVICE_NAME -f"
    echo "  访问地址:      ${CYAN}http://0.0.0.0:5000${RESET}"
    echo ""
    read -p "按 Enter 返回菜单..."
}

# ============================================================================
# 卸载 systemd 服务
# ============================================================================
uninstall_service() {
    clear -x 2>/dev/null || true
    echo ""
    echo -e "${CYAN}${BOLD}  卸载 Web 系统服务${RESET}"
    echo ""

    if [ ! -f "$SERVICE_FILE" ]; then
        log_warn "服务未安装 ($SERVICE_FILE 不存在)。"
        echo ""
        read -p "按 Enter 返回菜单..."
        return
    fi

    echo -e "  确认卸载: ${YELLOW}$SERVICE_NAME${RESET}"
    read -p "  确定? [y/N]: " yn
    case "$yn" in
        [yY]|[yY][eE][sS]) ;;
        *) log_info "已取消。"; echo ""; read -p "按 Enter 返回菜单..."; return ;;
    esac

    sudo systemctl stop "$SERVICE_NAME" 2>/dev/null || true
    sudo systemctl disable "$SERVICE_NAME" 2>/dev/null || true
    sudo rm -f "$SERVICE_FILE"
    sudo systemctl daemon-reload

    echo ""
    log_ok "服务已卸载。"
    echo ""
    read -p "按 Enter 返回菜单..."
}

# ============================================================================
# 启动 / 停止 服务
# ============================================================================
toggle_service() {
    clear -x 2>/dev/null || true

    if [ ! -f "$SERVICE_FILE" ]; then
        echo ""
        log_err "服务未安装，请先选择 [3] 安装服务。"
        echo ""
        read -p "按 Enter 返回菜单..."
        return
    fi

    local active=$(sudo systemctl is-active "$SERVICE_NAME" 2>/dev/null || echo "unknown")

    if [ "$active" = "active" ]; then
        echo ""
        echo -e "${CYAN}${BOLD}  停止 Web 服务${RESET}"
        echo ""
        log_info "服务正在运行，正在停止..."
        sudo systemctl stop "$SERVICE_NAME"
        log_ok "服务已停止。"
    else
        echo ""
        echo -e "${CYAN}${BOLD}  启动 Web 服务${RESET}"
        echo ""
        log_info "正在启动服务..."
        sudo systemctl start "$SERVICE_NAME"
        sleep 1
        if sudo systemctl is-active --quiet "$SERVICE_NAME"; then
            log_ok "服务已启动。"
            echo "  访问地址: ${CYAN}http://0.0.0.0:5000${RESET}"
        else
            log_err "服务启动失败，查看日志: journalctl -u $SERVICE_NAME -n 20"
        fi
    fi

    echo ""
    read -p "按 Enter 返回菜单..."
}

# ============================================================================
# 主菜单
# ============================================================================
show_menu() {
    clear -x 2>/dev/null || true

    echo -e "${CYAN}${BOLD}"
    echo "╔══════════════════════════════════════════════╗"
    echo "║       SERIAL PORT MANAGER - 管理菜单         ║"
    echo "╚══════════════════════════════════════════════╝"
    echo -e "${RESET}"
    echo ""

    # 检查服务状态
    local svc_status="未安装"
    if [ -f "$SERVICE_FILE" ]; then
        local active=$(sudo systemctl is-active "$SERVICE_NAME" 2>/dev/null || echo "unknown")
        if [ "$active" = "active" ]; then
            svc_status="${GREEN}● 运行中${RESET}"
        else
            svc_status="${RED}○ 已停止${RESET}"
        fi
    fi

    echo -e "  Web 服务状态: $svc_status"
    echo ""
    echo "  ────────────────────────────────────────────"
    echo ""
    echo -e "  ${BOLD}[1]${RESET}  启动 CLI 版"
    echo -e "  ${BOLD}[2]${RESET}  启动 Web 版 (单次运行,前台)"
    echo ""
    echo "  ───────── Web 服务管理 ─────────"
    echo ""
    echo -e "  ${BOLD}[3]${RESET}  安装 Web 为系统服务 (开机自启)"
    echo -e "  ${BOLD}[4]${RESET}  卸载 Web 系统服务"
    echo -e "  ${BOLD}[5]${RESET}  启动 / 停止 Web 服务"
    echo ""
    echo "  ───────── 系统 ─────────"
    echo ""
    echo -e "  ${BOLD}[6]${RESET}  安装 / 修复所有依赖"
    echo -e "  ${BOLD}[0]${RESET}  退出"
    echo ""

    read -p "  请选择 [0-6]: " choice
    echo ""

    case "$choice" in
        1) start_cli ;;
        2) start_web ;;
        3) install_service ;;
        4) uninstall_service ;;
        5) toggle_service ;;
        6) install_deps ;;
        0) echo -e "${CYAN}  再见!${RESET}"; echo ""; exit 0 ;;
        *) echo -e "${RED}  无效选项，请重新选择。${RESET}"; sleep 1 ;;
    esac
}

# ============================================================================
# 入口
# ============================================================================
main() {
    detect_pkg_manager

    while true; do
        show_menu
    done
}

main
