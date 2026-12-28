#!/usr/bin/env python3
"""Claude 隔离笼 X11 原生剪贴板暂存器（双模式：Chat 附件 / Claude Code 安全路径）。

设计原则：
- 仅允许白名单目录 /home/claude/workspace/ 内的真实文件，绝对不触碰其他路径。
- 单实例托管：每次新投递自动终止旧实例；当用户下次自己复制覆盖剪贴板或闲置 10 分钟后自动退出，零常驻。
- 附件模式（默认）：
  * 单张图片：同时暴露 image/png + text/uri-list + x-special/gnome-copied-files
  * 文档/代码/多文件：暴露 text/uri-list + x-special/gnome-copied-files（绝不混入 text/plain）
- 路径模式（--as-path，适用于 .mp4 视频、大压缩包及 Claude Code 直接引用）：
  * 仅暴露 UTF8_STRING / text/plain 安全路径（如 /home/claude/workspace/uploads/demo.mp4）
"""

from __future__ import annotations

import os
import pathlib
import signal
import sys
import urllib.parse

os.environ["NO_AT_BRIDGE"] = "1"
os.environ["GDK_BACKEND"] = "x11"
os.environ["DISPLAY"] = os.environ.get("DISPLAY", ":0")

PID_FILE = pathlib.Path(f"/tmp/claude-clip-stage-{os.getuid()}.pid")
ALLOWED_ROOT = pathlib.Path.home() / "workspace"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
IDLE_EXIT_MS = 10 * 60 * 1000


def _kill_previous() -> None:
    if not PID_FILE.exists():
        return
    try:
        old_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
        if old_pid > 1 and old_pid != os.getpid():
            os.kill(old_pid, signal.SIGTERM)
    except Exception:
        pass


def validate_paths(raw_paths: list[str]) -> list[pathlib.Path]:
    """严格白名单校验：只放行 ~/workspace 下的真实存在文件，杜绝路径穿越。"""
    root = ALLOWED_ROOT.resolve()
    valid: list[pathlib.Path] = []
    for raw in raw_paths:
        try:
            p = pathlib.Path(raw).resolve()
            if p.is_file() and (p == root or root in p.parents):
                valid.append(p)
        except Exception:
            continue
    return valid


def to_file_uri(p: pathlib.Path) -> str:
    return "file://" + urllib.parse.quote(str(p), safe="/")


def main() -> None:
    args = sys.argv[1:]
    as_path = "--as-path" in args
    raw_paths = [a for a in args if a != "--as-path"]

    files = validate_paths(raw_paths)
    if not files:
        sys.exit(1)

    _kill_previous()
    try:
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass

    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

    inv = Gtk.Invisible()
    inv.realize()
    sel = Gdk.SELECTION_CLIPBOARD

    if as_path:
        path_bytes = "\n".join(str(f) for f in files).encode("utf-8")
        for idx, atom_name in enumerate(("UTF8_STRING", "text/plain;charset=utf-8", "text/plain", "STRING"), start=10):
            Gtk.selection_add_target(inv, sel, Gdk.Atom.intern(atom_name, False), idx)

        def on_get(_w, selection_data, info, _time):
            atom_map = {10: "UTF8_STRING", 11: "text/plain;charset=utf-8", 12: "text/plain", 13: "STRING"}
            if name := atom_map.get(info):
                selection_data.set(Gdk.Atom.intern(name, False), 8, path_bytes)
    else:
        uris = [to_file_uri(f) for f in files]
        uri_list_bytes = ("\r\n".join(uris) + "\r\n").encode("utf-8")
        gnome_copied_bytes = ("copy\n" + "\n".join(uris)).encode("utf-8")

        png_bytes: bytes | None = None
        if len(files) == 1 and files[0].suffix.lower() in IMAGE_EXTS:
            try:
                if files[0].suffix.lower() == ".png":
                    png_bytes = files[0].read_bytes()
                else:
                    pb = GdkPixbuf.Pixbuf.new_from_file(str(files[0]))
                    ok, buf = pb.save_to_bufferv("png", [], [])
                    if ok:
                        png_bytes = bytes(buf)
            except Exception:
                png_bytes = None

        if png_bytes:
            Gtk.selection_add_target(inv, sel, Gdk.Atom.intern("image/png", False), 1)
        Gtk.selection_add_target(inv, sel, Gdk.Atom.intern("text/uri-list", False), 2)
        Gtk.selection_add_target(inv, sel, Gdk.Atom.intern("x-special/gnome-copied-files", False), 3)

        def on_get(_w, selection_data, info, _time):
            if info == 1 and png_bytes is not None:
                selection_data.set(Gdk.Atom.intern("image/png", False), 8, png_bytes)
            elif info == 2:
                selection_data.set(Gdk.Atom.intern("text/uri-list", False), 8, uri_list_bytes)
            elif info == 3:
                selection_data.set(Gdk.Atom.intern("x-special/gnome-copied-files", False), 8, gnome_copied_bytes)

    def on_clear(_w, _ev):
        Gtk.main_quit()
        return True

    inv.connect("selection-get", on_get)
    inv.connect("selection-clear-event", on_clear)
    if not Gtk.selection_owner_set(inv, sel, Gdk.CURRENT_TIME):
        sys.exit(2)

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: Gtk.main_quit())

    GLib.timeout_add(IDLE_EXIT_MS, lambda: (Gtk.main_quit(), False)[1])
    try:
        Gtk.main()
    finally:
        try:
            if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                PID_FILE.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
