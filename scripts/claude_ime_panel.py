#!/usr/bin/env python3
"""Claude 暖风零残影输入法候选窗（Kimpanel D-Bus + GTK3/Cairo）。

- 永不 Unmap，隐藏时清空输入区域与可见形状并缩至 1x1，彻底杜绝 WSLg 虚影与 Win11 透明圆角空壳。
- 默认 Theme=auto 时自动跟随 Claude 深浅色（读取伴读窗同步的主题文件，无伴读窗时自动采样活动窗口像素）。
"""

import math
import os
import pathlib
import re
import signal
import time

import cairo
import dbus
import dbus.mainloop.glib
import dbus.service
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango, PangoCairo  # noqa: E402

CLASSICUI_CONF = pathlib.Path.home() / ".config" / "fcitx5" / "conf" / "classicui.conf"
DETECTED_THEME_FILE = pathlib.Path("/tmp/claude-cage-detected-theme")
FONT_FAMILY = "Noto Sans CJK SC"

BASE_PALETTE = {
    "pill_top": (223 / 255, 124 / 255, 92 / 255),
    "pill_bot": (209 / 255, 107 / 255, 75 / 255),
    "pill_text": (1.0, 1.0, 1.0),
    "pill_num": (1.0, 1.0, 1.0, 0.84),
}
PALETTES = {
    "claude-light": {
        **BASE_PALETTE,
        "bg": (250 / 255, 249 / 255, 245 / 255), "border": (224 / 255, 219 / 255, 208 / 255),
        "shadow": (31 / 255, 30 / 255, 29 / 255), "shadow_a": 0.14,
        "text": (33 / 255, 32 / 255, 30 / 255), "num": (146 / 255, 139 / 255, 130 / 255),
        "preedit": (201 / 255, 100 / 255, 66 / 255), "caret": (217 / 255, 119 / 255, 87 / 255),
        "sep": (233 / 255, 227 / 255, 216 / 255), "arrow": (152 / 255, 145 / 255, 136 / 255),
        "badge_bg": (217 / 255, 119 / 255, 87 / 255, 0.14), "badge_text": (196 / 255, 94 / 255, 60 / 255),
    },
    "claude-dark": {
        **BASE_PALETTE,
        "bg": (38 / 255, 37 / 255, 35 / 255), "border": (66 / 255, 62 / 255, 56 / 255),
        "shadow": (0.0, 0.0, 0.0), "shadow_a": 0.36,
        "text": (236 / 255, 233 / 255, 226 / 255), "num": (142 / 255, 136 / 255, 128 / 255),
        "preedit": (235 / 255, 143 / 255, 111 / 255), "caret": (235 / 255, 143 / 255, 111 / 255),
        "sep": (58 / 255, 55 / 255, 50 / 255), "arrow": (150 / 255, 144 / 255, 136 / 255),
        "badge_bg": (223 / 255, 125 / 255, 93 / 255, 0.20), "badge_text": (240 / 255, 152 / 255, 122 / 255),
    },
}


def ease_out(t: float) -> float:
    return 1.0 - (1.0 - max(0.0, min(1.0, t))) ** 3


def round_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def read_prefs() -> tuple[str, float]:
    theme, size = "auto", 10.5
    if CLASSICUI_CONF.exists():
        try:
            txt = CLASSICUI_CONF.read_text(encoding="utf-8", errors="ignore")
            if mt := re.search(r"(?m)^Theme\s*=\s*(auto|claude-(?:light|dark))", txt):
                theme = mt.group(1)
            if mf := re.search(r'(?m)^Font\s*=\s*"?[^"\n]*?(\d+(?:\.\d+)?)"?$', txt):
                size = max(8.5, min(16.0, float(mf.group(1))))
        except Exception:
            pass
    return theme, size


def detect_active_theme() -> str:
    """自动识别当前 Claude 深浅色：优先零开销读伴读窗同步值，兜底采样前台窗口顶栏像素。"""
    try:
        if DETECTED_THEME_FILE.exists() and (time.time() - DETECTED_THEME_FILE.stat().st_mtime) < 12.0:
            v = DETECTED_THEME_FILE.read_text(encoding="utf-8").strip()
            if v in PALETTES:
                return v
    except Exception:
        pass
    try:
        scr = Gdk.Screen.get_default()
        aw = scr.get_active_window() if scr else None
        if aw and aw.get_width() > 300 and aw.get_height() > 200:
            pb = Gdk.pixbuf_get_from_window(aw, min(aw.get_width() // 2, aw.get_width() - 20), 60, 10, 10)
            if pb:
                px, ch = pb.get_pixels(), pb.get_n_channels()
                r, g, b = sum(px[0::ch]) / (len(px) / ch), sum(px[1::ch]) / (len(px) / ch), sum(px[2::ch]) / (len(px) / ch)
                return "claude-dark" if (0.299 * r + 0.587 * g + 0.114 * b) < 135 else "claude-light"
    except Exception:
        pass
    return "claude-dark"


class CandidateRenderer:
    SL, SR, ST, SB = 10, 10, 6, 14

    def __init__(self) -> None:
        self.theme_pref, self.font_size = read_prefs()
        self.active_theme = detect_active_theme() if self.theme_pref == "auto" else self.theme_pref
        self._conf_mtime = self._mtime(CLASSICUI_CONF)
        self._theme_check_t = 0.0

        self.preedit = self.aux = ""
        self.caret = self.cursor = 0
        self.labels: list[str] = []
        self.texts: list[str] = []
        self.has_prev = self.has_next = False
        self.show_preedit = self.show_lookup = self.show_aux = False

        self.opacity = self.y_offset = self.pill_x = self.pill_w = self.pulse = 0.0
        self.pill_inited = False
        self.cand_rects: list[tuple[float, float, float, float]] = []
        self.prev_rect = self.next_rect = None

    @staticmethod
    def _mtime(p: pathlib.Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    def sync_prefs(self) -> None:
        mt = self._mtime(CLASSICUI_CONF)
        if mt != self._conf_mtime:
            self._conf_mtime = mt
            self.theme_pref, self.font_size = read_prefs()
        now = time.monotonic()
        if self.theme_pref == "auto":
            if now - self._theme_check_t > 0.8:
                self._theme_check_t = now
                self.active_theme = detect_active_theme()
        else:
            self.active_theme = self.theme_pref

    def parse_draft(self) -> tuple[str, str, int]:
        if not (self.show_aux and self.aux):
            return "", "", 0
        if self.aux.startswith("⟪WAIT⟫"):
            t = self.aux[6:]
            return "wait", t, len(t.encode("utf-8"))
        if m := re.match(r"^⟪EN:(\d+)⟫([\s\S]*)$", self.aux):
            t = m.group(2)
            return "draft", t, max(0, min(len(t.encode("utf-8")), int(m.group(1))))
        if self.aux.startswith("⟪EN⟫"):
            t = self.aux[4:]
            return "draft", t, len(t.encode("utf-8"))
        return "aux", self.aux, 0

    def should_show(self) -> bool:
        return (self.show_preedit and bool(self.preedit)) or (self.show_lookup and bool(self.texts)) or (self.show_aux and bool(self.aux))

    def _layout(self, cr: cairo.Context, text: str, pt: float, weight=Pango.Weight.NORMAL, max_w: int | None = None):
        ly = PangoCairo.create_layout(cr)
        desc = Pango.FontDescription(f"{FONT_FAMILY} {pt}")
        desc.set_weight(weight)
        ly.set_font_description(desc)
        if max_w:
            ly.set_width(int(max_w * Pango.SCALE))
            ly.set_wrap(Pango.WrapMode.WORD_CHAR)
        ly.set_text(text, -1)
        w, h = ly.get_pixel_size()
        return ly, w, h

    def measure(self, cr: cairo.Context) -> dict:
        fs = self.font_size
        pad_x, pad_y, c_gap, p_px, p_py = 12, 8, 4, 8, 3
        mode, d_txt, d_cur = self.parse_draft()
        has_pre = self.show_preedit and bool(self.preedit)
        has_cands = self.show_lookup and bool(self.texts)

        badge = draft = hint = pre = None
        d_row_w = d_row_h = h_w = pre_w = pre_h = c_w = c_h = 0
        if mode in ("draft", "wait"):
            badge = self._layout(cr, "翻译中…" if mode == "wait" else "中→EN", max(7.8, round(fs * 0.74, 1)), Pango.Weight.SEMIBOLD)
            draft = self._layout(cr, d_txt, fs, Pango.Weight.MEDIUM, max_w=460)
            d_row_w = (badge[1] + 12) + 8 + draft[1] + 6
            d_row_h = max(badge[2] + 4, draft[2])
            if mode == "draft" and not has_pre and not has_cands:
                hint = self._layout(cr, "Enter 译美式 · Tab 预览 · Shift+Enter 发中文 · Esc 清空", max(7.6, round(fs * 0.73, 1)))
                h_w = hint[1]
            elif mode == "wait":
                hint = self._layout(cr, "正在本地生成地道美式英语（Esc 取消）", max(7.6, round(fs * 0.73, 1)))
                h_w = hint[1]

        top_txt = self.preedit if has_pre else (d_txt if mode == "aux" else "")
        if top_txt:
            pre = self._layout(cr, top_txt, max(9.0, round(fs * 0.90, 1)), Pango.Weight.MEDIUM)
            pre_w, pre_h = pre[1], pre[2]

        cands = []
        if has_cands:
            num_fs = max(8.0, round(fs * 0.80, 1))
            for i, txt in enumerate(self.texts):
                lbl = (self.labels[i] if i < len(self.labels) else str(i + 1)).strip().rstrip(".、:：")
                ln = self._layout(cr, lbl, num_fs)
                lt = self._layout(cr, txt, fs, Pango.Weight.MEDIUM if i == self.cursor else Pango.Weight.NORMAL)
                iw, ih = p_px * 2 + ln[1] + 4 + lt[1], max(ln[2], lt[2]) + p_py * 2
                cands.append((ln, lt, iw, ih))
                c_w += iw + (c_gap if i else 0)
                c_h = max(c_h, ih)

        pager = has_cands and (self.has_prev or self.has_next)
        inner_w = max(d_row_w, h_w, pre_w, c_w + (42 if pager else 0), 32)
        y = 0.0
        pos = {}
        if mode in ("draft", "wait"):
            pos["draft_y"] = y
            y += d_row_h
            if hint:
                y += 5
                pos["hint_y"] = y
                y += hint[2]
            if pre or cands:
                y += 6
                pos["sep_y"] = y
                y += 7
        if pre:
            pos["pre_y"] = y
            y += pre_h + (6 if cands else 0)
        if cands:
            pos["cands_y"] = y
            y += c_h

        cw, ch = inner_w + pad_x * 2, y + pad_y * 2
        rects = []
        if cands:
            cx, cy = self.SL + pad_x, self.ST + pad_y + pos["cands_y"]
            for _, _, iw, ih in cands:
                rects.append((cx, cy + (c_h - ih) / 2.0, iw, ih))
                cx += iw + c_gap

        return {
            "tw": int(math.ceil(cw + self.SL + self.SR)), "th": int(math.ceil(ch + self.ST + self.SB)),
            "cw": cw, "ch": ch, "px": pad_x, "py": pad_y, "p_px": p_px,
            "mode": mode, "d_txt": d_txt, "d_cur": d_cur, "d_row_h": d_row_h,
            "badge": badge, "draft": draft, "hint": hint, "pre": pre,
            "cands": cands, "rects": rects, "pager": pager, "pos": pos,
        }

    def draw(self, cr: cairo.Context) -> dict:
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        a = self.opacity
        if a <= 0.005:
            self.cand_rects, self.prev_rect, self.next_rect = [], None, None
            return {"tw": 1, "th": 1}

        pal = PALETTES.get(self.active_theme, PALETTES["claude-dark"])
        ly = self.measure(cr)
        self.cand_rects = ly["rects"]
        cr.save()
        if abs(self.y_offset) > 0.05:
            cr.translate(0, self.y_offset)

        cx, cy, cw, ch = self.SL, self.ST, ly["cw"], ly["ch"]
        for sp, dy, wt in ((6.0, 4.0, 0.28), (3.5, 2.5, 0.42), (1.5, 1.0, 0.50)):
            round_rect(cr, cx - sp * 0.5, cy + dy - sp * 0.3, cw + sp, ch + sp * 0.7, 11.0 + sp * 0.4)
            cr.set_source_rgba(*pal["shadow"], pal["shadow_a"] * wt * a)
            cr.fill()

        round_rect(cr, cx, cy, cw, ch, 11.0)
        cr.set_source_rgba(*pal["bg"], a)
        cr.fill_preserve()
        cr.set_source_rgba(*pal["border"], a)
        cr.set_line_width(1.0)
        cr.stroke()

        pos = ly["pos"]
        if ly["mode"] in ("draft", "wait") and "draft_y" in pos:
            b_ly, bw, bh = ly["badge"]
            d_ly, _, dh = ly["draft"]
            bx, by = cx + ly["px"], cy + ly["py"] + pos["draft_y"]
            bbw, bbh = bw + 12, bh + 4
            btop = by + max(0.0, (min(ly["d_row_h"], bbh + 4) - bbh) / 2.0)
            round_rect(cr, bx, btop, bbw, bbh, 6.0)
            if ly["mode"] == "wait":
                pulse = 0.65 + 0.35 * (0.5 + 0.5 * math.sin(self.pulse))
                cr.set_source_rgba(*pal["pill_top"], 0.92 * pulse * a)
                cr.fill()
                cr.set_source_rgba(*pal["pill_text"], a)
            else:
                r, g, b, ba = pal["badge_bg"]
                cr.set_source_rgba(r, g, b, ba * a)
                cr.fill()
                cr.set_source_rgba(*pal["badge_text"], a)
            cr.move_to(bx + 6, btop + 2)
            PangoCairo.show_layout(cr, b_ly)

            dx = bx + bbw + 8
            dy = by + max(0.0, (bbh - dh) / 2.0) if dh <= bbh else by
            cr.set_source_rgba(*pal["text"], (0.68 if ly["mode"] == "wait" else 1.0) * a)
            cr.move_to(dx, dy)
            PangoCairo.show_layout(cr, d_ly)

            if ly["mode"] == "draft":
                pr, _ = d_ly.get_cursor_pos(ly["d_cur"])
                gx = dx + pr.x / Pango.SCALE + (1.0 if ly["d_cur"] > 0 else 0.0)
                gy = dy + pr.y / Pango.SCALE + 2
                cr.set_source_rgba(*pal["caret"], (0.88 if not ly["pre"] and not ly["cands"] else 0.45) * a)
                cr.set_line_width(1.6)
                cr.move_to(gx, gy)
                cr.line_to(gx, gy + max(10, pr.height / Pango.SCALE - 4))
                cr.stroke()

            if ly["hint"] and "hint_y" in pos:
                cr.set_source_rgba(*pal["num"], 0.92 * a)
                cr.move_to(cx + ly["px"] + 1, cy + ly["py"] + pos["hint_y"])
                PangoCairo.show_layout(cr, ly["hint"][0])
            if "sep_y" in pos:
                sy = cy + ly["py"] + pos["sep_y"]
                cr.set_source_rgba(*pal["sep"], a)
                cr.set_line_width(1.0)
                cr.move_to(cx + ly["px"], sy)
                cr.line_to(cx + cw - ly["px"], sy)
                cr.stroke()

        if ly["pre"] and "pre_y" in pos:
            p_ly, _, ph = ly["pre"]
            px, py = cx + ly["px"] + 2, cy + ly["py"] + pos["pre_y"]
            cr.set_source_rgba(*pal["preedit"], a)
            cr.move_to(px, py)
            PangoCairo.show_layout(cr, p_ly)
            if self.show_preedit and self.preedit:
                pr, _ = p_ly.get_cursor_pos(len(self.preedit[: max(0, self.caret)].encode("utf-8")))
                cr.set_source_rgba(*pal["caret"], 0.85 * a)
                cr.set_line_width(1.4)
                cr.move_to(px + pr.x / Pango.SCALE, py + 2)
                cr.line_to(px + pr.x / Pango.SCALE, py + ph - 2)
                cr.stroke()

        if ly["rects"] and 0 <= self.cursor < len(ly["rects"]):
            tx, ty, tw, th = ly["rects"][self.cursor]
            px, pw = (self.pill_x, self.pill_w) if self.pill_inited else (tx, tw)
            grad = cairo.LinearGradient(px, ty, px, ty + th)
            grad.add_color_stop_rgba(0.0, *pal["pill_top"], a)
            grad.add_color_stop_rgba(1.0, *pal["pill_bot"], a)
            round_rect(cr, px, ty, pw, th, 7.0)
            cr.set_source(grad)
            cr.fill()

        for i, ((ln, nw, nh), (lt, _, th), _, _) in enumerate(ly["cands"]):
            rx, ry, _, rh = ly["rects"][i]
            sel = i == self.cursor
            nx = rx + ly["p_px"]
            cr.set_source_rgba(*(pal["pill_num"][:3]), pal["pill_num"][3] * a) if sel else cr.set_source_rgba(*pal["num"], a)
            cr.move_to(nx, ry + (rh - nh) / 2.0 + 0.5)
            PangoCairo.show_layout(cr, ln)
            cr.set_source_rgba(*(pal["pill_text"] if sel else pal["text"]), a)
            cr.move_to(nx + nw + 4, ry + (rh - th) / 2.0)
            PangoCairo.show_layout(cr, lt)

        self.prev_rect = self.next_rect = None
        if ly["pager"] and ly["rects"]:
            lx, lry, lw, lrh = ly["rects"][-1]
            ax, ay = lx + lw + 10, lry + lrh / 2.0
            cr.set_line_width(1.5)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            for dx, ok, pts, attr in ((0, self.has_prev, (5, -4, 1, 0, 5, 4), "prev_rect"), (16, self.has_next, (1, -4, 5, 0, 1, 4), "next_rect")):
                x0 = ax + dx
                cr.set_source_rgba(*pal["arrow"], (0.9 if ok else 0.25) * a)
                cr.move_to(x0 + pts[0], ay + pts[1])
                cr.line_to(x0 + pts[2], ay + pts[3])
                cr.line_to(x0 + pts[4], ay + pts[5])
                cr.stroke()
                setattr(self, attr, (x0 - 3, lry, 14, lrh))

        cr.restore()
        return ly


class ClaudeImeWindow(Gtk.Window):
    """永不 Unmap 的无残影透明悬浮候选窗。"""

    def __init__(self, on_select, on_prev, on_next) -> None:
        super().__init__(type=Gtk.WindowType.POPUP)
        self.renderer = CandidateRenderer()
        self.cb = (on_select, on_prev, on_next)
        self.spot = [120, 120, 24]
        self.visible_want, self.parked = False, True
        self.anim_id = None
        self.fade = [0.0, 0.0, 0.0, 0.08]  # start_t, from, to, dur
        self.pill = [False, 0.0, 0.0, 0.0, 0.0, 0.0]  # active, start_t, fx, fw, tx, tw

        for fn in (lambda: self.set_decorated(False), lambda: self.set_skip_taskbar_hint(True),
                   lambda: self.set_skip_pager_hint(True), lambda: self.set_keep_above(True),
                   lambda: self.set_accept_focus(False), lambda: self.set_app_paintable(True)):
            fn()
        if vis := self.get_screen().get_rgba_visual():
            self.set_visual(vis)

        self.area = Gtk.DrawingArea()
        self.area.connect("draw", lambda _w, cr: (self.renderer.draw(cr), False)[1])
        self.area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.area.connect("button-press-event", self._on_click)
        self.add(self.area)
        self.set_default_size(1, 1)
        self.move(0, 0)
        self.show_all()
        self._park()

    def _park(self) -> None:
        self.parked = True
        self.renderer.opacity = self.renderer.y_offset = 0.0
        self.renderer.pill_inited = False
        if gw := self.get_window():
            empty = cairo.Region()
            self.input_shape_combine_region(empty)
            gw.shape_combine_region(empty, 0, 0)
            gw.move_resize(0, 0, 1, 1)
        self.resize(1, 1)
        self.move(0, 0)
        self.area.queue_draw()

    def _place(self, tw: int, th: int) -> None:
        dpy = Gdk.Display.get_default()
        mon = dpy.get_monitor_at_point(self.spot[0], self.spot[1]) if dpy else None
        g = mon.get_geometry() if mon else None
        x0, y0, x1, y1 = (g.x, g.y, g.x + g.width, g.y + g.height) if g else (0, 0, 1920, 1080)
        x = max(x0, min(self.spot[0] - self.renderer.SL, x1 - tw - 4))
        y = self.spot[1] + max(self.spot[2], 18) + 4 - self.renderer.ST
        if y + th > y1 - 4:
            y = max(y0, self.spot[1] - th + self.renderer.SB - 4)
        self.move(int(x), int(y))

    def sync(self) -> None:
        self.renderer.sync_prefs()
        now = time.monotonic()
        if self.renderer.should_show():
            ly = self.renderer.measure(cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)))
            if gw := self.get_window():
                gw.shape_combine_region(None, 0, 0)
                self.input_shape_combine_region(None)
            self.resize(ly["tw"], ly["th"])
            self._place(ly["tw"], ly["th"])

            if ly["rects"] and 0 <= self.renderer.cursor < len(ly["rects"]):
                nx, _, nw, _ = ly["rects"][self.renderer.cursor]
                if not self.renderer.pill_inited or self.parked:
                    self.renderer.pill_x, self.renderer.pill_w, self.renderer.pill_inited = nx, nw, True
                    self.pill[0] = False
                elif abs(nx - self.pill[4]) > 0.5 or abs(nw - self.pill[5]) > 0.5:
                    self.pill = [True, now, self.renderer.pill_x, self.renderer.pill_w, nx, nw]

            if not self.visible_want or self.parked:
                self.parked, self.visible_want = False, True
                self.fade = [now, self.renderer.opacity, 1.0, 0.08]
                self._start_anim()
            else:
                if self.pill[0] or ly["mode"] == "wait":
                    self._start_anim()
                self.area.queue_draw()
        elif self.visible_want or not self.parked:
            self.visible_want = False
            if self.get_window():
                self.input_shape_combine_region(cairo.Region())
            self.fade = [now, self.renderer.opacity, 0.0, 0.055]
            self._start_anim()

    def _start_anim(self) -> None:
        if self.anim_id is None:
            self.anim_id = GLib.timeout_add(16, self._tick)

    def _tick(self) -> bool:
        now, running = time.monotonic(), False
        t0, f0, f1, dur = self.fade
        if abs(self.renderer.opacity - f1) > 0.005:
            p = ease_out((now - t0) / max(0.01, dur))
            self.renderer.opacity = f0 + (f1 - f0) * p
            self.renderer.y_offset = 3.0 * (1.0 - p) if f1 > 0.5 else -1.5 * p
            if p < 1.0:
                running = True
            else:
                self.renderer.opacity, self.renderer.y_offset = f1, 0.0
                if f1 == 0.0:
                    self._park()

        if self.pill[0]:
            pp = ease_out((now - self.pill[1]) / 0.11)
            self.renderer.pill_x = self.pill[2] + (self.pill[4] - self.pill[2]) * pp
            self.renderer.pill_w = self.pill[3] + (self.pill[5] - self.pill[3]) * pp
            if pp < 1.0:
                running = True
            else:
                self.renderer.pill_x, self.renderer.pill_w, self.pill[0] = self.pill[4], self.pill[5], False

        if self.visible_want and self.renderer.parse_draft()[0] == "wait":
            self.renderer.pulse += 0.14
            running = True

        self.area.queue_draw()
        if not running:
            self.anim_id = None
            return False
        return True

    def _on_click(self, _w, ev) -> bool:
        if not self.visible_want or ev.button != 1:
            return False
        for i, (rx, ry, rw, rh) in enumerate(self.renderer.cand_rects):
            if rx <= ev.x <= rx + rw and ry <= ev.y <= ry + rh:
                self.cb[0](i)
                return True
        for rect, fn in ((self.renderer.prev_rect, self.cb[1]), (self.renderer.next_rect, self.cb[2])):
            if rect and rect[0] <= ev.x <= rect[0] + rect[2] and rect[1] <= ev.y <= rect[1] + rect[3]:
                fn()
                return True
        return False


class KimpanelService(dbus.service.Object):
    def __init__(self, bus: dbus.SessionBus, win: ClaudeImeWindow) -> None:
        self.win = win
        super().__init__(dbus.service.BusName("org.kde.impanel", bus, replace_existing=True, allow_replacement=True), "/org/kde/impanel")
        r = win.renderer
        sigs = {
            "ShowPreedit": lambda v: setattr(r, "show_preedit", bool(v)) or win.sync(),
            "ShowLookupTable": lambda v: setattr(r, "show_lookup", bool(v)) or win.sync(),
            "ShowAux": lambda v: setattr(r, "show_aux", bool(v)) or win.sync(),
            "UpdatePreeditText": lambda t, _a: setattr(r, "preedit", str(t)) or win.sync(),
            "UpdatePreeditCaret": lambda c: setattr(r, "caret", int(c)) or win.sync(),
            "UpdateAux": lambda t, _a: setattr(r, "aux", str(t)) or win.sync(),
            "UpdateSpotLocation": lambda x, y: self.SetSpotRect(x, y, 0, self.win.spot[2]),
            "UpdateLookupTable": lambda lb, tx, at, hp, hn: self.SetLookupTable(lb, tx, at, hp, hn, 0, 0),
        }
        for name, fn in sigs.items():
            bus.add_signal_receiver(fn, name, "org.kde.kimpanel.inputmethod")
        bus.add_signal_receiver(lambda _n, _o, new: GLib.timeout_add(300, self.announce) if new else None, "NameOwnerChanged", "org.freedesktop.DBus", arg0="org.fcitx.Fcitx5")

    @dbus.service.signal("org.kde.impanel", signature="")
    def PanelCreated(self): pass

    @dbus.service.signal("org.kde.impanel", signature="")
    def PanelCreated2(self): pass

    @dbus.service.signal("org.kde.impanel", signature="i")
    def SelectCandidate(self, index): pass

    @dbus.service.signal("org.kde.impanel", signature="")
    def LookupTablePageUp(self): pass

    @dbus.service.signal("org.kde.impanel", signature="")
    def LookupTablePageDown(self): pass

    @dbus.service.method("org.kde.impanel2", in_signature="asasasbbii", out_signature="")
    def SetLookupTable(self, labels, texts, _attrs, has_prev, has_next, cursor, _layout):
        r = self.win.renderer
        r.labels, r.texts = [str(x) for x in labels], [str(x) for x in texts]
        r.has_prev, r.has_next, r.cursor = bool(has_prev), bool(has_next), max(0, int(cursor))
        self.win.sync()

    @dbus.service.method("org.kde.impanel2", in_signature="iiii", out_signature="")
    def SetSpotRect(self, x, y, _w, h):
        self.win.spot = [int(x), int(y), max(16, int(h))]
        if self.win.renderer.should_show():
            self.win.sync()

    @dbus.service.method("org.kde.impanel2", in_signature="iiii", out_signature="")
    def SetRelativeSpotRect(self, x, y, w, h): self.SetSpotRect(x, y, w, h)

    @dbus.service.method("org.kde.impanel2", in_signature="iiiid", out_signature="")
    def SetRelativeSpotRectV2(self, x, y, w, h, _scale): self.SetSpotRect(x, y, w, h)

    def announce(self) -> bool:
        self.PanelCreated()
        self.PanelCreated2()
        return False


def main() -> None:
    os.environ["GDK_BACKEND"] = "x11"
    os.environ["DISPLAY"] = os.environ.get("DISPLAY", ":0")
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    svc_ref = [None]
    win = ClaudeImeWindow(
        lambda i: svc_ref[0].SelectCandidate(i),
        lambda: svc_ref[0].LookupTablePageUp(),
        lambda: svc_ref[0].LookupTablePageDown(),
    )
    svc_ref[0] = KimpanelService(dbus.SessionBus(), win)
    GLib.idle_add(svc_ref[0].announce)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: Gtk.main_quit())
    Gtk.main()


if __name__ == "__main__":
    main()
