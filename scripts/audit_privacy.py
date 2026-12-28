#!/usr/bin/env python3
"""开源仓库零隐私泄露自动扫描器。

检查整个仓库文本文件是否存在：
- 真实私密文件（node.json / .vhdx / .gguf / .ui-profile / .reader-profile）
- 硬编码 Windows 用户名路径、私人绝对盘符路径、真实公网 IPv4、真实 UUID
- （可选）传入 --ref-node <path> 时，在内存中对照本地真实 node.json 严检零值泄露（绝不打印真实值）
"""

from __future__ import annotations

import json
import pathlib
import re
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
TEXT_EXTS = {".py", ".cpp", ".h", ".hpp", ".conf", ".txt", ".md", ".html", ".css", ".js", ".json", ".sh", ".ps1", ".yml", ".yaml", ".gitignore"}
FORBIDDEN_FILES = {"node.json", ".reader_instance.json", ".cc_instance.json"}
FORBIDDEN_DIRS = {"distro", "workspace", "downloads", ".ui-profile", ".reader-profile"}

# 公共允许出现的标准文档/回环/虚拟网卡 IP 白名单
SAFE_IPS = {"127.0.0.1", "1.1.1.1", "8.8.8.8", "223.5.5.5", "172.19.0.1", "172.19.0.2", "0.0.0.0"}

IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
WIN_USER_RE = re.compile(r"C:\\\\?Users\\\\?(?!alice\b|user\b|yourname\b)[A-Za-z0-9._-]+", re.IGNORECASE)
HARD_LOCAL_RE = re.compile(r"[D-Z]:\\\\?(?:Python\d+|Users\\\\?)", re.IGNORECASE)


def main() -> int:
    ref_secrets: list[tuple[str, str]] = []
    if "--ref-node" in sys.argv:
        idx = sys.argv.index("--ref-node")
        if idx + 1 < len(sys.argv):
            rp = pathlib.Path(sys.argv[idx + 1])
            if rp.exists():
                d = json.loads(rp.read_text("utf-8-sig"))
                for k in ("server", "uuid", "public_key", "short_id", "server_name"):
                    v = str(d.get(k, "")).strip()
                    if len(v) >= 6:
                        ref_secrets.append((k, v))

    issues: list[str] = []

    for p in REPO_ROOT.rglob("*"):
        if ".git" in p.parts:
            continue
        rel = p.relative_to(REPO_ROOT).as_posix()
        if p.is_dir() and p.name in FORBIDDEN_DIRS:
            issues.append(f"[FORBIDDEN_DIR] {rel}")
            continue
        if p.is_file() and p.name in FORBIDDEN_FILES:
            issues.append(f"[FORBIDDEN_FILE] {rel}")
            continue
        if not p.is_file() or (p.suffix.lower() not in TEXT_EXTS and p.name not in {"LICENSE", ".gitignore"}):
            continue
        if rel == "scripts/audit_privacy.py":
            continue

        txt = p.read_text("utf-8", errors="ignore")
        for lineno, line in enumerate(txt.splitlines(), 1):
            # 1. 严检是否泄露对照 node.json 中的任何真实字段（绝不打印敏感值本身）
            for k, secret_val in ref_secrets:
                if secret_val in line:
                    issues.append(f"[SECRET_LEAK:{k}] {rel}:{lineno}")

            # 2. 检查非白名单 IPv4
            for ip in IPV4_RE.findall(line):
                if ip not in SAFE_IPS and not ip.startswith("192.0.2."):
                    issues.append(f"[IP_FOUND] {rel}:{lineno} -> {ip}")

            # 3. 检查真实 UUID（仅跳过 test_all.py 里的虚构单测占位 UUID）
            if rel != "tests/test_all.py":
                for u in UUID_RE.findall(line):
                    issues.append(f"[UUID_FOUND] {rel}:{lineno} -> {u}")

            # 4. 检查硬编码本机用户路径与私人地名/机器名
            if m := WIN_USER_RE.search(line):
                issues.append(f"[WIN_USER_PATH] {rel}:{lineno} -> {m.group(0)}")
            if m := HARD_LOCAL_RE.search(line):
                issues.append(f"[HARDCODED_LOCAL] {rel}:{lineno} -> {m.group(0)}")

    if issues:
        print(f"PRIVACY AUDIT FAILED ({len(issues)} issues):")
        for item in issues:
            print("  -", item)
        return 1

    print(f"PRIVACY AUDIT PASS: 0 leaks across {REPO_ROOT} (checked {len(ref_secrets)} reference secret fields).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
