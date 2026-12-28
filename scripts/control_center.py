#!/usr/bin/env python3
"""Claude 隔离控制中心本地轻量服务（仅监听 127.0.0.1，关闭窗口零常驻自动退出）。

- Windows 原生 API 零子进程探测 vmmemWSL 存活与内存；内存吃紧时自动静默清理文件缓存。
- 改皮肤/字号 0.05 秒无感热写入不重启输入法；改快捷键才热重载 fcitx5。
- 通过 Windows EnumWindows 监测控制中心窗口，最小化放多久都不掉线、真正关窗 2 秒内归零退出。
"""

import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DISTRO = "claude-cage"
SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
BASE_DIR = SCRIPTS_DIR.parent
UI_HTML = SCRIPTS_DIR / "ui" / "index.html"
NODE_FILE = BASE_DIR / "config" / "node.json"
PREFS_FILE = BASE_DIR / "config" / "ime_prefs.json"
GLOSSARY_FILE = BASE_DIR / "config" / "glossary.json"
WORKSPACE_DIR = BASE_DIR / "workspace"
RENDER_PY = SCRIPTS_DIR / "render_singbox.py"
SETUP_IME_PY = SCRIPTS_DIR / "setup_claude_ime.py"
READER_WIN_PY = SCRIPTS_DIR / "claude_reader_win.py"
CC_STATE_FILE = SCRIPTS_DIR / ".cc_instance.json"
WSLCONFIG_FILE = pathlib.Path.home() / ".wslconfig"

TOKEN = secrets.token_urlsafe(24)
LAST_HEARTBEAT = time.monotonic()
SHUTDOWN_EVENT = threading.Event()
SHUTDOWN_IN_PROGRESS = threading.Event()
SHUTDOWN_COOLDOWN_UNTIL = 0.0
LAST_AUTO_DROP = 0.0
EXIT_IP = {"ip": "", "city": "", "region": "", "country": "", "org": ""}
UPDATE_CACHE = {"installed": "", "latest": "", "has_update": False, "checked": False}
NO_WIN = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

DEF_IME = {"theme": "auto", "font_size": "10.5", "hotkey": "Alt+space"}
DEF_TR = {"en_commit_enabled": True, "en_style": "natural", "device_mode": "gpu", "idle_unload_sec": 300, "reader_autostart": True, "reader_auto_translate": True}


def run_cmd(args: list[str], timeout: int = 30) -> tuple[int, str, str]:
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, creationflags=NO_WIN)
    return p.returncode, p.stdout, p.stderr


def run_wsl_b64(linux_cmd: str, payload: str, user: str = "root", timeout: int = 30) -> tuple[int, str, str]:
    b64 = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    return run_cmd(["wsl.exe", "-d", DISTRO, "-u", user, "--", "bash", "-lc", f"printf '%s' '{b64}' | base64 -d | {{ {linux_cmd}; }}"], timeout=timeout)


def _find_vmmem_native() -> tuple[bool, str, int]:
    """用 Windows 原生 Toolhelp32 API 零子进程查找 vmmemWSL 进程名与 PID，并尝试直接读取内存。"""
    if os.name != "nt":
        return False, "", 0

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)), ("th32ModuleID", wt.DWORD),
            ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG),
            ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260),
        ]

    class PMC(ctypes.Structure):
        _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD)] + [(f"f{i}", ctypes.c_size_t) for i in range(8)]

    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    if snap in (0, -1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
        return False, "", 0
    try:
        pe = PROCESSENTRY32W(dwSize=ctypes.sizeof(PROCESSENTRY32W))
        if k32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                name = pe.szExeFile
                if "vmmem" in name.lower():
                    mem_mb = 0
                    h = k32.OpenProcess(0x1000, False, pe.th32ProcessID)  # PROCESS_QUERY_LIMITED_INFORMATION
                    if h:
                        try:
                            pmc = PMC(cb=ctypes.sizeof(PMC))
                            if ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                                mem_mb = round(pmc.f1 / (1024 * 1024))  # WorkingSetSize
                        finally:
                            k32.CloseHandle(h)
                    return True, name, mem_mb
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        k32.CloseHandle(snap)
    return False, "", 0


def get_wsl_mem() -> dict:
    running, img_name, mem_mb = _find_vmmem_native()
    # 仅在进程确实运行但受系统 PPL 保护读不到工作集时，才用精确进程名查一次 tasklist
    if running and mem_mb == 0 and img_name:
        try:
            rc, out, _ = run_cmd(["tasklist", "/FI", f"IMAGENAME eq {img_name}", "/FO", "CSV", "/NH"], timeout=4)
            if rc == 0 and (m := re.search(r'"([\d,]+)\s*K"', out, re.IGNORECASE)):
                mem_mb = round(int(m.group(1).replace(",", "")) / 1024)
        except Exception:
            pass
    limit_gb = 3.0
    if WSLCONFIG_FILE.exists():
        if m := re.search(r"(?im)^\s*memory\s*=\s*(\d+(?:\.\d+)?)\s*GB", WSLCONFIG_FILE.read_text("utf-8", "ignore")):
            limit_gb = float(m.group(1))
    return {"running": running, "mem_mb": mem_mb, "limit_gb": limit_gb}


def load_prefs() -> tuple[dict, dict]:
    ime, tr = dict(DEF_IME), dict(DEF_TR)
    if PREFS_FILE.exists():
        try:
            d = json.loads(PREFS_FILE.read_text("utf-8-sig"))
            for k in DEF_IME:
                if k in d:
                    ime[k] = d[k]
            if isinstance(d.get("translate"), dict):
                for k in DEF_TR:
                    if k in d["translate"]:
                        tr[k] = d["translate"][k]
        except Exception:
            pass
    return ime, tr


def save_prefs(ime_upd: dict | None = None, tr_upd: dict | None = None) -> tuple[dict, dict]:
    ime, tr = load_prefs()
    if ime_upd:
        ime.update({k: v for k, v in ime_upd.items() if k in DEF_IME})
    if tr_upd:
        tr.update({k: v for k, v in tr_upd.items() if k in DEF_TR})
    PREFS_FILE.parent.mkdir(parents=True, exist_ok=True)
    PREFS_FILE.write_text(json.dumps({**ime, "v2_font": True, "translate": tr}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return ime, tr


def sync_tr_to_wsl(tr: dict, notify: bool = True) -> bool:
    payload = json.dumps(tr, indent=2, ensure_ascii=False) + "\n"
    rc, _, _ = run_wsl_b64("mkdir -p /home/claude/.config/claude-cage && cat > /home/claude/.config/claude-cage/translate_prefs.json && chown -R claude:claude /home/claude/.config/claude-cage", payload, "root", 15)
    if rc == 0 and notify:
        run_wsl_b64("curl -sS --max-time 3 -X POST http://127.0.0.1:18765/prefs -H 'Content-Type: application/json' --data-binary @- >/dev/null 2>&1 || true", payload, "claude", 8)
    return rc == 0


def sync_all_prefs_to_wsl(ime: dict, tr: dict) -> bool:
    """单次跨 WSL 调用同时写入翻译偏好与输入法外观字号，减少启动期子进程往返开销。"""
    tr_b64 = base64.b64encode((json.dumps(tr, indent=2, ensure_ascii=False) + "\n").encode("utf-8")).decode("ascii")
    ui_conf = (
        "Vertical Candidate List=False\nWheelForPaging=True\n"
        f'Font="Noto Sans CJK SC {ime["font_size"]}"\nTheme={ime["theme"]}\n'
        "DarkTheme=claude-dark\nUseDarkTheme=False\nPerScreenDPI=True\n"
    )
    ui_b64 = base64.b64encode(ui_conf.encode("utf-8")).decode("ascii")
    extra_glos = ""
    if GLOSSARY_FILE.exists():
        gl_b64 = base64.b64encode(GLOSSARY_FILE.read_text("utf-8-sig").encode("utf-8")).decode("ascii")
        extra_glos = f"printf '%s' '{gl_b64}' | base64 -d > /home/claude/.config/claude-cage/glossary.json && "
    sh = (
        "mkdir -p /home/claude/.config/claude-cage /home/claude/.config/fcitx5/conf && "
        f"printf '%s' '{tr_b64}' | base64 -d > /home/claude/.config/claude-cage/translate_prefs.json && "
        f"{extra_glos}"
        f"printf '%s' '{ui_b64}' | base64 -d > /home/claude/.config/fcitx5/conf/classicui.conf && "
        "chown -R claude:claude /home/claude/.config/claude-cage /home/claude/.config/fcitx5/conf"
    )
    rc, _, _ = run_wsl_b64("bash", sh, "root", 12)
    return rc == 0


def load_node() -> dict:
    return json.loads(NODE_FILE.read_text("utf-8-sig")) if NODE_FILE.exists() else {}


def node_ready(cfg: dict) -> bool:
    return all(str(cfg.get(k, "")).strip() and not any(p in str(cfg.get(k, "")) for p in ("请填写", "YOUR_", "REPLACE_")) for k in ("server", "uuid", "server_name", "public_key"))


def is_distro_running() -> bool:
    try:
        p = subprocess.run(["wsl.exe", "-l", "-q", "--running"], capture_output=True, timeout=5, creationflags=NO_WIN)
        if p.returncode != 0:
            return False
        txt = p.stdout.decode("utf-16-le", "ignore") if b"\x00" in p.stdout else p.stdout.decode("utf-8", "ignore")
        return DISTRO in {ln.strip().lstrip("\ufeff") for ln in txt.splitlines() if ln.strip()}
    except Exception:
        return False


def get_status(probe_wsl: bool = True) -> dict:
    global LAST_AUTO_DROP
    mem, node = get_wsl_mem(), load_node()
    ime, tr = load_prefs()
    in_guard = SHUTDOWN_IN_PROGRESS.is_set() or (time.monotonic() < SHUTDOWN_COOLDOWN_UNTIL)
    active = bool(probe_wsl and mem["running"] and not in_guard and is_distro_running())

    claude_up = proxy_up = ks_up = im_up = False
    real_mb = cache_mb = 0
    tr_st = {"model_loaded": False, "running_device": None, "vram_used_mb": 0, "vram_total_mb": 0, "idle_left_sec": 0}

    if active:
        sh = (
            "echo KS=$(systemctl is-active claude-cage-killswitch.service 2>/dev/null || echo off);"
            "echo PX=$(systemctl is-active claude-cage-proxy.service 2>/dev/null || echo off);"
            "pgrep -u claude -x claude-desktop >/dev/null 2>&1 && echo CD=1 || echo CD=0;"
            "pgrep -u claude -x fcitx5 >/dev/null 2>&1 && echo IM=1 || echo IM=0;"
            "echo VER=$(dpkg-query -W -f='${Version}' claude-desktop 2>/dev/null || true);"
            "echo TR=$(curl -sS --max-time 1 http://127.0.0.1:18765/health 2>/dev/null | tr -d '\\r\\n' || true);"
            "awk '/^MemTotal:/{t=$2}/^MemAvailable:/{a=$2}/^Buffers:/{b=$2}/^Cached:/{c=$2}/^SReclaimable:/{s=$2}END{printf \"REAL=%d\\nCACHE=%d\\n\",(t>a?t-a:0),b+c+s}' /proc/meminfo"
        )
        rc, out, _ = run_wsl_b64("bash", sh, "root", 6)
        if rc == 0:
            ks_up, proxy_up = "KS=active" in out, "PX=active" in out
            claude_up, im_up = "CD=1" in out, "IM=1" in out
            if m := re.search(r"(?m)^VER=([^\r\n]+)$", out):
                UPDATE_CACHE["installed"] = m.group(1).strip()
            if m := re.search(r"(?m)^TR=(\{[^\r\n]+\})$", out):
                try:
                    td = json.loads(m.group(1))
                    tr_st.update({k: td[k] for k in tr_st if k in td})
                except Exception:
                    pass
            if m := re.search(r"(?m)^REAL=(\d+)$", out):
                real_mb = round(int(m.group(1)) / 1024)
            if m := re.search(r"(?m)^CACHE=(\d+)$", out):
                cache_mb = round(int(m.group(1)) / 1024)

            # 内存吃紧且存在大量可回收文件缓存时，系统自动静默清理，无需用户操心
            if cache_mb >= 500 and mem["mem_mb"] >= mem["limit_gb"] * 1024 * 0.78 and time.monotonic() - LAST_AUTO_DROP > 180:
                LAST_AUTO_DROP = time.monotonic()
                threading.Thread(target=lambda: run_wsl_b64("bash", "sync && echo 3 > /proc/sys/vm/drop_caches", "root", 12), daemon=True).start()
    else:
        EXIT_IP.update({"ip": "", "city": "", "region": "", "country": "", "org": ""})

    return {
        "wsl_running": active, "mem_mb": mem["mem_mb"] if active else 0,
        "mem_real_mb": real_mb if active else 0, "mem_cache_mb": cache_mb if active else 0,
        "limit_gb": mem["limit_gb"], "claude_running": claude_up, "proxy_active": proxy_up,
        "killswitch_active": ks_up, "fcitx_active": im_up, "node_ready": node_ready(node),
        "region_hint": node.get("expected_region_hint", "US (Configured Node)"),
        "exit_ip": EXIT_IP["ip"], "exit_city": EXIT_IP["city"], "exit_region": EXIT_IP["region"],
        "update": dict(UPDATE_CACHE), "ime": ime, "translate": tr,
        "translator_status": tr_st, "workspace_dir": str(WORKSPACE_DIR),
    }


def mount_workspace() -> None:
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    rc, _, err = run_wsl_b64("/usr/local/sbin/cage-mount-workspace", str(WORKSPACE_DIR), "root", 20)
    if rc != 0:
        raise RuntimeError(f"挂载工作目录失败: {err.strip()}")


def sync_node_and_proxy(force_restart: bool = False) -> None:
    node_raw = NODE_FILE.read_text("utf-8-sig")
    render_raw = RENDER_PY.read_text("utf-8").replace("\r\n", "\n")
    node_sha = hashlib.sha256(node_raw.encode("utf-8")).hexdigest()

    if not force_restart:
        probe_sh = (
            "CUR_SHA=$(sha256sum /etc/claude-cage/node.json 2>/dev/null | awk '{print $1}');"
            "[ \"$CUR_SHA\" = \"" + node_sha + "\" ] && "
            "[ -s /etc/sing-box/config.json ] && "
            "systemctl is-active --quiet claude-cage-killswitch.service && "
            "systemctl is-active --quiet claude-cage-proxy.service && "
            "ip -4 addr show tun0 2>/dev/null | grep -q 'inet ' && echo READY"
        )
        rc_p, out_p, _ = run_wsl_b64("bash", probe_sh, "root", 6)
        if rc_p == 0 and "READY" in out_p:
            return

    rc, _, err = run_wsl_b64("mkdir -p /etc/claude-cage && cat > /etc/claude-cage/node.json && chmod 600 /etc/claude-cage/node.json", node_raw, "root")
    if rc != 0:
        raise RuntimeError(f"同步节点配置失败: {err.strip()}")
    rc, _, err = run_wsl_b64("cat > /usr/local/sbin/render_singbox.py && chmod 755 /usr/local/sbin/render_singbox.py", render_raw, "root")
    if rc != 0:
        raise RuntimeError(f"同步配置脚本失败: {err.strip()}")
    rc, out, err = run_cmd(["wsl.exe", "-d", DISTRO, "-u", "root", "--", "python3", "/usr/local/sbin/render_singbox.py"], 20)
    if rc != 0:
        raise RuntimeError((out + "\n" + err).strip() or "节点配置校验未通过")
    boot_sh = (
        "systemctl start claude-cage-killswitch.service && "
        "systemctl restart claude-cage-proxy.service && "
        "for _ in $(seq 1 18); do "
        "  if systemctl is-active --quiet claude-cage-proxy.service && ip -4 addr show tun0 2>/dev/null | grep -q 'inet '; then exit 0; fi; "
        "  sleep 0.15; "
        "done; "
        "systemctl is-active --quiet claude-cage-proxy.service"
    )
    rc, _, err = run_wsl_b64("bash", boot_sh, "root", 20)
    if rc != 0:
        raise RuntimeError(f"加密隧道启动失败: {err.strip()}")


def parse_exit_ip_output(raw: str) -> dict | None:
    """解析多源出口 IPv4 探测输出（兼容 ipinfo JSON、Cloudflare cdn-cgi/trace 与纯文本 IPv4）。"""
    s = (raw or "").strip()
    if not s:
        return None
    if s.startswith("{") and '"ip"' in s:
        try:
            d = json.loads(s)
            ip = str(d.get("ip", "")).strip()
            if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", ip):
                return {
                    "ip": ip,
                    "city": str(d.get("city", "")),
                    "region": str(d.get("region", "")),
                    "country": str(d.get("country", "")),
                    "org": str(d.get("org", "")),
                    "timezone": str(d.get("timezone", "")),
                }
        except Exception:
            pass
    kv = dict(ln.split("=", 1) for ln in s.splitlines() if "=" in ln)
    if ip := kv.get("ip", "").strip():
        if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", ip):
            loc = kv.get("loc", "").strip()
            return {"ip": ip, "city": "", "region": loc, "country": loc, "org": kv.get("colo", ""), "timezone": ""}
    if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", s):
        return {"ip": s, "city": "", "region": "", "country": "", "org": "", "timezone": ""}
    return None


def fetch_exit_ip() -> dict:
    probe_sh = (
        "OUT=$(curl -4 -fsSL --connect-timeout 3 --max-time 4 https://ipinfo.io/json 2>/dev/null || true)\n"
        "if printf '%s' \"$OUT\" | grep -q '\"ip\"'; then printf '%s' \"$OUT\"; exit 0; fi\n"
        "OUT=$(curl -4 -fsSL --connect-timeout 2.5 --max-time 3.5 https://1.1.1.1/cdn-cgi/trace 2>/dev/null || true)\n"
        "if printf '%s' \"$OUT\" | grep -q '^ip='; then printf '%s' \"$OUT\"; exit 0; fi\n"
        "curl -4 -fsSL --connect-timeout 2.5 --max-time 3.5 https://api.ipify.org"
    )
    rc, out, err = run_wsl_b64("bash", probe_sh, "claude", 15)
    d = parse_exit_ip_output(out) if rc == 0 else None
    if not d:
        raise RuntimeError(f"隧道未能连通外网（断网保护已生效，未泄露真实 IP）: {err.strip()}")
    EXIT_IP.update({k: d.get(k, "") for k in EXIT_IP})
    return d


def check_update(passive: bool = False) -> dict:
    mem = get_wsl_mem()
    if passive and not mem["running"]:
        return {"ok": True, "skipped": True, **UPDATE_CACHE}
    if not node_ready(load_node()):
        raise RuntimeError("请先填写独享节点配置后再检查更新")
    if not mem["running"] or run_cmd(["wsl.exe", "-d", DISTRO, "-u", "root", "--", "systemctl", "is-active", "claude-cage-proxy.service"], 6)[0] != 0:
        sync_node_and_proxy()
    sh = (
        "INST=$(dpkg-query -W -f='${Version}' claude-desktop 2>/dev/null || true)\n"
        "LATEST=$(curl -4 -fsSL --max-time 12 https://downloads.claude.ai/claude-desktop/apt/stable/dists/stable/main/binary-amd64/Packages | awk '/^Version:/{print $2}' | sort -V | tail -n 1)\n"
        "HAS=0; [ -n \"$INST\" ] && [ -n \"$LATEST\" ] && dpkg --compare-versions \"$LATEST\" gt \"$INST\" && HAS=1\n"
        "echo INST=$INST; echo LATEST=$LATEST; echo HAS=$HAS"
    )
    rc, out, err = run_wsl_b64("bash", sh, "claude", 20)
    if rc != 0:
        raise RuntimeError(f"检查更新失败（断网保护未泄露）：{err.strip()}")
    kv = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
    if not kv.get("LATEST", "").strip():
        raise RuntimeError("暂未能从官方源读取最新版本，请稍后再试")
    UPDATE_CACHE.update({"installed": kv.get("INST", "").strip(), "latest": kv["LATEST"].strip(), "has_update": kv.get("HAS") == "1", "checked": True})
    return {"ok": True, "skipped": False, **UPDATE_CACHE}


def launch_win_reader() -> bool:
    """在 Windows 原生桌面拉起（或唤前）贴边暖风伴读窗。"""
    if not READER_WIN_PY.exists():
        return False
    py_exe = pathlib.Path(sys.executable)
    pyw = py_exe.with_name("pythonw.exe")
    exe = str(pyw if pyw.exists() else py_exe)
    subprocess.Popen([exe, str(READER_WIN_PY)], creationflags=NO_WIN)
    return True


def apply_ime(theme: str, font_size: str, hotkey: str) -> dict:
    old_ime, _ = load_prefs()
    ime, _ = save_prefs(ime_upd={"theme": theme, "font_size": font_size, "hotkey": hotkey})
    running = get_wsl_mem()["running"] and is_distro_running()
    if not running:
        return {"ok": True, "prefs": ime, "live_reloaded": False}

    # 仅改皮肤或字号时：0.05 秒无感更新 classicui.conf，绝不重启 fcitx5、绝不打断打字！
    if hotkey == old_ime.get("hotkey"):
        conf = (
            "Vertical Candidate List=False\nWheelForPaging=True\n"
            f'Font="Noto Sans CJK SC {font_size}"\nTheme={theme}\nDarkTheme=claude-dark\nUseDarkTheme=False\nPerScreenDPI=True\n'
        )
        rc, _, _ = run_wsl_b64("mkdir -p /home/claude/.config/fcitx5/conf && cat > /home/claude/.config/fcitx5/conf/classicui.conf && chown claude:claude /home/claude/.config/fcitx5/conf/classicui.conf", conf, "root", 8)
        return {"ok": rc == 0, "prefs": ime, "live_reloaded": rc == 0}

    # 修改快捷键时才最小化重载 fcitx5
    run_wsl_b64("cat > /usr/local/sbin/setup_claude_ime.py && chmod 755 /usr/local/sbin/setup_claude_ime.py", SETUP_IME_PY.read_text("utf-8").replace("\r\n", "\n"), "root", 15)
    sh = (
        "su - claude -c 'export XDG_RUNTIME_DIR=/run/user/$(id -u); export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus; systemctl --user stop claude-cage-fcitx5.service 2>/dev/null || true'\n"
        f"python3 /usr/local/sbin/setup_claude_ime.py --theme {theme} --font-size {font_size} --hotkey {hotkey}\n"
        "chown -R claude:claude /home/claude/.config/fcitx5\n"
        "su - claude -c 'export XDG_RUNTIME_DIR=/run/user/$(id -u); export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus; systemctl --user start claude-cage-fcitx5.service claude-cage-ime-panel.service'"
    )
    rc, out, err = run_wsl_b64("bash", sh, "root", 20)
    if rc != 0:
        raise RuntimeError((out + "\n" + err).strip())
    return {"ok": True, "prefs": ime, "live_reloaded": True}


class ControlHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_a): return

    def _auth(self) -> bool:
        q = parse_qs(urlparse(self.path).query).get("token", [""])[0]
        return secrets.compare_digest(q, TOKEN) or secrets.compare_digest(self.headers.get("X-Cage-Token", ""), TOKEN)

    def _json(self, data: dict, code: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

    def _begin_sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

    def _sse(self, ev: str, data: dict) -> None:
        self.wfile.write(f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.flush()

    def do_GET(self):
        global LAST_HEARTBEAT
        LAST_HEARTBEAT = time.monotonic()
        p = urlparse(self.path)
        if p.path == "/":
            if not self._auth():
                return self.send_error(HTTPStatus.FORBIDDEN)
            ime, _ = load_prefs()
            init_t = "dark" if ime.get("theme") == "claude-dark" else "light"
            raw = UI_HTML.read_text("utf-8").replace("__CAGE_TOKEN__", TOKEN).replace("__INIT_THEME__", init_t).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(raw)

        if not self._auth():
            return self._json({"error": "unauthorized"}, 403)
        if p.path == "/api/status":
            return self._json(get_status())
        if p.path == "/api/node":
            cfg = load_node()
            return self._json({"node": cfg, "ready": node_ready(cfg)})
        if p.path == "/api/update/check":
            try:
                return self._json(check_update(passive=parse_qs(p.query).get("passive", ["0"])[0] == "1"))
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
        if p.path == "/api/events/start":
            return self._sse_start()
        if p.path == "/api/events/update":
            return self._sse_update()
        if p.path == "/api/events/healthcheck":
            return self._sse_healthcheck()
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        global LAST_HEARTBEAT, SHUTDOWN_COOLDOWN_UNTIL
        LAST_HEARTBEAT = time.monotonic()
        if not self._auth():
            return self._json({"error": "unauthorized"}, 403)
        path = urlparse(self.path).path

        if path == "/api/ping":
            return self._json({"ok": True})
        if path == "/api/focus":
            return self._json({"ok": bring_control_window_front()})
        if path == "/api/bye":
            self._json({"ok": True})
            try:
                if CC_STATE_FILE.exists():
                    CC_STATE_FILE.unlink()
            except OSError:
                pass
            return threading.Timer(0.6, SHUTDOWN_EVENT.set).start()
        if path == "/api/open-workspace":
            WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(["explorer.exe", str(WORKSPACE_DIR)], creationflags=NO_WIN)
            return self._json({"ok": True})
        if path == "/api/shutdown":
            SHUTDOWN_IN_PROGRESS.set()
            SHUTDOWN_COOLDOWN_UNTIL = time.monotonic() + 12.0
            try:
                for cmd, to in ((["wsl.exe", "--terminate", DISTRO], 10), (["wsl.exe", "--shutdown"], 20)):
                    try:
                        run_cmd(cmd, to)
                    except Exception:
                        pass
                dl = time.monotonic() + 10.0
                while time.monotonic() < dl and get_wsl_mem()["running"]:
                    time.sleep(0.3)
                if get_wsl_mem()["running"]:
                    try:
                        run_cmd(["wsl.exe", "--shutdown"], 10)
                        time.sleep(1.0)
                    except Exception:
                        pass
                if not get_wsl_mem()["running"]:
                    EXIT_IP.update({k: "" for k in EXIT_IP})
                    SHUTDOWN_COOLDOWN_UNTIL = time.monotonic() + 3.0
                    return self._json({"ok": True, "status": get_status(probe_wsl=False)})
                SHUTDOWN_COOLDOWN_UNTIL = 0.0
                return self._json({"ok": False, "error": "虚拟机暂未完全退出，请稍后再试", "status": get_status()})
            finally:
                SHUTDOWN_IN_PROGRESS.clear()
        if path == "/api/drop-cache":
            try:
                before = get_wsl_mem()["mem_mb"]
                if before > 0:
                    run_wsl_b64("bash", "sync && echo 3 > /proc/sys/vm/drop_caches", "root", 15)
                    time.sleep(1.0)
                st = get_status()
                return self._json({"ok": True, "freed_mb": max(0, before - st["mem_mb"]), "status": st})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
        if path == "/api/ime":
            try:
                b = self._body()
                theme, fs, hk = b.get("theme", "auto"), str(b.get("font_size", "10.5")), b.get("hotkey", "Alt+space")
                if theme not in ("auto", "claude-light", "claude-dark") or fs not in ("9.5", "10.5", "11.5") or hk not in ("Alt+space", "Control+semicolon", "Control+space"):
                    raise ValueError("参数超出支持范围")
                return self._json(apply_ime(theme, fs, hk))
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 400)
        if path == "/api/translate/prefs":
            try:
                b = self._body()
                upd = {}
                if "en_commit_enabled" in b: upd["en_commit_enabled"] = bool(b["en_commit_enabled"])
                if "reader_autostart" in b: upd["reader_autostart"] = bool(b["reader_autostart"])
                if "en_style" in b and b["en_style"] in ("natural", "casual", "formal"): upd["en_style"] = b["en_style"]
                if "device_mode" in b and b["device_mode"] in ("gpu", "cpu"): upd["device_mode"] = b["device_mode"]
                if "idle_unload_sec" in b: upd["idle_unload_sec"] = max(60, min(3600, int(b["idle_unload_sec"])))
                _, saved = save_prefs(tr_upd=upd)
                synced = sync_tr_to_wsl(saved, True) if (get_wsl_mem()["running"] and is_distro_running()) else False
                return self._json({"ok": True, "prefs": saved, "live_synced": synced, "status": get_status()})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 400)
        if path == "/api/translate/unload":
            try:
                if not (get_wsl_mem()["running"] and is_distro_running()):
                    return self._json({"ok": True, "unloaded": False, "status": get_status()})
                rc, out, _ = run_cmd(["wsl.exe", "-d", DISTRO, "-u", "claude", "--", "curl", "-sS", "--max-time", "5", "-X", "POST", "http://127.0.0.1:18765/unload"], 10)
                return self._json({"ok": True, "unloaded": rc == 0 and '"unloaded": true' in out, "status": get_status()})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
        if path == "/api/reader/open":
            if not (get_wsl_mem()["running"] and is_distro_running()):
                return self._json({"ok": False, "error": "请先启动 Claude 隔离版"}, 400)
            launch_win_reader()
            return self._json({"ok": True})
        if path == "/api/node":
            try:
                b, cfg = self._body(), load_node()
                for k in ("server", "server_port", "uuid", "flow", "server_name", "public_key", "short_id", "fingerprint", "timezone", "expected_region_hint"):
                    if k in b:
                        cfg[k] = int(b[k]) if k == "server_port" else str(b[k]).strip()
                NODE_FILE.parent.mkdir(parents=True, exist_ok=True)
                NODE_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                synced = False
                if get_wsl_mem()["running"] and node_ready(cfg):
                    sync_node_and_proxy(force_restart=True)
                    synced = True
                return self._json({"ok": True, "ready": node_ready(cfg), "synced": synced})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 400)
        self.send_error(HTTPStatus.NOT_FOUND)

    def _sse_start(self) -> None:
        global SHUTDOWN_COOLDOWN_UNTIL
        SHUTDOWN_COOLDOWN_UNTIL = 0.0
        self._begin_sse()
        try:
            self._sse("step", {"id": "mount", "state": "running", "detail": "只挂载 workspace，其余盘符保持不可见"})
            mount_workspace()
            self._sse("step", {"id": "mount", "state": "done", "detail": f"仅可见 {WORKSPACE_DIR}"})
            self._sse("step", {"id": "proxy", "state": "running", "detail": "启动系统级断网锁与加密隧道"})
            sync_node_and_proxy()
            self._sse("step", {"id": "proxy", "state": "done", "detail": "加密隧道与断网保护已就绪"})
            self._sse("step", {"id": "ip", "state": "running", "detail": "核验纯 IPv4 出口归属地"})
            info = fetch_exit_ip()
            loc_tail = ", ".join(x for x in (info.get("city", ""), info.get("region", "")) if x)
            self._sse("step", {"id": "ip", "state": "done", "detail": f"{info.get('ip')}{(' · ' + loc_tail) if loc_tail else ''}"})
            self._sse("step", {"id": "launch", "state": "running", "detail": "同步输入法/翻译配置并拉起 Claude 与伴读窗"})
            ime, tr = load_prefs()
            sync_all_prefs_to_wsl(ime, tr)
            subprocess.Popen(["wsl.exe", "-d", DISTRO, "-u", "claude", "--", "/usr/local/bin/launch-claude-desktop"], creationflags=NO_WIN)
            if tr.get("reader_autostart", True):
                threading.Timer(1.6, launch_win_reader).start()
            time.sleep(1.2)
            self._sse("step", {"id": "launch", "state": "done", "detail": "已发出启动指令，几秒内弹出"})
            self._sse("complete", {"ok": True, "status": get_status()})
        except Exception as e:
            self._sse("complete", {"ok": False, "error": str(e), "status": get_status()})

    def _sse_update(self) -> None:
        self._begin_sse()
        try:
            self._sse("step", {"id": "prepare", "state": "running", "detail": "温和关闭旧窗口（保留登录态）"})
            mount_workspace()
            sync_node_and_proxy()
            run_wsl_b64("bash", "pkill -u claude -TERM -x claude-desktop 2>/dev/null || true; sleep 1.5; pkill -u claude -KILL -x claude-desktop 2>/dev/null || true", "root", 15)
            self._sse("step", {"id": "prepare", "state": "done", "detail": "隧道在线，旧窗口已退出"})
            self._sse("step", {"id": "download", "state": "running", "detail": "走加密隧道下载安装官方新版…"})
            upg = 'set -euo pipefail; export DEBIAN_FRONTEND=noninteractive; apt-get update -o Dir::Etc::sourcelist="sources.list.d/claude-desktop.list" -o Dir::Etc::sourceparts="-" -o APT::Get::List-Cleanup="0" >/dev/null; apt-get install -y --only-upgrade claude-desktop >/dev/null; apt-get clean; sync && echo 3 > /proc/sys/vm/drop_caches || true'
            rc, _, err = run_wsl_b64("bash", upg, "root", 240)
            if rc != 0:
                raise RuntimeError(f"下载或安装失败：{err.strip()}")
            self._sse("step", {"id": "download", "state": "done", "detail": "新版安装完成并已清理缓存"})
            self._sse("step", {"id": "verify", "state": "running", "detail": "核对新版本号"})
            rc_v, out_v, _ = run_cmd(["wsl.exe", "-d", DISTRO, "-u", "root", "--", "dpkg-query", "-W", "-f=${Version}", "claude-desktop"], 10)
            ver = out_v.strip() if rc_v == 0 else ""
            UPDATE_CACHE.update({"installed": ver, "latest": ver, "has_update": False, "checked": True})
            self._sse("step", {"id": "verify", "state": "done", "detail": f"当前已是官方最新版 v{ver}" if ver else "校验完成"})
            self._sse("step", {"id": "relaunch", "state": "running", "detail": "重新唤醒新版 Claude"})
            subprocess.Popen(["wsl.exe", "-d", DISTRO, "-u", "claude", "--", "/usr/local/bin/launch-claude-desktop"], creationflags=NO_WIN)
            _, tr_cur = load_prefs()
            if tr_cur.get("reader_autostart", True):
                threading.Timer(1.6, launch_win_reader).start()
            time.sleep(1.2)
            self._sse("step", {"id": "relaunch", "state": "done", "detail": "新版窗口已发出启动指令"})
            self._sse("complete", {"ok": True, "version": ver, "status": get_status()})
        except Exception as e:
            self._sse("complete", {"ok": False, "error": str(e), "status": get_status()})

    def _sse_healthcheck(self) -> None:
        self._begin_sse()
        try:
            self._sse("check", {"id": "env", "state": "running", "detail": "核验独立主机名、时区与语言"})
            mount_workspace()
            sync_node_and_proxy()
            _, out, _ = run_cmd(["wsl.exe", "-d", DISTRO, "-u", "claude", "--", "bash", "-lc", "echo HOST=$(hostname); echo TZ=$(date '+%H:%M %Z %z'); echo LANG=${LANG:-unknown}; echo MNT=$(ls /mnt 2>/dev/null | grep -E '^[a-z]$' | tr '\\n' ',' || true); echo V6=$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo ?); echo DNS=$(awk '/^nameserver/{print $2; exit}' /etc/resolv.conf 2>/dev/null || echo ?)"], 15)
            kv = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
            self._sse("check", {"id": "env", "state": "done", "detail": f"{kv.get('HOST','?')} · {kv.get('TZ','?')} · {kv.get('LANG','?')}"})
            mnt_ok = not kv.get("MNT", "").strip(",")
            self._sse("check", {"id": "disk", "state": "done" if mnt_ok else "error", "detail": "未挂载任何 C/D/E 整盘，仅可见工作目录" if mnt_ok else f"检测到挂载盘: {kv.get('MNT')}"})
            v6_ok = kv.get("V6") == "1" and kv.get("DNS") == "172.19.0.2"
            self._sse("check", {"id": "dns", "state": "done" if v6_ok else "error", "detail": "IPv6 已封死 · DNS 全走加密隧道" if v6_ok else f"V6={kv.get('V6')} DNS={kv.get('DNS')}"})
            self._sse("check", {"id": "ip", "state": "running", "detail": "实测纯 IPv4 出口归属地"})
            info = fetch_exit_ip()
            self._sse("check", {"id": "ip", "state": "done", "detail": f"{info.get('ip')} · {info.get('city')}, {info.get('region')} ({info.get('timezone')})"})
            self._sse("check", {"id": "ks", "state": "running", "detail": "临时断开隧道验证零泄露硬拦截…"})
            run_cmd(["wsl.exe", "-d", DISTRO, "-u", "root", "--", "systemctl", "stop", "claude-cage-proxy.service"], 10)
            time.sleep(0.8)
            blocked = run_cmd(["wsl.exe", "-d", DISTRO, "-u", "claude", "--", "bash", "-lc", "curl -4 -sS --max-time 4 https://api.ipify.org >/dev/null 2>&1"], 8)[0] != 0
            run_cmd(["wsl.exe", "-d", DISTRO, "-u", "root", "--", "systemctl", "start", "claude-cage-proxy.service"], 10)
            time.sleep(1.8)
            back = fetch_exit_ip()
            self._sse("check", {"id": "ks", "state": "done" if blocked else "error", "detail": f"断网拦截通过，已恢复 {back.get('ip')}" if blocked else "警告：停代理后仍可直连！"})
            st = get_status()
            self._sse("check", {"id": "mem", "state": "done", "detail": f"当前 {st['mem_mb']} MB / 上限 {st['limit_gb']:.0f} GB（关窗可一键归零）"})
            self._sse("complete", {"ok": True, "status": st})
        except Exception as e:
            self._sse("complete", {"ok": False, "error": str(e), "status": get_status()})


def find_control_window_hwnd() -> int:
    if os.name != "nt":
        return 0
    try:
        u32, found = ctypes.windll.user32, [0]
        cb_t = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

        def cb(hwnd, _):
            if not u32.IsWindowVisible(hwnd):
                return True
            c, t = ctypes.create_unicode_buffer(64), ctypes.create_unicode_buffer(128)
            u32.GetClassNameW(hwnd, c, 64)
            u32.GetWindowTextW(hwnd, t, 128)
            if c.value == "Chrome_WidgetWin_1" and "Claude 隔离控制中心" in t.value:
                found[0] = int(hwnd)
                return False
            return True

        u32.EnumWindows(cb_t(cb), 0)
        return found[0]
    except Exception:
        return 0


def is_control_window_alive() -> bool:
    return True if os.name != "nt" else (find_control_window_hwnd() != 0)


def bring_control_window_front() -> bool:
    hwnd = find_control_window_hwnd()
    if not hwnd:
        return False
    u32 = ctypes.windll.user32
    if u32.IsIconic(hwnd):
        u32.ShowWindow(hwnd, 9)  # SW_RESTORE
    u32.SetForegroundWindow(hwnd)
    return True


def try_focus_existing_cc() -> bool:
    """若已有控制中心实例在线，直接将其唤到前台并退出新进程（防后台多开互抢）。"""
    if not CC_STATE_FILE.exists():
        return False
    try:
        info = json.loads(CC_STATE_FILE.read_text("utf-8"))
        port, tok = int(info["port"]), str(info["token"])
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/focus?token={tok}",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=1.2) as r:
            return bool(json.loads(r.read().decode("utf-8")).get("ok"))
    except Exception:
        return False


def main() -> None:
    no_browser = "--no-browser" in sys.argv
    if not no_browser and try_focus_existing_cc():
        return
    port_ov = next((int(a.split("=", 1)[1]) for a in sys.argv[1:] if a.startswith("--port=")), 0)
    server = ThreadingHTTPServer(("127.0.0.1", port_ov), ControlHandler)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/?token={TOKEN}"
    if not no_browser:
        try:
            CC_STATE_FILE.write_text(json.dumps({"port": port, "token": TOKEN, "pid": os.getpid()}), encoding="utf-8")
        except OSError:
            pass
    edge_launched = False

    if no_browser:
        print(f"READY_URL={url}", flush=True)
    else:
        edge = next((p for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe") if os.path.exists(p)), None)
        if edge:
            edge_launched = True
            subprocess.Popen([edge, f"--app={url}", "--window-size=496,860", f"--user-data-dir={SCRIPTS_DIR / '.ui-profile'}", "--no-first-run", "--no-default-browser-check", "--disable-background-timer-throttling", "--disable-renderer-backgrounding"], creationflags=NO_WIN)
        else:
            import webbrowser
            webbrowser.open(url)

    def watchdog() -> None:
        t0, seen, gone = time.monotonic(), False, 0
        while not SHUTDOWN_EVENT.is_set():
            time.sleep(1.5)
            if no_browser:
                if time.monotonic() - LAST_HEARTBEAT > 90:
                    break
            elif edge_launched:
                if is_control_window_alive():
                    seen, gone = True, 0
                elif seen:
                    gone += 1
                    if gone >= 2:
                        break
                elif time.monotonic() - t0 > 25 and time.monotonic() - LAST_HEARTBEAT > 20:
                    break
            elif time.monotonic() - LAST_HEARTBEAT > 120:
                break
        SHUTDOWN_EVENT.set()
        server.shutdown()

    threading.Thread(target=watchdog, daemon=True).start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
        try:
            if CC_STATE_FILE.exists():
                cur = json.loads(CC_STATE_FILE.read_text("utf-8"))
                if int(cur.get("pid", 0)) == os.getpid():
                    CC_STATE_FILE.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    main()
