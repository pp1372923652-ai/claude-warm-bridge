#!/usr/bin/env bash
# 在 WSL 2 Ubuntu 24.04 (claude-cage) 内以 root 运行：
# 编译安装 fcitx5 原生中译英模块，并部署无残影候选窗、离线翻译事件中心、无头采集服务与剪贴板暂存器。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> [1/5] 安装编译与运行时依赖"
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  cmake make g++ pkg-config libfcitx5core-dev libfcitx5utils-dev \
  python3-gi python3-dbus python3-cairo \
  gir1.2-gtk-3.0 gir1.2-gdkpixbuf-2.0 gir1.2-pango-1.0 gir1.2-atspi-2.0 \
  at-spi2-core fcitx5-module-kimpanel xclip

echo "==> [2/5] 编译并安装 fcitx5 原生中译英模块 libcageencommit.so"
g++ -std=c++17 -O2 -Wall -Wextra -fPIC -shared \
  "${SCRIPT_DIR}/fcitx5_cage_en_commit/cageencommit.cpp" \
  -o /usr/lib/x86_64-linux-gnu/fcitx5/libcageencommit.so \
  $(pkg-config --cflags --libs Fcitx5Core Fcitx5Utils)
install -m 644 "${SCRIPT_DIR}/fcitx5_cage_en_commit/cageencommit.conf" \
  /usr/share/fcitx5/addon/cageencommit.conf

echo "==> [3/5] 部署笼内核心守护脚本"
install -m 755 "${SCRIPT_DIR}/claude_ime_panel.py" /usr/local/bin/claude-ime-panel
install -m 755 "${SCRIPT_DIR}/cage_translator_daemon.py" /usr/local/bin/claude-cage-translator
install -m 755 "${SCRIPT_DIR}/cage_a11y_collector.py" /usr/local/bin/cage-a11y-collector
install -m 755 "${SCRIPT_DIR}/cage_clipboard_stage.py" /usr/local/bin/cage-clipboard-stage
install -m 755 "${SCRIPT_DIR}/setup_claude_ime.py" /usr/local/sbin/setup_claude_ime.py
install -m 755 "${SCRIPT_DIR}/render_singbox.py" /usr/local/sbin/render_singbox.py

echo "==> [4/5] 写入 systemd --user 托管服务（含原生 WatchdogSec=12s 看门狗）"
mkdir -p /etc/systemd/user /etc/systemd/user/default.target.wants

cat > /etc/systemd/user/claude-cage-ime-panel.service <<'EOF'
[Unit]
Description=Claude Warm Zero-Ghost IME Candidate Panel (Kimpanel)
ConditionUser=claude
After=dbus.service claude-cage-fcitx5.service
Wants=dbus.service claude-cage-fcitx5.service

[Service]
Type=simple
Environment=DISPLAY=:0
Environment=GDK_BACKEND=x11
Environment=LANG=en_US.UTF-8
Environment=LC_ALL=en_US.UTF-8
ExecStart=/usr/bin/python3 /usr/local/bin/claude-ime-panel
TimeoutStopSec=2
Restart=always
RestartSec=1

[Install]
WantedBy=default.target
EOF

cat > /etc/systemd/user/claude-cage-translator.service <<'EOF'
[Unit]
Description=Claude Cage Offline Bidirectional Translator & Event Hub
ConditionUser=claude
After=default.target

[Service]
Type=simple
Environment=DISPLAY=:0
Environment=LANG=en_US.UTF-8
Environment=LC_ALL=en_US.UTF-8
ExecStart=/usr/bin/python3 /usr/local/bin/claude-cage-translator
TimeoutStopSec=3
Restart=always
RestartSec=1

[Install]
WantedBy=default.target
EOF

cat > /etc/systemd/user/claude-cage-collector.service <<'EOF'
[Unit]
Description=Claude Cage Headless Deterministic A11y Collector (Zero-GTK)
ConditionUser=claude
After=dbus.service claude-cage-translator.service
Wants=claude-cage-translator.service

[Service]
Type=notify
WatchdogSec=12s
Environment=DISPLAY=:0
Environment=NO_AT_BRIDGE=1
Environment=LANG=en_US.UTF-8
Environment=LC_ALL=en_US.UTF-8
ExecStart=/usr/bin/python3 /usr/local/bin/cage-a11y-collector
TimeoutStopSec=2
Restart=always
RestartSec=0.5

[Install]
WantedBy=default.target
EOF

for svc in claude-cage-fcitx5 claude-cage-ime-panel claude-cage-translator claude-cage-collector; do
  ln -sf "/etc/systemd/user/${svc}.service" "/etc/systemd/user/default.target.wants/${svc}.service"
done

echo "==> [5/5] 写入标准 launch-claude-desktop 入口（启用只读无障碍树，零客户端修改）"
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
chmod 755 /usr/local/bin/launch-claude-desktop

mkdir -p /opt/claude-cage/llama /opt/claude-cage/models
chown -R claude:claude /opt/claude-cage

echo ""
echo "[OK] 双语与伴读组件部署完毕！请自行将以下离线推理文件放入 /opt/claude-cage/："
echo "  1. llama.cpp Linux 预编译包 -> /opt/claude-cage/llama/llama-server"
echo "  2. 翻译模型 Hy-MT3-1.8B-Q8_0.gguf（推荐近无损 8-bit，自动兼容 Q4_K_M）-> /opt/claude-cage/models/"
