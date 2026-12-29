#!/usr/bin/env bash
# 隔离笼子内部一次性初始化脚本（在 claude-cage Ubuntu 24.04 内以 root 运行）
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive

TIMEZONE="${CAGE_TIMEZONE:-America/Los_Angeles}"
LOCALE="${CAGE_LOCALE:-en_US.UTF-8}"
CAGE_USER="claude"
BUILD_PROXY="${BUILD_PROXY:-}"

if [[ -n "$BUILD_PROXY" ]]; then
  export http_proxy="$BUILD_PROXY"
  export https_proxy="$BUILD_PROXY"
  export HTTP_PROXY="$BUILD_PROXY"
  export HTTPS_PROXY="$BUILD_PROXY"
fi

echo "==> [1/7] 生成固定随机身份（主机名 + machine-id）与美区时区/语言"
mkdir -p /etc/claude-cage /etc/sing-box

if [[ ! -f /etc/claude-cage/hostname ]]; then
  RAND_HEX="$(head -c 3 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  echo "ws-node-${RAND_HEX}" > /etc/claude-cage/hostname
fi
CAGE_HOSTNAME="$(cat /etc/claude-cage/hostname)"
echo "$CAGE_HOSTNAME" > /etc/hostname

if [[ ! -f /etc/claude-cage/machine-id.locked ]]; then
  NEW_MID="$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  echo "$NEW_MID" > /etc/machine-id
  mkdir -p /var/lib/dbus
  ln -sf /etc/machine-id /var/lib/dbus/machine-id
  touch /etc/claude-cage/machine-id.locked
fi

echo "==> [2/7] 写入 /etc/wsl.conf（启用 systemd、禁自动挂载全盘、禁 Windows 互操作、锁 DNS）"
cat > /etc/wsl.conf <<EOF
[boot]
systemd=true

[network]
hostname=${CAGE_HOSTNAME}
generateHosts=true
generateResolvConf=false

[automount]
enabled=false
mountFsTab=false

[interop]
enabled=false
appendWindowsPath=false

[user]
default=${CAGE_USER}
EOF

echo "==> [3/7] 彻底禁用 IPv6（匹配纯 IPv4 独享节点）"
cat > /etc/sysctl.d/99-claude-cage-no-ipv6.conf <<'EOF'
net.ipv6.conf.all.disable_ipv6 = 1
net.ipv6.conf.default.disable_ipv6 = 1
net.ipv6.conf.lo.disable_ipv6 = 1
EOF
sysctl --system >/dev/null 2>&1 || true

# 装机阶段先确保 DNS 可解析（若没有 resolv.conf 则先写 1.1.1.1 / 223.5.5.5，装完切入 sing-box 锁死）
rm -f /etc/resolv.conf
cat > /etc/resolv.conf <<'EOF'
nameserver 1.1.1.1
nameserver 8.8.8.8
EOF

echo "==> [4/7] 安装基础依赖、语言包、中文字体与极简中文输入法"
apt-get update
apt-get install -y --no-install-recommends \
  ca-certificates curl gnupg locales tzdata iptables iproute2 dnsutils \
  python3 python3-gi python3-dbus python3-cairo \
  gir1.2-gtk-3.0 gir1.2-gdkpixbuf-2.0 gir1.2-pango-1.0 gir1.2-atspi-2.0 at-spi2-core \
  git unzip xclip wl-clipboard zenity dbus-x11 \
  fonts-noto-cjk fonts-noto-color-emoji \
  fcitx5 fcitx5-pinyin fcitx5-module-kimpanel \
  fcitx5-frontend-gtk3 fcitx5-frontend-gtk4 fcitx5-frontend-qt5 \
  cmake make g++ pkg-config libfcitx5core-dev libfcitx5utils-dev \
  libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 \
  libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libasound2t64

systemctl disable --now unattended-upgrades.service snapd.service snapd.socket >/dev/null 2>&1 || true

ln -snf "/usr/share/zoneinfo/${TIMEZONE}" /etc/localtime
echo "${TIMEZONE}" > /etc/timezone
echo "${TIMEZONE}" > /etc/claude-cage/timezone
cat > /etc/environment <<EOF
LANG=en_US.UTF-8
LC_ALL=en_US.UTF-8
LANGUAGE=en_US:en
TZ=${TIMEZONE}
EOF
cat > /etc/profile.d/99-claude-cage.sh <<EOF
export LANG=en_US.UTF-8
export LC_ALL=en_US.UTF-8
export LANGUAGE=en_US:en
export TZ=${TIMEZONE}
EOF
chmod 644 /etc/profile.d/99-claude-cage.sh
sed -i 's/^# *en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen
locale-gen en_US.UTF-8
update-locale LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8

# 创建无特权日常用户与 sing-box 独立系统用户（用于防火墙按 UID 精准放行）
if ! id -u "$CAGE_USER" >/dev/null 2>&1; then
  useradd -m -s /bin/bash "$CAGE_USER"
fi
if ! id -u singbox >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin singbox
fi
mkdir -p "/home/${CAGE_USER}/workspace"
chown -R "${CAGE_USER}:${CAGE_USER}" "/home/${CAGE_USER}"

echo "==> [5/7] 安装官方 sing-box 与官方 Linux 版 Claude Desktop（含 Node.js / Claude Code）"
# 5.1 sing-box 官方 APT 源
mkdir -p /etc/apt/keyrings
curl -fsSL https://sing-box.app/gpg.key -o /etc/apt/keyrings/sagernet.asc
chmod a+r /etc/apt/keyrings/sagernet.asc
cat > /etc/apt/sources.list.d/sagernet.sources <<'EOF'
Types: deb
URIs: https://deb.sagernet.org/
Suites: *
Components: *
Enabled: yes
Signed-By: /etc/apt/keyrings/sagernet.asc
EOF

# 5.2 Anthropic 官方 Linux 版 Claude Desktop APT 源
curl -fsSL https://downloads.claude.ai/claude-desktop/key.asc -o /usr/share/keyrings/claude-desktop-archive-keyring.asc
chmod a+r /usr/share/keyrings/claude-desktop-archive-keyring.asc
echo "deb [signed-by=/usr/share/keyrings/claude-desktop-archive-keyring.asc] https://downloads.claude.ai/claude-desktop/apt/stable stable main" \
  > /etc/apt/sources.list.d/claude-desktop.list

# 5.3 Node.js 22 LTS（供 Claude Code CLI / MCP 生态使用）
curl -fsSL https://deb.nodesource.com/setup_22.x | bash -

apt-get update
apt-get install -y sing-box claude-desktop nodejs
npm install -g @anthropic-ai/claude-code

echo "==> [6/7] 配置双层断网保护（Kill Switch）与 systemd 服务"
# 防火墙与环境锁死脚本：开机自动锁死时区(防 WSL 3.0 同步宿主机时区)、禁 IPv6、锁 DNS、锁直连
cat > /usr/local/sbin/cage-killswitch.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

# 强制锁回目标时区，对抗 WSL 3.0 启动时的宿主机时区同步
TZ_TARGET="America/Los_Angeles"
if [[ -f /etc/claude-cage/timezone ]]; then
  TZ_TARGET="$(tr -d '\r\n' < /etc/claude-cage/timezone)"
fi
if [[ -f "/usr/share/zoneinfo/${TZ_TARGET}" ]]; then
  ln -snf "/usr/share/zoneinfo/${TZ_TARGET}" /etc/localtime
  echo "${TZ_TARGET}" > /etc/timezone
fi

# 清理可能残留的空挂载目录
rmdir /mnt/c /mnt/d /mnt/e 2>/dev/null || true

# 再次强制禁 IPv6
sysctl -w net.ipv6.conf.all.disable_ipv6=1 >/dev/null 2>&1 || true
sysctl -w net.ipv6.conf.default.disable_ipv6=1 >/dev/null 2>&1 || true
sysctl -w net.ipv6.conf.lo.disable_ipv6=1 >/dev/null 2>&1 || true

# 锁定 resolv.conf 指向会被 sing-box TUN 劫持的地址
rm -f /etc/resolv.conf
cat > /etc/resolv.conf <<'DNS'
nameserver 172.19.0.2
DNS

# 确保 /dev/net/tun 存在
if [[ ! -c /dev/net/tun ]]; then
  mkdir -p /dev/net
  mknod /dev/net/tun c 10 200
  chmod 666 /dev/net/tun
fi

iptables -F OUTPUT
iptables -P OUTPUT DROP
# 放行本机回环
iptables -A OUTPUT -o lo -j ACCEPT
# 放行进入 sing-box TUN 加密隧道的流量
iptables -A OUTPUT -o tun0 -j ACCEPT
# 仅放行 singbox 系统用户建立上游 VLESS+Reality 加密隧道与解析中转域名
iptables -A OUTPUT -m owner --uid-owner singbox -j ACCEPT
# 其他一切试图绕过隧道直连 eth0 的外网流量立即硬拒绝
iptables -A OUTPUT -j REJECT --reject-with icmp-net-prohibited

if command -v ip6tables >/dev/null 2>&1; then
  ip6tables -F OUTPUT || true
  ip6tables -P OUTPUT DROP || true
  ip6tables -A OUTPUT -o lo -j ACCEPT || true
  ip6tables -A OUTPUT -j REJECT || true
fi
EOF
chmod +x /usr/local/sbin/cage-killswitch.sh

# 定制 sing-box systemd 服务：开机自动先上断网锁、以 singbox 用户带 CAP_NET_ADMIN 跑隧道
cat > /etc/systemd/system/claude-cage-killswitch.service <<'EOF'
[Unit]
Description=Claude Cage Network Kill Switch
Before=claude-cage-proxy.service network-online.target
After=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/cage-killswitch.sh

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/claude-cage-proxy.service <<'EOF'
[Unit]
Description=Claude Cage sing-box Isolated Tunnel
After=claude-cage-killswitch.service network-online.target
Requires=claude-cage-killswitch.service

[Service]
Type=simple
User=singbox
Group=singbox
AmbientCapabilities=CAP_NET_ADMIN CAP_NET_BIND_SERVICE CAP_NET_RAW
CapabilityBoundingSet=CAP_NET_ADMIN CAP_NET_BIND_SERVICE CAP_NET_RAW
ExecStartPre=/usr/bin/sing-box check -c /etc/sing-box/config.json
ExecStart=/usr/bin/sing-box run -c /etc/sing-box/config.json
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

# 首次装机时 systemd 尚未成为 PID 1，直接通过 wants 软链接完成开机自启配置（重启进入 systemd 后自动生效）
mkdir -p /etc/systemd/system/multi-user.target.wants
rm -f /etc/systemd/system/multi-user.target.wants/sing-box.service
ln -sf /etc/systemd/system/claude-cage-killswitch.service /etc/systemd/system/multi-user.target.wants/claude-cage-killswitch.service
ln -sf /etc/systemd/system/claude-cage-proxy.service /etc/systemd/system/multi-user.target.wants/claude-cage-proxy.service

# 单独挂载 Windows workspace 的专用脚本（由宿主机通过 UTF-8 stdin 传入路径，零中文乱码）
cat > /usr/local/sbin/cage-mount-workspace <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
WIN_PATH="$(cat | sed '1s/^\xef\xbb\xbf//' | tr -d '\r\n')"
mkdir -p /home/claude/workspace
if ! mountpoint -q /home/claude/workspace; then
  UID_CLAUDE="$(id -u claude)"
  GID_CLAUDE="$(id -g claude)"
  mount -t drvfs "$WIN_PATH" /home/claude/workspace -o "metadata,uid=${UID_CLAUDE},gid=${GID_CLAUDE},umask=022"
fi
EOF
chmod 755 /usr/local/sbin/cage-mount-workspace

# 预配置 fcitx5 输入法清单与快捷键（Ctrl+Space 与 Alt+~，避免被 Windows 输入法截胡）
mkdir -p "/home/${CAGE_USER}/.config/fcitx5"
cat > "/home/${CAGE_USER}/.config/fcitx5/profile" <<'EOF'
[Groups/0]
Name=Default
Default Layout=us
DefaultIM=pinyin

[Groups/0/Items/0]
Name=keyboard-us
Layout=

[Groups/0/Items/1]
Name=pinyin
Layout=

[GroupOrder]
0=Default
EOF
cat > "/home/${CAGE_USER}/.config/fcitx5/config" <<'EOF'
[Hotkey]
EnumerateWithTriggerKeys=True
EnumerateSkipFirst=False

[Hotkey/TriggerKeys]
0=Alt+space
1=Control+space
2=Control+semicolon
EOF

echo "==> [7/7] 配置 OAuth 登录防破功拦截器、环境锁与启动入口"
# 拦截笼内打开浏览器请求：把登录网址复制到剪贴板并弹窗提示粘贴进 Windows 指纹浏览器
cat > /usr/local/bin/xdg-open <<'EOF'
#!/usr/bin/env bash
URL="${1:-}"
if [[ -z "$URL" ]]; then
  exit 0
fi
if command -v wl-copy >/dev/null 2>&1 && [[ -n "${WAYLAND_DISPLAY:-}" ]]; then
  printf '%s' "$URL" | wl-copy || true
fi
if command -v xclip >/dev/null 2>&1 && [[ -n "${DISPLAY:-}" ]]; then
  printf '%s' "$URL" | xclip -selection clipboard || true
fi
echo ""
echo "============================================================"
echo "[防破功拦截] Claude 请求打开登录/外部链接（已自动复制到剪贴板）："
echo "$URL"
echo "请粘贴到绑定同一条目标节点独享 IP 的【指纹浏览器】中打开！"
echo "============================================================"
if command -v zenity >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
  zenity --info --width=560 --title="Claude 防破功提醒（已复制链接）" \
    --text="已自动复制登录链接到剪贴板，请直接粘贴到你绑定【目标节点独享 IP】的指纹浏览器中打开：\n\n${URL}" \
    >/dev/null 2>&1 &
fi
EOF
chmod +x /usr/local/bin/xdg-open

# 环境锁（系统保持 en_US.UTF-8 + 目标美区时区，仅支持按键切换 fcitx5 输入中文）
cat > "/home/${CAGE_USER}/.cage_env" <<EOF
export LANG=en_US.UTF-8
export LC_ALL=en_US.UTF-8
export LANGUAGE=en_US:en
export TZ=${TIMEZONE}
export GTK_IM_MODULE=fcitx
export QT_IM_MODULE=fcitx
export XMODIFIERS=@im=fcitx
export BROWSER=/usr/local/bin/xdg-open
EOF

if ! grep -q ".cage_env" "/home/${CAGE_USER}/.bashrc" 2>/dev/null; then
  echo 'source "$HOME/.cage_env"' >> "/home/${CAGE_USER}/.bashrc"
fi

# 安装受 systemd --user 托管的 fcitx5 服务（限定仅 claude 用户运行、自动等待 dbus 就绪、2s 极速停机）
mkdir -p /etc/systemd/user /etc/systemd/user/default.target.wants /etc/systemd/system.conf.d /etc/systemd/user.conf.d
cat > /etc/systemd/system.conf.d/99-fast-shutdown.conf <<'EOF'
[Manager]
DefaultTimeoutStopSec=3s
EOF
cat > /etc/systemd/user.conf.d/99-fast-shutdown.conf <<'EOF'
[Manager]
DefaultTimeoutStopSec=3s
EOF
cat > /etc/systemd/user/claude-cage-fcitx5.service <<'EOF'
[Unit]
Description=Claude Cage Fcitx5 Input Method (X11 + DBus)
ConditionUser=claude
After=dbus.service dbus.socket
Wants=dbus.service

[Service]
Type=simple
Environment=DISPLAY=:0
Environment=WAYLAND_DISPLAY=
Environment=LANG=en_US.UTF-8
Environment=LC_ALL=en_US.UTF-8
ExecStart=/usr/bin/fcitx5 --disable=wayland,waylandim,clipboard
TimeoutStopSec=2
Restart=always
RestartSec=1

[Install]
WantedBy=default.target
EOF
ln -sf /etc/systemd/user/claude-cage-fcitx5.service /etc/systemd/user/default.target.wants/claude-cage-fcitx5.service

# 笼内一键拉起 Claude Desktop 包装脚本（同步拉起输入法、零残影候选窗、离线翻译中心与无头采集器）
cat > /usr/local/bin/launch-claude-desktop <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
source "$HOME/.cage_env"
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"
export DISPLAY="${DISPLAY:-:0}"
export ACCESSIBILITY_ENABLED=1

dbus-send --session --dest=org.a11y.Bus /org/a11y/bus org.freedesktop.DBus.Properties.Set string:org.a11y.Status string:IsEnabled variant:boolean:true >/dev/null 2>&1 || true
dbus-send --session --dest=org.a11y.Bus /org/a11y/bus org.freedesktop.DBus.Properties.Set string:org.a11y.Status string:ScreenReaderEnabled variant:boolean:true >/dev/null 2>&1 || true

systemctl --user daemon-reload >/dev/null 2>&1 || true
systemctl --user start claude-cage-fcitx5.service claude-cage-ime-panel.service claude-cage-translator.service claude-cage-collector.service >/dev/null 2>&1 || true
for _ in $(seq 1 20); do
  if fcitx5-remote >/dev/null 2>&1; then
    break
  fi
  sleep 0.15
done

cd "$HOME/workspace"
set +e
claude-desktop --ozone-platform=x11 --force-renderer-accessibility "$@"
RC=$?
set -e

sleep 0.4
if ! pgrep -u "$(id -u)" -x 'claude-desktop' >/dev/null 2>&1; then
  systemctl --user stop claude-cage-collector.service >/dev/null 2>&1 || true
  curl -sS --max-time 3 -X POST http://127.0.0.1:18765/unload >/dev/null 2>&1 || true
fi
exit $RC
EOF
chmod +x /usr/local/bin/launch-claude-desktop

# 笼内防泄露体检脚本
cat > /usr/local/bin/cage-healthcheck <<'EOF'
#!/usr/bin/env bash
set -u
echo "================ Claude 隔离笼子防泄露体检 ================"
echo "1. 身份与环境："
echo "   - 主机名 (Hostname) : $(hostname)"
echo "   - 机器码 (machine-id): $(cat /etc/machine-id)"
echo "   - 时区 (Timezone)   : $(date '+%Y-%m-%d %H:%M:%S %Z (%z)')"
echo "   - 语言 (Locale)     : ${LANG:-$(locale | grep LANG=)}"
echo "   - 挂载隔离检查      : $(ls /mnt 2>/dev/null | grep -E '^[a-z]$' || echo 'OK（未挂载任何 C/D/E 整盘）')"
echo "   - 工作目录可见      : $(ls -A /home/claude/workspace 2>/dev/null | head -n 5 | tr '\n' ' ')"
echo ""
echo "2. 隧道与防火墙服务："
echo "   - 断网锁 (KillSwitch): $(systemctl is-active claude-cage-killswitch.service 2>/dev/null || echo inactive)"
echo "   - 代理隧道 (sing-box): $(systemctl is-active claude-cage-proxy.service 2>/dev/null || echo inactive)"
echo "   - 虚拟网卡 (tun0)    : $(ip -4 addr show tun0 2>/dev/null | grep -oE 'inet [0-9./]+' || echo '未启动')"
echo ""
echo "3. IPv6 封锁检查："
V6_FLAG="$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo unknown)"
if [[ "$V6_FLAG" == "1" ]]; then
  echo "   - IPv6 状态: 已彻底禁用 (disable_ipv6=1) [通过]"
else
  echo "   - IPv6 状态: 异常 ($V6_FLAG) [警告]"
fi
echo ""
echo "4. 出口 IP 与归属地实测（纯 IPv4）："
IP_INFO="$(curl -4 -sS --max-time 10 https://ipinfo.io/json 2>&1 || true)"
if echo "$IP_INFO" | grep -q '"ip"'; then
  IP_INFO="$IP_INFO" python3 - <<'PY'
import json, os
d = json.loads(os.environ["IP_INFO"])
print(f"   - 出口 IPv4 : {d.get('ip')}")
print(f"   - 城市/州   : {d.get('city')}, {d.get('region')}, {d.get('country')}")
print(f"   - 时区      : {d.get('timezone')}")
print(f"   - 运营商    : {d.get('org')}")
PY
else
  echo "   - [未能获取出口 IP]：$IP_INFO"
fi
echo ""
echo "5. DNS 防泄露检查："
echo "   - /etc/resolv.conf  : $(tr '\n' ' ' < /etc/resolv.conf)"
echo "=========================================================="
EOF
chmod +x /usr/local/bin/cage-healthcheck

chown -R "${CAGE_USER}:${CAGE_USER}" "/home/${CAGE_USER}"
echo "==> 初始化全部完成！请关闭 WSL 使 wsl.conf 生效，并填入真实节点配置。"
