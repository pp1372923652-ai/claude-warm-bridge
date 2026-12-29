#!/usr/bin/env python3
"""Claude 隔离笼纯无头确定性无障碍采集服务（单线程、零 GTK、零 X11、systemd 原生看门狗）。

第一性原理设计：
1. 纯数据契约：绝不拿会异步改名的窗口标题当键，绝不拿虚拟滚动数组下标当键，绝不靠 UI 噪音黑名单瞎猜。
   - 唯一对话主键：文档 URI 中的 conversation UUID（https://claude.ai/chat/<uuid>）
   - 唯一消息主键：官方 W3C ARIA feed -> article 的 posinset 绝对序号（<uuid>#M<posinset>）
   - 唯一正文来源：语义容器 prose 及真实 HTML 标签（p / strong / em / code / pre / li / h1-h6 / blockquote）
2. 纯逻辑解耦：所有解析与状态机只操作极简 NodeAdapter 接口，可 100% 脱离 Linux AT-SPI2 进行自动化回归测试。
3. 进程级绝对安全：强制 NO_AT_BRIDGE=1、不导入 GTK、单线程独占 libatspi2、通过 systemd Type=notify + WatchdogSec=12s 护航。
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Protocol

# 彻底关闭自身 ATK bridge，消除 libatspi2 堆损坏根源
os.environ["NO_AT_BRIDGE"] = "1"

TRANSLATOR_BASE = "http://127.0.0.1:18765"
CHAT_URI_RE = re.compile(r"^https://claude\.ai/chat/([^/?#]+)")
NEW_URI_RE = re.compile(r"^https://claude\.ai/new(?:[/?#]|$)")
MSG_NUM_RE = re.compile(r"\bMessage\s+(\d+)\s+of\b", re.IGNORECASE)
ABBREV_RE = re.compile(r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|e\.g|i\.e|U\.S|No|Fig)|(?:\b[A-Z])|(?:\b\d+))\.$")


class NodeAdapter(Protocol):
    """极简只读节点协议：同时适配真实 AT-SPI2 节点与单元测试 Mock 树。"""

    @property
    def role(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def attrs(self) -> dict[str, str]: ...
    @property
    def doc_uri(self) -> str: ...
    @property
    def link_uri(self) -> str: ...
    @property
    def text(self) -> str: ...
    def children(self) -> list["NodeAdapter"]: ...


@dataclass(frozen=True)
class MessageSnapshot:
    """单帧解析出的确定性末尾消息快照。"""

    conv_id: str
    posinset: int
    role: str  # "assistant" | "user"
    blocks: tuple[str, ...]
    completed: bool
    ts: str = ""
    msg_epoch: float = 0.0

    @property
    def msg_key(self) -> str:
        return f"{self.conv_id}#M{self.posinset}"

    @property
    def full_en(self) -> str:
        return "\n\n".join(self.blocks)


@dataclass(frozen=True)
class EmitEvent:
    """输出给翻译中心 /reader/ingest 的标准幂等事件。"""

    msg_key: str
    seq: int
    seg: str
    sep: str
    full_en: str
    final: bool
    ts: str = ""
    reset: bool = False


def parse_conv_id(uri: str) -> str:
    """从官方文档 URI 提取永久不变的对话 ID（标题改名时永不变化）。"""
    u = (uri or "").strip()
    if m := CHAT_URI_RE.match(u):
        return m.group(1)
    if NEW_URI_RE.match(u):
        return "__new__"
    return ""


def parse_iso_time(iso_str: str) -> tuple[str, float]:
    """将工具栏里的 ISO UTC 时间戳转成 (本地 HH:MM, Unix 时间戳)。"""
    if not iso_str:
        return "", 0.0
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%H:%M"), dt.timestamp()
    except Exception:
        return "", 0.0


def split_ready_sentences(para: str, sent_offset: int) -> tuple[str, int]:
    """句级同声传译切分：从单段文本 sent_offset 之后截出已写完的完整英文句（避开缩写与小数）。"""
    if para.startswith("```") or sent_offset >= len(para):
        return "", sent_offset
    tail = para[sent_offset:]
    if len(tail) < 24:
        return "", sent_offset
    cut = -1
    for m in re.finditer(r'(?:[.!?]["”’\')\]]*)\s+(?=[A-Z0-9"“‘\'(\[*`])', tail):
        end_pos = m.end()
        if len(tail) - end_pos < 6:
            break
        if ABBREV_RE.search(tail[: m.start() + 1]):
            continue
        if end_pos >= 16:
            cut = end_pos
    return (tail[:cut].strip(), sent_offset + cut) if cut > 0 else ("", sent_offset)


def find_chat_document(app: NodeAdapter | None) -> tuple[NodeAdapter | None, str]:
    """精准定位真实 Claude 网页文档（只认 https://claude.ai/chat/... 或 /new，绝不误抓外层空壳）。"""
    if app is None:
        return None, ""
    best: tuple[int, NodeAdapter, str] | None = None

    def walk(nd: NodeAdapter, depth: int = 0) -> None:
        nonlocal best
        if depth > 18:
            return
        if nd.role == "document web":
            cid = parse_conv_id(nd.doc_uri)
            if cid:
                # 优先选 /chat/<uuid>（优先级 2），其次 /new（优先级 1）
                prio = 2 if cid != "__new__" else 1
                if best is None or prio > best[0]:
                    best = (prio, nd, cid)
                return
        for ch in nd.children()[:36]:
            walk(ch, depth + 1)

    walk(app)
    return (best[1], best[2]) if best else (None, "")


def find_feed_node(doc: NodeAdapter) -> NodeAdapter | None:
    """按 W3C WAI-ARIA 契约定位对话流容器（xml-roles=feed，兜底 panel 'Chat messages'）。"""
    found: list[NodeAdapter] = []

    def walk(nd: NodeAdapter, depth: int = 0) -> None:
        if found or depth > 26:
            return
        attrs = nd.attrs
        if attrs.get("xml-roles") == "feed" or (nd.role == "panel" and nd.name == "Chat messages"):
            found.append(nd)
            return
        for ch in nd.children()[:40]:
            walk(ch, depth + 1)

    walk(doc)
    return found[0] if found else None


def collect_articles(feed: NodeAdapter) -> list[tuple[int, NodeAdapter]]:
    """收集 feed 下所有 article 及其绝对序号 posinset（免疫虚拟滚动下标与多余包装 div）。"""
    arts: list[tuple[int, NodeAdapter]] = []

    def walk(nd: NodeAdapter, depth: int = 0) -> None:
        if depth > 6:
            return
        attrs = nd.attrs
        if nd.role == "article" or attrs.get("xml-roles") == "article":
            pos = 0
            if (p := attrs.get("posinset", "")).isdigit():
                pos = int(p)
            elif m := MSG_NUM_RE.search(nd.name):
                pos = int(m.group(1))
            arts.append((pos, nd))
            return
        for ch in nd.children()[:80]:
            walk(ch, depth + 1)

    walk(feed)
    return arts


def _collect_inline(node: NodeAdapter) -> str:
    """将段落内部的内联节点按真实 HTML tag（strong/em/code）自然拼接，绝不插入多余换行。"""
    role = node.role
    if role in ("tool bar", "push button", "toggle button", "menu"):
        return ""
    tag = node.attrs.get("tag", "").lower()
    kids = node.children()

    if not kids:
        return node.text

    inner = "".join(_collect_inline(ch) for ch in kids)
    if not inner:
        return node.text

    if tag in ("strong", "b"):
        stripped = inner.strip()
        if not stripped:
            return inner
        lead = inner[: len(inner) - len(inner.lstrip())]
        trail = inner[len(inner.rstrip()) :]
        return f"{lead}**{stripped}**{trail}"
    if tag in ("em", "i"):
        stripped = inner.strip()
        if not stripped:
            return inner
        lead = inner[: len(inner) - len(inner.lstrip())]
        trail = inner[len(inner.rstrip()) :]
        return f"{lead}*{stripped}*{trail}"
    if tag == "code":
        stripped = inner.strip()
        return f"`{stripped}`" if stripped else inner
    if tag in ("del", "s"):
        stripped = inner.strip()
        if not stripped:
            return inner
        lead = inner[: len(inner) - len(inner.lstrip())]
        trail = inner[len(inner.rstrip()) :]
        return f"{lead}~~{stripped}~~{trail}"
    if tag == "a" or role == "link":
        stripped = inner.strip()
        uri = (getattr(node, "link_uri", "") or node.attrs.get("href", "")).strip()
        if stripped and uri.startswith(("http://", "https://")) and stripped != uri:
            lead = inner[: len(inner) - len(inner.lstrip())]
            trail = inner[len(inner.rstrip()) :]
            return f"{lead}[{stripped}]({uri}){trail}"
    if tag == "br":
        return "\n"
    return inner


def _collect_pre_text(node: NodeAdapter) -> str:
    """完整提取 <pre> 代码块原始文本，保留缩进与换行。"""
    kids = node.children()
    if not kids:
        return node.text
    parts = [_collect_pre_text(ch) for ch in kids]
    return "".join(parts)


def _find_code_lang(pre_node: NodeAdapter) -> str:
    """尝试从 <pre> 或其子 <code> 的 class（如 language-python）提取代码语言。"""
    for nd in [pre_node, *pre_node.children()[:4]]:
        cls = nd.attrs.get("class", "")
        if m := re.search(r"\blanguage-([a-zA-Z0-9_+-]+)", cls):
            return m.group(1)
    return ""


def extract_markdown_blocks(root: NodeAdapter) -> list[str]:
    """依据 HTML 语义标签将 prose 容器还原为干净标准 Markdown 块列表。"""
    blocks: list[str] = []

    def walk(nd: NodeAdapter, depth: int = 0) -> None:
        if depth > 22:
            return
        role = nd.role
        if role in ("tool bar", "push button", "toggle button", "menu", "entry"):
            return
        tag = nd.attrs.get("tag", "").lower()

        if tag == "pre" or role == "pre":
            code = _collect_pre_text(nd).strip("\n")
            if code:
                lang = _find_code_lang(nd)
                blocks.append(f"```{lang}\n{code}\n```")
            return

        if tag == "hr" or role == "separator":
            blocks.append("---")
            return

        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            txt = re.sub(r"\s+", " ", _collect_inline(nd)).strip()
            if txt:
                lvl = min(4, int(tag[1]))
                blocks.append(f"{'#' * lvl} {txt}")
            return

        if tag == "p" or role == "paragraph":
            txt = re.sub(r"[ \t]+", " ", _collect_inline(nd)).strip()
            if txt:
                blocks.append(txt)
            return

        if tag == "blockquote":
            txt = re.sub(r"[ \t]+", " ", _collect_inline(nd)).strip()
            if txt:
                blocks.append("\n".join(f"> {ln}" for ln in txt.splitlines()))
            return

        if tag in ("ul", "ol"):
            items: list[str] = []
            idx = 0
            for ch in nd.children()[:80]:
                ctag = ch.attrs.get("tag", "").lower()
                if ctag == "li" or ch.role == "list item":
                    idx += 1
                    txt = re.sub(r"[ \t]+", " ", _collect_inline(ch)).strip()
                    if txt:
                        prefix = f"{idx}. " if tag == "ol" else "- "
                        items.append(prefix + txt)
            if items:
                blocks.append("\n".join(items))
            return

        if tag == "li" or role == "list item":
            txt = re.sub(r"[ \t]+", " ", _collect_inline(nd)).strip()
            if txt:
                blocks.append(f"- {txt}")
            return

        if tag == "table" or role == "table":
            rows: list[str] = []
            for r in _descendants_by_tag(nd, "tr"):
                cells = [re.sub(r"\s+", " ", _collect_inline(c)).strip() for c in r.children() if c.attrs.get("tag", "").lower() in ("th", "td")]
                if cells:
                    rows.append("| " + " | ".join(cells) + " |")
                    if len(rows) == 1:
                        rows.append("| " + " | ".join("---" for _ in cells) + " |")
            if rows:
                blocks.append("\n".join(rows))
            return

        kids = nd.children()
        if not kids:
            txt = nd.text.strip()
            if txt:
                blocks.append(txt)
            return

        for ch in kids[:120]:
            walk(ch, depth + 1)

    walk(root)
    return blocks


def _descendants_by_tag(root: NodeAdapter, target_tag: str, max_depth: int = 8) -> list[NodeAdapter]:
    out: list[NodeAdapter] = []

    def walk(nd: NodeAdapter, d: int = 0) -> None:
        if d > max_depth:
            return
        if nd.attrs.get("tag", "").lower() == target_tag:
            out.append(nd)
            return
        for ch in nd.children()[:80]:
            walk(ch, d + 1)

    walk(root)
    return out


def parse_article(conv_id: str, posinset: int, art: NodeAdapter) -> MessageSnapshot | None:
    """将单条 article 节点解析为确定性 MessageSnapshot（优先取 prose 语义容器，零黑名单猜测）。"""
    role = ""
    completed = False
    ts = ""
    msg_epoch = 0.0
    prose_nodes: list[NodeAdapter] = []

    def inspect(nd: NodeAdapter, depth: int = 0) -> None:
        nonlocal role, completed, ts, msg_epoch
        if depth > 8:
            return
        r = nd.role
        nm = nd.name.strip()
        attrs = nd.attrs
        cls = attrs.get("class", "")
        tag = attrs.get("tag", "").lower()

        if r == "heading" and nm:
            if nm.startswith("You said:"):
                role = "user"
            elif nm.startswith("Claude responded:"):
                role = "assistant"
            return

        if r == "tool bar" or attrs.get("xml-roles") == "toolbar":
            if nm == "Message actions" or len(nd.children()) >= 2:
                completed = True
                for tnode in _descendants_by_tag(nd, "time", max_depth=3):
                    if dt := tnode.attrs.get("datetime", ""):
                        ts, msg_epoch = parse_iso_time(dt)
                        break
            return

        if re.search(r"(?:^|\s)prose(?:\s|$)", cls):
            prose_nodes.append(nd)
            return

        if tag == "time" and not ts:
            if dt := attrs.get("datetime", ""):
                ts, msg_epoch = parse_iso_time(dt)

        for ch in nd.children()[:40]:
            inspect(ch, depth + 1)

    inspect(art)

    if role == "user":
        return MessageSnapshot(conv_id=conv_id, posinset=posinset, role="user", blocks=(), completed=completed, ts=ts, msg_epoch=msg_epoch)

    blocks: list[str] = []
    if prose_nodes:
        for pn in prose_nodes:
            blocks.extend(extract_markdown_blocks(pn))
    elif completed:
        # 仅在已完成态且确实找不到 prose（防未来官方改类名）时才启用降级兜底；
        # 流式未完成态绝不兜底，100% 物理拦截 Untangling / Weighing / Running 等思考加载动画！
        for ch in art.children()[:20]:
            if ch.role not in ("heading", "tool bar"):
                blocks.extend(extract_markdown_blocks(ch))
        blocks = [b for b in blocks if not b.lower().startswith(("claude responded:", "you said:"))]
    else:
        return None

    if role != "assistant":
        # 刚吐出首字、sr-only heading 尚未挂上时，若已有正文块仍可识别为 assistant
        if not completed and blocks:
            role = "assistant"
        else:
            return None

    if not blocks:
        return None
    if posinset <= 0:
        # 极端兜底（若某版本取消 posinset），用首段短指纹稳定编号
        posinset = abs(hash(blocks[0][:64])) % 100000 + 100000

    return MessageSnapshot(
        conv_id=conv_id,
        posinset=posinset,
        role="assistant",
        blocks=tuple(blocks),
        completed=completed,
        ts=ts,
        msg_epoch=msg_epoch,
    )


def extract_latest_snapshot(app: NodeAdapter | None) -> MessageSnapshot | None:
    """单帧端到端快照提取：app -> chat document (URI) -> feed -> max(posinset) article。"""
    doc, conv_id = find_chat_document(app)
    if doc is None or not conv_id:
        return None
    feed = find_feed_node(doc)
    if feed is None:
        return None
    arts = collect_articles(feed)
    if not arts:
        return None
    # 始终取 posinset 最大的尾部消息（兼容虚拟列表只保留最近 ~15 条）
    pos, art = max(arts, key=lambda x: x[0])
    return parse_article(conv_id, pos, art)


@dataclass
class _ActiveStream:
    emit_key: str
    conv_id: str
    posinset: int
    sent_blk: int = 0
    sent_chr: int = 0
    next_seq: int = 0
    sent_blocks_snap: list[str] = field(default_factory=list)
    last_text: str = ""
    stale_since: float = 0.0


class CollectorStateMachine:
    """确定性有限状态机：将连续快照流转化为幂等、有序、零重复、零漏翻的句级翻译事件。"""

    def __init__(self, done_keys: Iterable[str] = (), recent_user_window: float = 180.0, stale_finish_sec: float = 2.8) -> None:
        self.done_keys: set[str] = set(done_keys)
        self.seen_convs: set[str] = set()
        self.baselines: set[str] = set()
        self.active: _ActiveStream | None = None
        self.recent_user_window = recent_user_window
        self.stale_finish_sec = stale_finish_sec
        self._last_user_wall_ts = 0.0
        self._bootstrapped_once = False

    def sync_remote_state(self, done_keys: Iterable[str], last_user_ts: float = 0.0) -> None:
        self.done_keys.update(str(k) for k in done_keys if k)
        if last_user_ts > self._last_user_wall_ts:
            self._last_user_wall_ts = last_user_ts

    def on_snapshot(self, snap: MessageSnapshot | None, now: float, wall_now: float | None = None) -> list[EmitEvent]:
        if snap is None:
            return []
        if wall_now is None:
            wall_now = time.time()

        # 若最后一条是用户发言：标记该对话已进入观察态（紧随其后的助手回复绝不当基线跳过）
        if snap.role == "user":
            self.seen_convs.add(snap.conv_id)
            self._bootstrapped_once = True
            return []

        full_en = snap.full_en
        if not full_en.strip():
            return []

        key = snap.msg_key

        # 处理新对话首条消息 URL 从 __new__ -> <uuid> 的平滑承接（绝不重翻、绝不漏翻）
        if (
            self.active is not None
            and self.active.conv_id == "__new__"
            and snap.conv_id != "__new__"
            and snap.posinset == self.active.posinset
            and self._is_prefix_continuation(self.active.last_text, full_en)
        ):
            self.active.conv_id = snap.conv_id
            self.seen_convs.add(snap.conv_id)
            # 同步把新 uuid 键记作同一条流（保留原 emit_key 让前端原地无缝接力）
            key = self.active.emit_key

        if key in self.done_keys or snap.msg_key in self.done_keys or snap.msg_key in self.baselines:
            # 关键修复：即使该条消息已翻完，也必须登记已观察过当前对话，防止后续新回复被误判成“初次进老对话基线”！
            self.seen_convs.add(snap.conv_id)
            self._bootstrapped_once = True
            return []

        # 首次进入一个对话时的基线判定
        if snap.conv_id not in self.seen_convs:
            self.seen_convs.add(snap.conv_id)
            is_first_boot = not self._bootstrapped_once
            self._bootstrapped_once = True
            if snap.completed:
                # 新鲜消息双保险：官方消息时间戳在 3 分钟内，或冷启动且用户 3 分钟内刚发过消息 -> 立刻翻译，绝不吞掉！
                is_fresh_msg = snap.msg_epoch > 0 and (0 <= (wall_now - snap.msg_epoch) <= self.recent_user_window)
                recently_asked = is_first_boot and (wall_now - self._last_user_wall_ts) <= self.recent_user_window
                if not (is_fresh_msg or recently_asked):
                    self.baselines.add(snap.msg_key)
                    return []
                self.done_keys.add(snap.msg_key)
                return [EmitEvent(msg_key=snap.msg_key, seq=0, seg=full_en, sep="\n\n", full_en=full_en, final=True, ts=snap.ts)]

        self._bootstrapped_once = True

        events: list[EmitEvent] = []

        # 切换到一条全新的活跃助手回复（若旧流尚未封口，先自动发 final=True 归档，绝不留悬空“翻译中”卡片）
        if self.active is None or (self.active.emit_key != key and (self.active.conv_id, self.active.posinset) != (snap.conv_id, snap.posinset)):
            if self.active is not None:
                old = self.active
                if old.next_seq > 0:
                    events.append(EmitEvent(msg_key=old.emit_key, seq=old.next_seq, seg="", sep="", full_en=old.last_text, final=True))
                self.done_keys.add(old.emit_key)
            self.active = _ActiveStream(
                emit_key=snap.msg_key,
                conv_id=snap.conv_id,
                posinset=snap.posinset,
                last_text=full_en,
                stale_since=now,
            )

        st = self.active
        blocks = snap.blocks

        # 前缀强一致性守护：若已发出的前序段落被前端整体重写/替换（如临时占位消失），绝不跳过新段落，而是原地 reset 重译！
        need_reset = False
        if st.sent_blocks_snap:
            if len(blocks) < len(st.sent_blocks_snap):
                need_reset = True
            else:
                for i, prev_blk in enumerate(st.sent_blocks_snap):
                    if not self._is_prefix_continuation(prev_blk, blocks[i]):
                        need_reset = True
                        break
        elif st.sent_chr > 0 and st.sent_blk < len(blocks):
            if not self._is_prefix_continuation(st.last_text, full_en):
                need_reset = True

        pending_reset = False
        if need_reset:
            st.sent_blk = 0
            st.sent_chr = 0
            st.sent_blocks_snap.clear()
            st.next_seq += 1
            pending_reset = True

        if full_en != st.last_text:
            st.last_text = full_en
            st.stale_since = now

        def emit(seg: str, sep: str, final: bool) -> None:
            nonlocal pending_reset
            events.append(
                EmitEvent(
                    msg_key=st.emit_key,
                    seq=st.next_seq,
                    seg=seg,
                    sep=sep,
                    full_en=full_en,
                    final=final,
                    ts=snap.ts,
                    reset=pending_reset,
                )
            )
            pending_reset = False
            st.next_seq += 1

        def flush_until(until_blk: int, final: bool) -> None:
            if st.sent_blk < until_blk:
                if st.sent_chr > 0:
                    rem0 = blocks[st.sent_blk][st.sent_chr :].strip()
                    st.sent_blocks_snap.append(blocks[st.sent_blk])
                    st.sent_blk += 1
                    st.sent_chr = 0
                    if rem0 and len(re.findall(r"[A-Za-z0-9\u4e00-\u9fff]", rem0)) >= 1:
                        is_last = final and (st.sent_blk >= until_blk)
                        emit(rem0, "", is_last)
                        if is_last:
                            return
                if st.sent_blk < until_blk:
                    rest = "\n\n".join(blocks[st.sent_blk : until_blk]).strip()
                    st.sent_blocks_snap.extend(blocks[st.sent_blk : until_blk])
                    st.sent_blk = until_blk
                    st.sent_chr = 0
                    emit(rest, "\n\n", final)
                    return
            if final:
                emit("", "", True)

        # 完成条件：官方 Message actions 工具栏出现，或文本停稳超过阈值
        if snap.completed or (now - st.stale_since >= self.stale_finish_sec):
            flush_until(len(blocks), True)
            self.done_keys.add(st.emit_key)
            self.done_keys.add(snap.msg_key)
            self.active = None
            return events

        # 1. 已写完的前序完整段落立刻整段送翻
        if len(blocks) - 1 > st.sent_blk:
            flush_until(len(blocks) - 1, False)

        # 2. 正在吐字的末尾段进行句级同声传译
        if st.sent_blk == len(blocks) - 1:
            sent, new_off = split_ready_sentences(blocks[-1], st.sent_chr)
            if sent and len(re.findall(r"[A-Za-z]", sent)) >= 4:
                sep = "\n\n" if st.sent_chr == 0 else ""
                st.sent_chr = new_off
                emit(sent, sep, False)

        return events

    @staticmethod
    def _is_prefix_continuation(prev_text: str, new_text: str) -> bool:
        a = re.sub(r"\s+", " ", prev_text.strip())
        b = re.sub(r"\s+", " ", new_text.strip())
        if not a or not b:
            return False
        head = a[: min(40, len(a))]
        return b.startswith(head) or a.startswith(b[: min(40, len(b))])


# ==============================================================================
#  极薄 Linux AT-SPI2 运行时适配器与 systemd 原生看门狗（仅主进程运行时加载）
# ==============================================================================
class AtspiNode:
    """将真实 libatspi2 Accessible 封装为 NodeAdapter（单线程调用，吞掉瞬态 D-Bus 异常）。"""

    __slots__ = ("_acc", "_atspi", "_role", "_name", "_attrs", "_uri")

    def __init__(self, acc, atspi_mod) -> None:
        self._acc = acc
        self._atspi = atspi_mod
        self._role: str | None = None
        self._name: str | None = None
        self._attrs: dict[str, str] | None = None
        self._uri: str | None = None

    @property
    def role(self) -> str:
        if self._role is None:
            try:
                self._role = self._acc.get_role_name() or ""
            except Exception:
                self._role = ""
        return self._role

    @property
    def name(self) -> str:
        if self._name is None:
            try:
                self._name = self._acc.get_name() or ""
            except Exception:
                self._name = ""
        return self._name

    @property
    def attrs(self) -> dict[str, str]:
        if self._attrs is None:
            try:
                self._attrs = dict(self._acc.get_attributes() or {})
            except Exception:
                self._attrs = {}
        return self._attrs

    @property
    def doc_uri(self) -> str:
        if self._uri is None:
            self._uri = ""
            try:
                # 优先用非弃用接口 get_document_attribute_value；兜底 get_document_attributes
                u = self._atspi.Document.get_document_attribute_value(self._acc, "URI")
                self._uri = u or ""
            except Exception:
                try:
                    da = self._atspi.Document.get_document_attributes(self._acc) or {}
                    self._uri = str(da.get("URI", "") or da.get("DocURL", ""))
                except Exception:
                    self._uri = ""
        return self._uri

    @property
    def link_uri(self) -> str:
        try:
            hl = self._acc.get_hyperlink()
            if hl:
                u = (hl.get_uri(0) or "").strip()
                if u.startswith(("http://", "https://")):
                    return u
        except Exception:
            pass
        return ""

    @property
    def text(self) -> str:
        nm = self.name
        if nm:
            return nm
        try:
            nc = self._atspi.Text.get_character_count(self._acc)
            if 0 < nc < 32000:
                return self._atspi.Text.get_text(self._acc, 0, nc) or ""
        except Exception:
            pass
        return ""

    def children(self) -> list["AtspiNode"]:
        out: list[AtspiNode] = []
        try:
            cc = self._acc.get_child_count()
            for i in range(min(cc, 120)):
                ch = self._acc.get_child_at_index(i)
                if ch is not None:
                    out.append(AtspiNode(ch, self._atspi))
        except Exception:
            pass
        return out


def sd_notify(msg: str) -> None:
    """向 systemd 原生 NOTIFY_SOCKET 发送 READY=1 / WATCHDOG=1 报文（零第三方依赖）。"""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(msg.encode("utf-8"), addr)
    except OSError:
        pass


def http_json(path: str, method: str = "GET", body: dict | None = None, timeout: float = 3.0) -> dict | None:
    try:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{TRANSLATOR_BASE}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def find_active_input_box(doc: AtspiNode | None) -> dict | None:
    """从当前 Claude 文档无障碍树提取实时聚焦/主输入框坐标（零侵入，供宿主机原生输入条像素级跟随）。"""
    if doc is None:
        return None
    try:
        atspi = doc._atspi
        dc = doc._acc.get_component_iface()
        if not dc:
            return None
        wse = dc.get_extents(atspi.CoordType.SCREEN)
        if wse.width < 200 or wse.height < 160:
            return None

        best: dict | None = None
        stack = [(doc._acc, 0)]
        visited = 0
        while stack and visited < 1800:
            acc, depth = stack.pop()
            if acc is None or depth > 28:
                continue
            visited += 1
            try:
                st = acc.get_state_set()
                editable = bool(st and st.contains(atspi.StateType.EDITABLE))
                focused = bool(st and st.contains(atspi.StateType.FOCUSED))
                if editable:
                    role = (acc.get_role_name() or "").lower()
                    attrs = acc.get_attributes() or {}
                    xrole = (attrs.get("xml-roles") or "").lower()
                    if role in ("entry", "text", "paragraph", "document web") or "textbox" in xrole:
                        comp = acc.get_component_iface()
                        if comp:
                            se = comp.get_extents(atspi.CoordType.SCREEN)
                            if se.width >= 120 and se.height >= 16:
                                cand = {
                                    "x": int(se.x),
                                    "y": int(se.y),
                                    "w": int(se.width),
                                    "h": int(se.height),
                                    "rel_x": int(se.x - wse.x),
                                    "rel_y": int(se.y - wse.y),
                                    "win_w": int(wse.width),
                                    "win_h": int(wse.height),
                                    "focused": focused,
                                }
                                if focused:
                                    return cand
                                # 优先选择最接近主提示词输入框的大宽度 textbox
                                if best is None or cand["w"] > best["w"]:
                                    best = cand
                cc = acc.get_child_count()
                if cc > 160:
                    continue
                for i in range(cc - 1, -1, -1):
                    ch = acc.get_child_at_index(i)
                    if ch is not None:
                        stack.append((ch, depth + 1))
            except Exception:
                continue
        return best
    except Exception:
        return None


def find_claude_app(atspi_mod) -> AtspiNode | None:
    try:
        desk = atspi_mod.get_desktop(0)
        if not desk:
            return None
        for i in range(desk.get_child_count()):
            ch = desk.get_child_at_index(i)
            if not ch:
                continue
            nm = (ch.get_name() or "").lower()
            if nm == "claude-desktop" or ("claude" in nm and "panel" not in nm):
                return AtspiNode(ch, atspi_mod)
    except Exception:
        pass
    return None


def run_daemon() -> None:
    """纯无头采集守护主循环：单线程独占 libatspi2 + 自适应频率 + systemd 看门狗。"""
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi

    stop_flag = [False]
    signal.signal(signal.SIGTERM, lambda *_: stop_flag.__setitem__(0, True))
    signal.signal(signal.SIGINT, lambda *_: stop_flag.__setitem__(0, True))

    fsm = CollectorStateMachine()
    if st := http_json("/reader/state", timeout=2.0):
        fsm.sync_remote_state(st.get("done_keys", []), float(st.get("last_user_ts", 0.0)))

    sd_notify("READY=1")
    last_wd = last_sync = 0.0
    fast_until = time.monotonic() + 8.0

    # 缓存 doc/feed 句柄减少空闲时 D-Bus 树遍历；每 3 秒或异常时轻量校验
    cached_doc: AtspiNode | None = None
    cached_feed: AtspiNode | None = None
    cached_cid = ""
    located_at = 0.0
    last_box_scan = 0.0
    last_box_push = 0.0
    last_box_sig: tuple | None = None

    while not stop_flag[0]:
        now = time.monotonic()
        if now - last_wd >= 3.0:
            last_wd = now
            sd_notify("WATCHDOG=1")
            http_json("/reader/ping", "POST", {}, timeout=1.2)

        if now - last_sync >= 4.0:
            last_sync = now
            if st := http_json("/reader/state", timeout=1.2):
                old_u = fsm._last_user_wall_ts
                fsm.sync_remote_state(st.get("done_keys", []), float(st.get("last_user_ts", 0.0)))
                if fsm._last_user_wall_ts > old_u:
                    # 刚收到用户输入法发出的消息，立刻进入 25 秒高频实时捕捉模式
                    fast_until = max(fast_until, now + 25.0)
                    cached_feed = None

        interval = 0.055 if (fsm.active is not None or now < fast_until) else 0.28
        time.sleep(interval)
        if stop_flag[0]:
            break

        try:
            snap: MessageSnapshot | None = None
            need_locate = cached_doc is None or cached_feed is None or (fsm.active is None and now - located_at >= 3.0)
            if not need_locate and cached_doc is not None:
                # 轻量检查 URI 是否切换了对话（不看标题！）
                cached_doc._uri = None
                cid_now = parse_conv_id(cached_doc.doc_uri)
                if not cid_now or cid_now != cached_cid:
                    need_locate = True

            if need_locate:
                located_at = now
                app = find_claude_app(Atspi)
                doc, cid = find_chat_document(app)
                feed = find_feed_node(doc) if doc else None
                cached_doc, cached_feed, cached_cid = doc, feed, cid

            # 轻量同步当前 Claude 真实输入框坐标（变动立刻上报，平时每 2 秒保活）
            if cached_doc is not None and (now - last_box_scan >= 0.45):
                last_box_scan = now
                box = find_active_input_box(cached_doc)
                if box:
                    sig = (box["rel_x"], box["rel_y"], box["w"], box["h"], box["win_w"], box["win_h"])
                    if sig != last_box_sig or (now - last_box_push >= 2.0):
                        last_box_sig = sig
                        last_box_push = now
                        http_json("/reader/input-box", "POST", box, timeout=1.0)

            if cached_feed is not None and cached_cid:
                arts = collect_articles(cached_feed)
                if arts:
                    pos, art = max(arts, key=lambda x: x[0])
                    snap = parse_article(cached_cid, pos, art)
                else:
                    cached_feed = None

            events = fsm.on_snapshot(snap, now=time.monotonic())
            if events:
                fast_until = max(fast_until, time.monotonic() + 20.0)
                for ev in events:
                    http_json(
                        "/reader/ingest",
                        "POST",
                        {
                            "msg_key": ev.msg_key,
                            "seq": ev.seq,
                            "seg": ev.seg,
                            "sep": ev.sep,
                            "full_en": ev.full_en,
                            "final": ev.final,
                            "source": "auto",
                            "ts": ev.ts,
                            "reset": ev.reset,
                        },
                        timeout=3.0,
                    )
        except Exception:
            cached_doc = cached_feed = None
            cached_cid = ""
            time.sleep(0.2)


if __name__ == "__main__":
    run_daemon()
