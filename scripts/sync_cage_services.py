#!/usr/bin/env python3
"""将宿主机 scripts/ 下的笼内核心服务与 C++ 输入法插件一键无感同步/编译到 claude-cage。

安全红线：
1. 全程走纯 ASCII Base64 stdin 管道，彻底杜绝 CRLF 换行符与 PowerShell 编码污染。
2. 严禁关闭或重启用户正在使用的 claude-desktop 窗口。
3. 更新 fcitx5 插件或配置前，严格先停 claude-cage-fcitx5.service 再写入再启动。
"""

from __future__ import annotations

import base64
import pathlib
import subprocess
import sys

DISTRO = "claude-cage"
SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent

LAUNCH_CLAUDE_SH = """#!/usr/bin/env bash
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
# 启动并等待 Claude 退出；退出后若已无运行中的 Claude 实例，自动停止采集服务并立即释放显存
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
"""

UNIT_FCITX5 = """[Unit]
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
"""

UNIT_IME_PANEL = """[Unit]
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
"""

UNIT_TRANSLATOR = """[Unit]
Description=Claude Cage Offline Bidirectional Translator Daemon
ConditionUser=claude
After=basic.target

[Service]
Type=simple
Environment=LANG=en_US.UTF-8
Environment=LC_ALL=en_US.UTF-8
ExecStart=/usr/bin/python3 /usr/local/bin/claude-cage-translator
TimeoutStopSec=3
Restart=always
RestartSec=1

[Install]
WantedBy=default.target
"""

UNIT_COLLECTOR = """[Unit]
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
"""


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def _b64(text: str) -> str:
    return base64.b64encode(_lf(text).encode("utf-8")).decode("ascii")


def is_cage_running() -> bool:
    p = subprocess.run(["wsl.exe", "-l", "-q", "--running"], capture_output=True, timeout=10)
    raw = p.stdout.decode("utf-16-le", "ignore") if b"\x00" in p.stdout else p.stdout.decode("utf-8", "ignore")
    return DISTRO in {ln.strip().lstrip("\ufeff") for ln in raw.splitlines() if ln.strip()}


def run_wsl_script(sh: str, timeout: int = 180) -> tuple[int, str, str]:
    b64 = _b64(sh)
    p = subprocess.run(
        ["wsl.exe", "-d", DISTRO, "-u", "root", "--", "bash", "-c", "base64 -d | bash"],
        input=b64.encode("ascii"),
        capture_output=True,
        timeout=timeout,
    )
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def has_build_toolchain() -> bool:
    check_sh = (
        "(command -v g++ >/dev/null 2>&1 || command -v clang++ >/dev/null 2>&1) && "
        "(command -v make >/dev/null 2>&1 || command -v ninja >/dev/null 2>&1) && "
        "dpkg -s libfcitx5core-dev libfcitx5utils-dev >/dev/null 2>&1 && echo TOOLCHAIN_OK"
    )
    rc, out, _ = run_wsl_script(check_sh, timeout=15)
    return rc == 0 and "TOOLCHAIN_OK" in out


def ensure_build_toolchain() -> None:
    if has_build_toolchain():
        return
    print("[INFO] 笼内缺少 fcitx5 C++ 编译工具链，正在通过独享加密隧道自动补齐...")
    sys.path.insert(0, str(SCRIPTS_DIR))
    import control_center as cc
    cc.sync_node_and_proxy(force_restart=False)
    install_sh = (
        "set -euo pipefail\n"
        "export DEBIAN_FRONTEND=noninteractive\n"
        "apt-get update -q\n"
        "apt-get install -y --no-install-recommends g++ make cmake pkg-config libfcitx5core-dev libfcitx5utils-dev\n"
        "apt-get clean\n"
    )
    rc, out, err = run_wsl_script(install_sh, timeout=240)
    if rc != 0:
        raise RuntimeError(f"补齐编译工具链失败:\n{out}\n{err}")


def sync_all(keep_state: bool = True) -> None:
    was_running = is_cage_running()
    ensure_build_toolchain()

    files_to_push: list[tuple[str, str, str]] = [
        ("/usr/local/bin/claude-cage-translator", (SCRIPTS_DIR / "cage_translator_daemon.py").read_text("utf-8"), "755"),
        ("/usr/local/bin/cage-a11y-collector", (SCRIPTS_DIR / "cage_a11y_collector.py").read_text("utf-8"), "755"),
        ("/usr/local/bin/claude-ime-panel", (SCRIPTS_DIR / "claude_ime_panel.py").read_text("utf-8"), "755"),
        ("/usr/local/bin/cage-clipboard-stage", (SCRIPTS_DIR / "cage_clipboard_stage.py").read_text("utf-8"), "755"),
        ("/usr/local/sbin/setup_claude_ime.py", (SCRIPTS_DIR / "setup_claude_ime.py").read_text("utf-8"), "755"),
        ("/usr/local/sbin/render_singbox.py", (SCRIPTS_DIR / "render_singbox.py").read_text("utf-8"), "755"),
        ("/usr/local/bin/launch-claude-desktop", LAUNCH_CLAUDE_SH, "755"),
        ("/etc/systemd/user/claude-cage-fcitx5.service", UNIT_FCITX5, "644"),
        ("/etc/systemd/user/claude-cage-ime-panel.service", UNIT_IME_PANEL, "644"),
        ("/etc/systemd/user/claude-cage-translator.service", UNIT_TRANSLATOR, "644"),
        ("/etc/systemd/user/claude-cage-collector.service", UNIT_COLLECTOR, "644"),
        ("/tmp/build_cageencommit/CMakeLists.txt", (SCRIPTS_DIR / "fcitx5_cage_en_commit" / "CMakeLists.txt").read_text("utf-8"), "644"),
        ("/tmp/build_cageencommit/cageencommit.conf", (SCRIPTS_DIR / "fcitx5_cage_en_commit" / "cageencommit.conf").read_text("utf-8"), "644"),
        ("/tmp/build_cageencommit/cageencommit.cpp", (SCRIPTS_DIR / "fcitx5_cage_en_commit" / "cageencommit.cpp").read_text("utf-8"), "644"),
    ]

    cmds = [
        "set -euo pipefail",
        "rm -rf /tmp/build_cageencommit && mkdir -p /tmp/build_cageencommit /etc/systemd/user/default.target.wants /home/claude/.config/claude-cage",
        # 清理已退役的 WSLg 旧伴读窗残留
        "rm -f /etc/systemd/user/claude-cage-reader.service /etc/systemd/user/default.target.wants/claude-cage-reader.service /usr/local/bin/claude-reader-panel",
    ]
    glossary_src = SCRIPTS_DIR.parent / "config" / "glossary.json"
    if glossary_src.exists():
        cmds.append(
            f"printf '%s' '{_b64(glossary_src.read_text('utf-8-sig'))}' | base64 -d > /home/claude/.config/claude-cage/glossary.json && "
            "chown claude:claude /home/claude/.config/claude-cage/glossary.json && chmod 644 /home/claude/.config/claude-cage/glossary.json"
        )
    for dest, content, mode in files_to_push:
        cmds.append(f"printf '%s' '{_b64(content)}' | base64 -d > '{dest}' && chmod {mode} '{dest}'")

    cmds.extend([
        "for u in claude-cage-fcitx5.service claude-cage-ime-panel.service claude-cage-translator.service claude-cage-collector.service; do "
        "  ln -sf \"/etc/systemd/user/$u\" \"/etc/systemd/user/default.target.wants/$u\"; "
        "done",
        # 编译 C++ 攒句转英模块（自适应 Unix Makefiles 或 Ninja）
        "GEN_ARG=''; if ! command -v make >/dev/null 2>&1 && command -v ninja >/dev/null 2>&1; then GEN_ARG='-G Ninja'; fi",
        "cd /tmp/build_cageencommit && cmake -B build $GEN_ARG -DCMAKE_BUILD_TYPE=Release >/dev/null && cmake --build build -j\"$(nproc)\" >/dev/null",
        # 按红线：若 claude 用户会话在线，先停 fcitx5 再替换 .so，随后热重载守护服务（绝不触碰 claude-desktop）
        "UID_C=$(id -u claude)",
        "if [ -S \"/run/user/${UID_C}/bus\" ]; then "
        "  su - claude -c \"export XDG_RUNTIME_DIR=/run/user/${UID_C}; export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${UID_C}/bus; "
        "    systemctl --user stop claude-cage-fcitx5.service claude-cage-ime-panel.service 2>/dev/null || true\"; "
        "fi",
        "install -D -m 755 /tmp/build_cageencommit/build/libcageencommit.so /usr/lib/x86_64-linux-gnu/fcitx5/libcageencommit.so",
        "install -D -m 644 /tmp/build_cageencommit/cageencommit.conf /usr/share/fcitx5/addon/cageencommit.conf",
        "rm -rf /tmp/build_cageencommit",
        "CLAUDE_UP=$(pgrep -u claude -x claude-desktop | wc -l || true)",
        "echo \"CLAUDE_PROCS=${CLAUDE_UP}\"",
        "if [ -S \"/run/user/${UID_C}/bus\" ]; then "
        "  su - claude -c \"export XDG_RUNTIME_DIR=/run/user/${UID_C}; export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${UID_C}/bus; "
        "    systemctl --user daemon-reload; "
        "    systemctl --user restart claude-cage-translator.service claude-cage-fcitx5.service claude-cage-ime-panel.service; "
        "    if [ ${CLAUDE_UP} -gt 0 ]; then systemctl --user restart claude-cage-collector.service; fi\"; "
        "fi",
        "echo '[OK] 笼内核心服务与 libcageencommit.so 已同步更新完成'",
    ])

    rc, out, err = run_wsl_script("\n".join(cmds))
    if out.strip():
        print(out.strip())
    if rc != 0:
        if err.strip():
            print(err.strip(), file=sys.stderr)
        raise SystemExit(rc)

    # 若同步前笼子处于完全关闭态且里面没有运行 Claude，则还原为休眠 0 内存态
    if keep_state and (not was_running) and ("CLAUDE_PROCS=0" in out):
        subprocess.run(["wsl.exe", "--terminate", DISTRO], capture_output=True, timeout=15)
        print("[OK] 笼子已恢复静默休眠态（0 内存常驻）")


if __name__ == "__main__":
    sync_all(keep_state="--keep-open" not in sys.argv)
