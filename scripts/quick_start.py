#!/usr/bin/env python3
"""Claude 隔离版桌面零黑框一键直启（复用到位的隧道/隔离逻辑，零命令行黑框）。

- 若 Claude 已在运行：0.1 秒直接把 Claude 与暖风伴读一起拉到前台。
- 若未运行：静默完成「挂载工作区 -> 启动断网锁与加密隧道 -> 核验纯 IPv4 -> 拉起 Claude 与伴读窗」。
- 仅在节点未配置或隧道无法连通时，才弹出简明中文提示框。
"""

from __future__ import annotations

import ctypes
import pathlib
import subprocess
import sys
import time

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

import claude_reader_win as rwin  # noqa: E402
import control_center as cc  # noqa: E402

NO_WIN = subprocess.CREATE_NO_WINDOW


def alert(msg: str, title: str = "Claude 隔离版") -> None:
    try:
        ctypes.windll.user32.MessageBoxW(0, msg, title, 0x30)  # MB_ICONWARNING
    except Exception:
        pass


def main() -> None:
    # 1. 若窗口已在线，直接秒唤至前台（并顺带拉起/前置伴读窗）
    br = rwin.Win32Bridge()
    ch, rh = br.find_windows()
    if ch:
        if br.u32.IsIconic(ch):
            br.u32.ShowWindow(ch, br.SW_RESTORE)
        br.u32.SetForegroundWindow(ch)
        _, tr = cc.load_prefs()
        if tr.get("reader_autostart", True):
            if rh:
                br.bring_reader_front()
                br.u32.SetForegroundWindow(ch)
            else:
                cc.launch_win_reader()
        return

    # 2. 校验独享节点配置
    cfg = cc.load_node()
    if not cc.node_ready(cfg):
        alert("尚未填写独享节点配置，请先打开「Claude 隔离控制中心」完成配置后再启动。")
        return

    # 3. 静默走完标准防泄露启动流
    try:
        cc.mount_workspace()
        cc.sync_node_and_proxy()
        cc.fetch_exit_ip()
        ime, tr = cc.load_prefs()
        cc.sync_tr_to_wsl(tr, False)
        cc.run_wsl_b64(
            "mkdir -p /home/claude/.config/fcitx5/conf && cat > /home/claude/.config/fcitx5/conf/classicui.conf && chown claude:claude /home/claude/.config/fcitx5/conf/classicui.conf",
            f'Vertical Candidate List=False\nWheelForPaging=True\nFont="Noto Sans CJK SC {ime["font_size"]}"\nTheme={ime["theme"]}\nDarkTheme=claude-dark\nUseDarkTheme=False\nPerScreenDPI=True\n',
            "root",
            8,
        )
        subprocess.Popen(
            ["wsl.exe", "-d", cc.DISTRO, "-u", "claude", "--", "/usr/local/bin/launch-claude-desktop"],
            creationflags=NO_WIN,
        )
        if tr.get("reader_autostart", True):
            time.sleep(1.5)
            cc.launch_win_reader()
    except Exception as e:
        alert(f"未能启动 Claude 隔离版（断网保护已生效，未泄露真实 IP）：\n\n{e}")


if __name__ == "__main__":
    main()
