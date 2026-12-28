#!/usr/bin/env python3
"""将本地 node.json 渲染为 sing-box 防泄露配置（纯 IPv4 + 强制远端 DNS + 无直连出口）。"""

import ipaddress
import json
import re
import subprocess
import sys
from pathlib import Path

NODE_PATH = Path("/etc/claude-cage/node.json")
OUT_PATH = Path("/etc/sing-box/config.json")


def get_singbox_minor() -> tuple[int, int]:
    """检测已安装 sing-box 主次版本号，用于兼容 1.11 与 1.12+ 的 DNS 配置格式。"""
    try:
        out = subprocess.check_output(["sing-box", "version"], text=True, stderr=subprocess.STDOUT)
        m = re.search(r"sing-box version (\d+)\.(\d+)", out)
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception:
        pass
    return 1, 12


def is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def validate_node(cfg: dict) -> None:
    required = ["server", "server_port", "uuid", "server_name", "public_key"]
    placeholders = ("请填写", "YOUR_", "REPLACE_")
    for key in required:
        val = cfg.get(key)
        if val is None or str(val).strip() == "":
            raise SystemExit(f"[配置错误] node.json 缺少必填项: {key}")
        if any(p in str(val) for p in placeholders):
            raise SystemExit(
                f"[尚未填写节点] 字段 {key} 仍是占位符，请先双击 1_填写节点配置.bat 填入真实参数后再启动。"
            )


def build_config(cfg: dict, version: tuple[int, int]) -> dict:
    server = str(cfg["server"]).strip()
    server_port = int(cfg.get("server_port", 443))
    uuid = str(cfg["uuid"]).strip()
    flow = str(cfg.get("flow", "xtls-rprx-vision")).strip()
    sni = str(cfg["server_name"]).strip()
    public_key = str(cfg["public_key"]).strip()
    short_id = str(cfg.get("short_id", "")).strip()
    fingerprint = str(cfg.get("fingerprint", "chrome")).strip() or "chrome"

    is_v12_plus = version >= (1, 12)

    if is_v12_plus:
        dns_servers = [
            {
                "tag": "dns-remote",
                "type": "https",
                "server": "1.1.1.1",
                "server_port": 443,
                "detour": "proxy",
            },
            {
                "tag": "dns-bootstrap",
                "type": "udp",
                "server": "223.5.5.5",
                "server_port": 53,
            },
        ]
        dns_rules = []
        if not is_ip(server):
            # 仅当用户填写的中转机地址是域名时，允许用 bootstrap DNS 解析该中转机域名本身
            dns_rules.append({"domain": [server], "server": "dns-bootstrap"})
        dns_cfg = {
            "servers": dns_servers,
            "rules": dns_rules,
            "final": "dns-remote",
            "strategy": "ipv4_only",
        }
        if version < (1, 14):
            dns_cfg["independent_cache"] = True
        route_extra = {"default_domain_resolver": "dns-bootstrap"}
    else:
        dns_servers = [
            {
                "tag": "dns-remote",
                "address": "https://1.1.1.1/dns-query",
                "detour": "proxy",
            },
            {
                "tag": "dns-bootstrap",
                "address": "223.5.5.5",
                "detour": "direct",
            },
        ]
        dns_rules = [{"outbound": "any", "server": "dns-bootstrap"}]
        dns_cfg = {
            "servers": dns_servers,
            "rules": dns_rules,
            "final": "dns-remote",
            "strategy": "ipv4_only",
            "independent_cache": True,
        }
        route_extra = {}

    vless_outbound = {
        "type": "vless",
        "tag": "proxy",
        "server": server,
        "server_port": server_port,
        "uuid": uuid,
        "flow": flow,
        "packet_encoding": "xudp",
        "tls": {
            "enabled": True,
            "server_name": sni,
            "utls": {
                "enabled": True,
                "fingerprint": fingerprint,
            },
            "reality": {
                "enabled": True,
                "public_key": public_key,
                "short_id": short_id,
            },
        },
    }

    tun_inbound = {
        "type": "tun",
        "tag": "tun-in",
        "interface_name": "tun0",
        "address": ["172.19.0.1/30"],
        "mtu": 1400,
        "auto_route": True,
        "strict_route": True,
        "stack": "mixed",
    }

    route_rules = [
        {"action": "sniff"},
        {"protocol": "dns", "action": "hijack-dns"},
    ]
    if is_v12_plus:
        route_rules.append({"ip_is_private": True, "action": "reject"})
        outbounds = [vless_outbound, {"type": "direct", "tag": "direct"}]
    else:
        route_rules.append({"ip_is_private": True, "outbound": "block"})
        outbounds = [
            vless_outbound,
            {"type": "direct", "tag": "direct"},
            {"type": "block", "tag": "block"},
        ]

    # 始终只走 proxy 出口；没有任何针对普通流量的 direct 规则，纯 IPv4 防泄露
    route_cfg = {
        "auto_detect_interface": True,
        "rules": route_rules,
        "final": "proxy",
        **route_extra,
    }

    return {
        "log": {"level": "warn", "timestamp": True},
        "dns": dns_cfg,
        "inbounds": [tun_inbound],
        "outbounds": outbounds,
        "route": route_cfg,
    }


def main() -> None:
    if not NODE_PATH.exists():
        raise SystemExit(f"[错误] 找不到节点配置文件: {NODE_PATH}")
    cfg = json.loads(NODE_PATH.read_text(encoding="utf-8-sig"))
    validate_node(cfg)
    ver = get_singbox_minor()
    rendered = build_config(cfg, ver)
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(rendered, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    subprocess.run(["chown", "root:singbox", str(OUT_PATH)], check=False)
    subprocess.run(["chmod", "640", str(OUT_PATH)], check=False)
    subprocess.run(["sing-box", "check", "-c", str(OUT_PATH)], check=True)
    print(f"[OK] sing-box {ver[0]}.{ver[1]} 配置已生成并通过校验: {OUT_PATH}")


if __name__ == "__main__":
    main()
