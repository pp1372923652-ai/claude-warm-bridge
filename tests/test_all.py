#!/usr/bin/env python3
"""Claude 隔离桌面第一性原理全套自动化回归测试套件。

用法：
  python tests/test_all.py          # 运行全部纯离线单元与契约回归测试（~1秒，零副作用）
  python tests/test_all.py --live   # 额外运行真机端到端验证（笼内服务、混沌自愈、9句防抢答、Windows磁吸）
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from dataclasses import dataclass, field

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import cage_a11y_collector as col  # noqa: E402
import cage_translator_daemon as tr  # noqa: E402


@dataclass
class MockNode:
    """实现 NodeAdapter 协议的纯内存测试节点，精确复现真实 Claude Desktop AT-SPI2 树。"""

    role: str
    name: str = ""
    attrs: dict[str, str] = field(default_factory=dict)
    doc_uri: str = ""
    link_uri: str = ""
    text_val: str = ""
    kids: list["MockNode"] = field(default_factory=list)

    @property
    def text(self) -> str:
        return self.text_val or self.name

    def children(self) -> list["MockNode"]:
        return list(self.kids)


def make_assistant_article(
    pos: int,
    total: int,
    prose_kids: list[MockNode],
    completed: bool = True,
    with_noise: bool = True,
    dt: str = "2026-12-28T05:38:08.962Z",
) -> MockNode:
    row_kids: list[MockNode] = [
        MockNode("heading", name="Claude responded: ...", attrs={"tag": "h3", "class": "sr-only"}),
        MockNode("section", attrs={"tag": "div", "class": "prose _4650z _4650j"}, kids=prose_kids),
    ]
    if with_noise:
        row_kids.append(MockNode("section", attrs={"tag": "div", "class": "_h8w0n"}, kids=[MockNode("static", name="How is Claude doing this session?")]))
    if completed:
        row_kids.append(
            MockNode(
                "tool bar",
                name="Message actions",
                attrs={"xml-roles": "toolbar", "tag": "div"},
                kids=[
                    MockNode("push button", name="Copy"),
                    MockNode("push button", name="Retry"),
                    MockNode("static", attrs={"tag": "time", "datetime": dt}, kids=[MockNode("static", name="10:38 PM")]),
                ],
            )
        )
    return MockNode(
        "article",
        name=f"Message {pos} of {total}",
        attrs={"tag": "article", "xml-roles": "article", "posinset": str(pos), "setsize": str(total)},
        kids=[MockNode("section", attrs={"class": "group/message-row"}, kids=row_kids)],
    )


def make_user_article(pos: int, total: int, text: str) -> MockNode:
    return MockNode(
        "article",
        name=f"Message {pos} of {total}",
        attrs={"tag": "article", "xml-roles": "article", "posinset": str(pos), "setsize": str(total)},
        kids=[
            MockNode("heading", name=f"You said: {text}", attrs={"tag": "h3"}),
            MockNode("section", kids=[MockNode("paragraph", kids=[MockNode("static", name=text)])]),
        ],
    )


def make_claude_app(doc_uri: str, doc_title: str, articles: list[MockNode], extra_empty_sections: int = 0) -> MockNode:
    """构造与真实 Electron Claude Desktop 拓扑一致的 Mock 应用树（含外层空壳 claude-ui://）。"""
    feed_kids: list[MockNode] = [MockNode("section", kids=[MockNode("section") for _ in range(5)]) for _ in range(extra_empty_sections)]
    feed_kids.append(MockNode("section", kids=articles))
    chat_doc = MockNode(
        "document web",
        name=doc_title,
        doc_uri=doc_uri,
        kids=[
            MockNode(
                "panel",
                name="Chat messages",
                attrs={"xml-roles": "feed", "setsize": str(len(articles))},
                kids=feed_kids,
            )
        ],
    )
    return MockNode(
        "application",
        name="claude-desktop",
        kids=[
            MockNode(
                "frame",
                name=doc_title,
                kids=[
                    # 外层 Electron 空壳（过去失焦时常被误抓）
                    MockNode("document web", name="Claude", doc_uri="claude-ui://bundle/main_window/index.html", kids=[MockNode("section")]),
                    # 真实对话网页
                    chat_doc,
                    # 空副文档
                    MockNode("document web", name="", doc_uri=""),
                ],
            )
        ],
    )


class CollectorContractTests(unittest.TestCase):
    """覆盖无头确定性采集器的 9 大真实历史故障场景。"""

    def test_01_ignore_electron_shell_doc_and_extract_uuid(self):
        art = make_assistant_article(2, 2, [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="Good evening! How can I help you tonight?")])])
        app = make_claude_app("https://claude.ai/chat/c30afcfb-f874-3ac2-b726-152517fed4f3", "Why the night sky is dark - Claude", [art], extra_empty_sections=8)
        snap = col.extract_latest_snapshot(app)
        self.assertIsNotNone(snap)
        self.assertEqual(snap.conv_id, "c30afcfb-f874-3ac2-b726-152517fed4f3")
        self.assertEqual(snap.posinset, 2)
        self.assertEqual(snap.msg_key, "c30afcfb-f874-3ac2-b726-152517fed4f3#M2")
        self.assertTrue(snap.completed)
        self.assertEqual(snap.full_en, "Good evening! How can I help you tonight?")

    def test_02_async_title_rename_never_duplicates_or_drops(self):
        """复现场景：新对话中途 Claude 后台把标题从 'Claude' 异步改成 'Greeting'。"""
        fsm = col.CollectorStateMachine()
        uri = "https://claude.ai/chat/aaa-111"
        # 1. 用户发消息（标题还是 Claude）
        app_u = make_claude_app(uri, "Claude", [make_user_article(1, 1, "Good evening")])
        self.assertEqual(fsm.on_snapshot(col.extract_latest_snapshot(app_u), now=1.0), [])

        # 2. Claude 开始流式输出第一句（标题仍是 Claude）
        art1 = make_assistant_article(
            2, 2,
            [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="Good evening! How can I help you tonight? Let me know what you need.")])],
            completed=False,
        )
        evs1 = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Claude", [art1])), now=1.2)
        self.assertEqual(len(evs1), 1)
        self.assertEqual(evs1[0].msg_key, "aaa-111#M2")
        self.assertFalse(evs1[0].final)

        # 3. 此时标题异步改成 "Greeting - Claude" 且回复完成 -> 必须接续同一 msg_key，只发尾句+final，绝不重翻！
        art2 = make_assistant_article(
            2, 2,
            [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="Good evening! How can I help you tonight? Let me know what you need. Happy to help!")])],
            completed=True,
        )
        evs2 = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Greeting - Claude", [art2])), now=1.6)
        self.assertEqual(len(evs2), 1)
        self.assertEqual(evs2[0].msg_key, "aaa-111#M2")
        self.assertTrue(evs2[0].final)
        self.assertNotIn("Good evening!", evs2[0].seg)

        # 4. 后续重复帧完全幂等返回空
        self.assertEqual(fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Greeting - Claude", [art2])), now=2.0), [])

    def test_03_new_url_transition_to_uuid_seamless(self):
        """复现场景：新对话首句刚发出时 URL 是 /new，0.3 秒后跳转到 /chat/<uuid>。"""
        fsm = col.CollectorStateMachine()
        fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app("https://claude.ai/new", "Claude", [make_user_article(1, 1, "Hi")])), now=1.0)

        p1 = "Sure, I can walk you through this step by step. First, let's check the basics."
        art1 = make_assistant_article(2, 2, [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name=p1)])], completed=False)
        evs1 = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app("https://claude.ai/new", "Claude", [art1])), now=1.2)
        self.assertEqual(len(evs1), 1)
        self.assertEqual(evs1[0].msg_key, "__new__#M2")

        p2 = p1 + " And then we verify every layer carefully."
        art2 = make_assistant_article(2, 2, [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name=p2)])], completed=True)
        evs2 = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app("https://claude.ai/chat/bbb-222", "Basics - Claude", [art2])), now=1.5)
        self.assertEqual(len(evs2), 1)
        self.assertEqual(evs2[0].msg_key, "__new__#M2")
        self.assertTrue(evs2[0].final)
        # 切换后新键 bbb-222#M2 也已记入 done_keys，后续帧绝不重复翻译
        self.assertEqual(fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app("https://claude.ai/chat/bbb-222", "Basics - Claude", [art2])), now=2.0), [])

    def test_04_virtualized_list_message_50_to_58(self):
        """复现场景：长对话触发虚拟滚动，DOM 里永远只有最近 15 个 article，第 50~58 条不撞下标。"""
        fsm = col.CollectorStateMachine()
        uri = "https://claude.ai/chat/long-chat"
        # 虚拟列表只渲染 42..56（共 15 条），作为老对话先建基线
        arts = [
            make_assistant_article(i, 56, [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name=f"Reply number {i} with enough English text.")])])
            for i in range(42, 57, 2)
        ]
        self.assertEqual(fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Long", arts)), now=1.0), [])

        # 新来第 58 条（依然是虚拟列表最后一个节点）-> 必须立即识别为 M58 并翻译！
        arts_new = arts[1:] + [
            make_assistant_article(58, 58, [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="This is brand new message fifty eight.")])], completed=True)
        ]
        evs = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Long", arts_new)), now=2.0)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].msg_key, "long-chat#M58")
        self.assertIn("fifty eight", evs[0].seg)

    def test_05_markdown_inline_formatting_and_code_blocks_no_extra_newlines(self):
        """复现场景：段内斜体/粗体/行内代码不拆出多余换行；代码块原样保留；UI 噪音完全过滤。"""
        prose_kids = [
            MockNode("heading", attrs={"tag": "h2"}, kids=[MockNode("static", name="Key Idea")]),
            MockNode(
                "paragraph",
                attrs={"tag": "p"},
                kids=[
                    MockNode("static", name="The universe "),
                    MockNode("static", attrs={"tag": "em"}, kids=[MockNode("static", name="isn't")]),
                    MockNode("static", name=" infinitely old, says "),
                    MockNode("static", attrs={"tag": "strong"}, kids=[MockNode("static", name="Olbers' paradox")]),
                    MockNode("static", name=" using "),
                    MockNode("static", attrs={"tag": "code"}, kids=[MockNode("static", name="c = 3e8")]),
                    MockNode("static", name="."),
                ],
            ),
            MockNode("pre", attrs={"tag": "pre"}, kids=[MockNode("code", attrs={"tag": "code", "class": "language-python"}, kids=[MockNode("static", name="print('hello')\n")])]),
            MockNode(
                "list",
                attrs={"tag": "ul"},
                kids=[
                    MockNode("list item", attrs={"tag": "li"}, kids=[MockNode("static", name="First point")]),
                    MockNode("list item", attrs={"tag": "li"}, kids=[MockNode("static", name="Second point")]),
                ],
            ),
        ]
        art = make_assistant_article(4, 4, prose_kids, completed=True, with_noise=True)
        snap = col.extract_latest_snapshot(make_claude_app("https://claude.ai/chat/md-1", "Sky", [art]))
        self.assertIsNotNone(snap)
        self.assertEqual(snap.blocks[0], "## Key Idea")
        self.assertEqual(snap.blocks[1], "The universe *isn't* infinitely old, says **Olbers' paradox** using `c = 3e8`.")
        self.assertEqual(snap.blocks[2], "```python\nprint('hello')\n```")
        self.assertEqual(snap.blocks[3], "- First point\n- Second point")
        self.assertNotIn("How is Claude doing", snap.full_en)

    def test_06_sentence_splitter_avoids_abbreviations_and_decimals(self):
        text = "Mr. Abara walked 3.14 miles to the lighthouse. His granddaughter asked why he brought two cups."
        seg, off = col.split_ready_sentences(text, 0)
        self.assertEqual(seg, "Mr. Abara walked 3.14 miles to the lighthouse.")
        self.assertEqual(text[off:], "His granddaughter asked why he brought two cups.")

    def test_07_cold_start_catches_recent_reply_but_skips_old_history(self):
        art = make_assistant_article(2, 2, [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="Good evening! How can I help you tonight?")])], completed=True)
        snap = col.extract_latest_snapshot(make_claude_app("https://claude.ai/chat/recent-1", "Greeting", [art]))

        # 老对话（无近期用户发言）-> 建基线不回翻
        fsm_old = col.CollectorStateMachine()
        fsm_old.sync_remote_state([], last_user_ts=time.time() - 600)
        self.assertEqual(fsm_old.on_snapshot(snap, now=1.0), [])

        # 用户 20 秒前刚发过消息且尚未翻译 -> 立刻补翻
        fsm_recent = col.CollectorStateMachine()
        fsm_recent.sync_remote_state([], last_user_ts=time.time() - 20)
        evs = fsm_recent.on_snapshot(snap, now=1.0)
        self.assertEqual(len(evs), 1)
        self.assertTrue(evs[0].final)

    def test_08_switching_message_closes_previous_active_stream(self):
        fsm = col.CollectorStateMachine()
        u1 = "https://claude.ai/chat/c1"
        fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(u1, "C1", [make_user_article(1, 1, "Q1")])), now=1.0)
        a1 = make_assistant_article(2, 2, [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="First complete sentence here. And still typing more words")])], completed=False)
        evs1 = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(u1, "C1", [a1])), now=1.2)
        self.assertEqual(len(evs1), 1)
        self.assertFalse(evs1[0].final)

        # 未等 a1 出现 toolbar，直接出现新回复 M4 -> 先把 M2 自动封口，再发 M4
        a2 = make_assistant_article(4, 4, [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="Second answer finished cleanly.")])], completed=True)
        evs2 = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(u1, "C1", [a2])), now=2.0)
        self.assertEqual(len(evs2), 2)
        self.assertEqual((evs2[0].msg_key, evs2[0].final), ("c1#M2", True))
        self.assertEqual((evs2[1].msg_key, evs2[1].final), ("c1#M4", True))

    def test_09_thinking_placeholder_never_swallows_real_first_paragraph(self):
        """复现真实截图事故：思考前出现 Weighing/Untangling/Running 动画词时绝不误翻，也不跳过真正第 1 段。"""
        fsm = col.CollectorStateMachine()
        uri = "https://claude.ai/chat/games-1"
        fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Playing games", [make_user_article(1, 1, "Can you write a monkey sort?")])), now=1.0)

        # 帧 1~2：prose 尚未渲染，article 内只有思考加载动画 Weighing / Running
        thinking_art = MockNode(
            "article",
            name="Message 2 of 2",
            attrs={"tag": "article", "xml-roles": "article", "posinset": "2", "setsize": "2"},
            kids=[
                MockNode("section", kids=[
                    MockNode("heading", name="Claude responded: ...", attrs={"tag": "h3"}),
                    MockNode("section", attrs={"class": "thinking-spinner"}, kids=[
                        MockNode("static", name="Weighing"),
                        MockNode("static", name="Running"),
                    ]),
                ])
            ],
        )
        self.assertEqual(fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Playing games", [thinking_art])), now=1.1), [])
        self.assertEqual(fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Playing games", [thinking_art])), now=1.3), [])

        # 帧 3：真正 prose 容器渲染，第 1 段英文说明 + 第 2 段 Python 代码块 -> 必须 100% 完整输出！
        real_art = make_assistant_article(
            2, 2,
            [
                MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="Monkey sort, also called bogosort, is the perfect algorithm for a bored day.")]),
                MockNode("pre", attrs={"tag": "pre"}, kids=[MockNode("code", attrs={"tag": "code", "class": "language-python"}, kids=[MockNode("static", name="import random\n")])]),
            ],
            completed=True,
        )
        evs = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Playing games", [real_art])), now=1.8)
        self.assertEqual(len(evs), 1)
        self.assertIn("Monkey sort, also called bogosort", evs[0].seg)
        self.assertIn("```python", evs[0].seg)
        self.assertNotIn("Weighing", evs[0].seg)

    def test_10_block_rewrite_resets_and_retranslates_instead_of_skipping(self):
        """极端防线：即使 prose 内部前期发出过临时段，后续被真正段落完全替换时也必须触发 reset=True 原地重译。"""
        fsm = col.CollectorStateMachine()
        uri = "https://claude.ai/chat/rewrite-1"
        fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Chat", [make_user_article(1, 1, "Hi")])), now=1.0)

        a_tmp = make_assistant_article(
            2, 2,
            [
                MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="Searching the web for latest results...")]),
                MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="Working...")]),
            ],
            completed=False,
        )
        evs1 = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Chat", [a_tmp])), now=1.2)
        self.assertEqual(len(evs1), 1)
        self.assertFalse(evs1[0].reset)

        # 真正回答替换了整个 prose 的第 0 段和第 1 段 -> 必须 reset=True 并从第 0 段完整重发！
        a_real = make_assistant_article(
            2, 2,
            [
                MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="Then the boat can wait. Let's switch to something with a bit more bite.")]),
                MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="Riddle: I have cities but no houses.")]),
            ],
            completed=True,
        )
        evs2 = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Chat", [a_real])), now=1.8)
        self.assertEqual(len(evs2), 1)
        self.assertTrue(evs2[0].reset)
        self.assertIn("Then the boat can wait", evs2[0].seg)
        self.assertIn("Riddle: I have cities", evs2[0].seg)

    def test_11_collector_restart_on_done_msg_still_translates_next_completed_reply(self):
        """复现真实事故：采集器重启后停在已翻完的 M12，用户直接敲纯数字 22（未走中文输入法），新出的 M14 必须 100% 翻出！"""
        uri = "https://claude.ai/chat/games-restart"
        fsm = col.CollectorStateMachine(done_keys=["games-restart#M12"])
        old_dt = "2020-01-01T00:00:00Z"

        # 1. 重启首帧停在已翻完的 M12 -> 返回空，但必须记住当前就在 games-restart 对话中！
        m12 = make_assistant_article(12, 12, [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="Previous reply already translated.")])], completed=True, dt=old_dt)
        self.assertEqual(fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Games", [m12])), now=1.0), [])

        # 2. 用户直接输入纯数字 '22'，下一帧直接看到已完成的 M14（哪怕时间戳很老）-> 因为已在对话内，必须立刻翻译！
        m14 = make_assistant_article(14, 14, [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="377 shuffles! The monkeys were in no hurry.")])], completed=True, dt=old_dt)
        evs = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Games", [m12, m14])), now=2.0)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].msg_key, "games-restart#M14")
        self.assertIn("377 shuffles!", evs[0].seg)

    def test_12_ultra_short_replies_like_no_ok_or_number_never_dropped(self):
        """复现真实截图：Claude 回复极短的 'No.' / 'OK.' / '83' 绝不因字母数 < 3 被跳过。"""
        uri = "https://claude.ai/chat/turtle-soup"
        fsm = col.CollectorStateMachine()
        fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Soup", [make_user_article(1, 1, "Is there a third person?")])), now=1.0)
        art_no = make_assistant_article(2, 2, [MockNode("paragraph", attrs={"tag": "p"}, kids=[MockNode("static", name="No.")])], completed=True)
        evs = fsm.on_snapshot(col.extract_latest_snapshot(make_claude_app(uri, "Soup", [art_no])), now=1.5)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].seg, "No.")
        self.assertFalse(tr.should_skip_en2zh("No.")[0])
        self.assertFalse(tr.should_skip_en2zh("OK")[0])

    def test_13_markdown_links_strikethrough_and_hr_extraction(self):
        """验证超链接、删除线与水平分割线端到端高保真提取为 Markdown。"""
        prose_kids = [
            MockNode(
                "paragraph",
                attrs={"tag": "p"},
                kids=[
                    MockNode("static", name="Read "),
                    MockNode("link", attrs={"tag": "a"}, link_uri="https://docs.anthropic.com/en/docs", kids=[MockNode("static", name="official docs")]),
                    MockNode("static", name=" instead of "),
                    MockNode("static", attrs={"tag": "del"}, kids=[MockNode("static", name="old guide")]),
                    MockNode("static", name="."),
                ],
            ),
            MockNode("separator", attrs={"tag": "hr"}),
        ]
        art = make_assistant_article(2, 2, prose_kids, completed=True)
        snap = col.extract_latest_snapshot(make_claude_app("https://claude.ai/chat/link-1", "Docs", [art]))
        self.assertIsNotNone(snap)
        self.assertEqual(snap.blocks[0], "Read [official docs](https://docs.anthropic.com/en/docs) instead of ~~old guide~~.")
        self.assertEqual(snap.blocks[1], "---")


class ReaderHubTests(unittest.TestCase):
    """覆盖翻译中心单源真理状态机：并发不互杀、幂等去重、SSE 事件广播、清空撤销。"""

    def test_concurrent_messages_never_kill_each_other_and_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            hist = pathlib.Path(td) / "history.json"

            def fake_translate(txt: str):
                time.sleep(0.02)
                yield "prose", f"[ZH:{txt}]"

            hub = tr.ReaderHub(fake_translate, history_file=hist, start_worker=True)
            try:
                q, init_snap = hub.subscribe()
                self.assertEqual(init_snap["items"], [])

                # 连续投递两条不同消息 + 重复投递同一 seq
                r1 = hub.ingest("conv1#M2", 0, "First sentence.", "\n\n", "First sentence. Second.", False)
                r1_dup = hub.ingest("conv1#M2", 0, "First sentence.", "\n\n", "First sentence. Second.", False)
                r2 = hub.ingest("conv1#M2", 1, "Second.", "", "First sentence. Second.", True)
                r3 = hub.ingest("conv1#M4", 0, "Another reply.", "\n\n", "Another reply.", True)

                self.assertTrue(r1["accepted"])
                self.assertFalse(r1_dup["accepted"])
                self.assertTrue(r2["accepted"])
                self.assertTrue(r3["accepted"])

                hub._work_q.join()

                # 两条消息都必须完整入库，绝不互相掐死
                items, latest = hub.list_since(0)
                self.assertEqual(len(items), 2)
                self.assertEqual(items[0]["msg_key"], "conv1#M2")
                self.assertEqual(items[0]["zh"], "[ZH:First sentence.][ZH:Second.]")
                self.assertEqual(items[1]["msg_key"], "conv1#M4")
                self.assertEqual(items[1]["zh"], "[ZH:Another reply.]")

                # 已完成 msg_key 再次投递被幂等拦截
                again = hub.ingest("conv1#M2", 99, "Dup", "\n\n", "Dup", True)
                self.assertFalse(again["accepted"])

                # 清空后可撤销，且清空保留 done_keys 防立刻回翻
                self.assertEqual(hub.clear(), 2)
                self.assertEqual(len(hub.list_since(0)[0]), 0)
                self.assertFalse(hub.ingest("conv1#M2", 100, "Dup", "\n\n", "Dup", True)["accepted"])
                self.assertEqual(len(hub.restore()), 2)

                # SSE 队列收到了完整事件流
                events = []
                while not q.empty():
                    events.append(q.get_nowait()[0])
                for must in ("item", "delta", "done", "clear", "restore"):
                    self.assertIn(must, events)
            finally:
                hub.shutdown()

    def test_en2zh_skip_and_zh2en_clean(self):
        self.assertTrue(tr.should_skip_en2zh("https://claude.ai/chat/123")[0])
        self.assertTrue(tr.should_skip_en2zh("已经是纯中文内容")[0])
        self.assertTrue(tr.should_skip_en2zh("import os\nconst x = 1;\nreturn x;")[0])
        self.assertFalse(tr.should_skip_en2zh("Here is code:\n```python\nprint(1)\n```")[0])
        self.assertEqual(tr.clean_zh2en('<think>abc</think>Translation: "Hello there."', "你好"), "Hello there.")

    def test_upload_filename_sanitization_security(self):
        import claude_reader_win as rwin
        self.assertEqual(rwin.sanitize_filename(r"C:\Users\alice\Desktop\报告:2026?.pdf"), "报告_2026_.pdf")
        self.assertEqual(rwin.sanitize_filename("../../etc/passwd"), "passwd")
        self.assertTrue(rwin.sanitize_filename("...").startswith("file_"))

    def test_workspace_watcher_detects_new_outputs_only(self):
        import claude_reader_win as rwin
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "uploads").mkdir()
            (root / "old.txt").write_text("old", encoding="utf-8")
            w = rwin.WorkspaceWatcher(root)
            self.assertEqual(w.poll(), [])  # 基线不误报已有文件
            (root / "uploads" / "dragged.mp4").write_bytes(b"1234")  # 用户拖进去的忽略
            (root / "result.docx").write_bytes(b"hello-report")      # Claude Code 新产出
            self.assertEqual(w.poll(), [])  # 首次发现先等写入稳定
            time.sleep(0.85)
            got = w.poll()
            self.assertEqual(got, [("result.docx", "result.docx")])
            self.assertEqual(w.poll(), [])  # 不重复提示

    def test_selection_retranslate_same_text_and_skip_url_without_flash(self):
        """验证手动 Ctrl+C 划译：复制纯网址零闪卡，且同一段英文多次划译或清空后再次划译均正常生效。"""
        with tempfile.TemporaryDirectory() as td:
            hist = pathlib.Path(td) / "history.json"
            hub = tr.ReaderHub(lambda txt: iter([("prose", f"[译:{txt}]")]), history_file=hist, start_worker=True)
            try:
                q, _ = hub.subscribe()
                # 1. 复制纯 URL：应在入口直接拒绝，绝不向 SSE 推流空卡片再 drop 闪屏
                r_url = hub.ingest("clip#url1", 0, "https://claude.ai/login?code=123", "\n\n", "https://claude.ai/login?code=123", True, source="selection")
                self.assertFalse(r_url["accepted"])
                self.assertTrue(q.empty())

                # 2. 同一段英文第 1 次划译 + 清空后同 key 第 2 次划译：均必须成功入库
                r1 = hub.ingest("clip#same", 0, "Hello world again.", "\n\n", "Hello world again.", True, source="selection")
                self.assertTrue(r1["accepted"])
                hub._work_q.join()
                self.assertEqual(len(hub.list_since(0)[0]), 1)

                hub.clear()
                r2 = hub.ingest("clip#same", 0, "Hello world again.", "\n\n", "Hello world again.", True, source="selection")
                self.assertTrue(r2["accepted"])
                hub._work_q.join()
                items, _ = hub.list_since(0)
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["zh"], "[译:Hello world again.]")
            finally:
                hub.shutdown()

    def test_multi_source_exit_ip_parser(self):
        """验证多源出口 IPv4 解析器兼容 ipinfo JSON、Cloudflare trace 与 ipify 纯文本。"""
        import control_center as cc
        d1 = cc.parse_exit_ip_output('{"ip": "192.0.2.10", "city": "Los Angeles", "region": "California", "country": "US"}')
        self.assertIsNotNone(d1)
        self.assertEqual((d1["ip"], d1["city"]), ("192.0.2.10", "Los Angeles"))

        d2 = cc.parse_exit_ip_output("fl=12f\nip=192.0.2.10\nts=1700000\nloc=US\ncolo=LAX\n")
        self.assertIsNotNone(d2)
        self.assertEqual((d2["ip"], d2["country"]), ("192.0.2.10", "US"))

        d3 = cc.parse_exit_ip_output("192.0.2.10\n")
        self.assertIsNotNone(d3)
        self.assertEqual(d3["ip"], "192.0.2.10")

        self.assertIsNone(cc.parse_exit_ip_output("<html>429 Too Many Requests</html>"))
        self.assertIsNone(cc.parse_exit_ip_output(""))

    def test_zh2en_context_window_and_short_reply_disambiguation(self):
        """验证第一性原理修复：原厂中文上下文模板、尾部提问截留、划译隔离与孤立短应答词防误译。"""
        with tempfile.TemporaryDirectory() as td:
            hist = pathlib.Path(td) / "history.json"
            hub = tr.ReaderHub(lambda txt: iter([("prose", txt)]), history_file=hist, start_worker=False)
            now = time.time()
            # 1. 陈旧记录 (>10分钟) 与 selection 划译都不应混入对话上下文
            hub._items = [
                {"id": 1, "role": "assistant", "en": "Old unrelated topic.", "source": "auto", "epoch": now - 900},
                {"id": 2, "role": "assistant", "en": ("Intro padding. " * 30) + "So did you mean studying?", "source": "auto", "epoch": now - 15},
                {"id": 3, "role": "assistant", "en": "Random copied text.", "source": "selection", "epoch": now - 5},
            ]
            ctx = hub.recent_chat_context(now_ts=now)
            self.assertNotIn("Old unrelated", ctx)
            self.assertNotIn("Random copied", ctx)
            self.assertIn("So did you mean studying?", ctx)

            # 2. 原厂中文上下文模板校验
            p_ctx, _ = tr.build_zh2en_req("natural", "我想说的是对", True, context=ctx)
            self.assertIn("参考上面的信息，把下面的文本翻译成地道的美式英语", p_ctx)
            self.assertIn("So did you mean studying?", p_ctx)

            # 3. 孤立单字应答词防介词误译（绝不再出现 对 -> for / 行 -> Go）
            self.assertEqual(tr.lookup_short_chat_reply("对", "natural"), "Yeah.")
            self.assertEqual(tr.lookup_short_chat_reply("对。", "formal"), "Yes.")
            self.assertEqual(tr.lookup_short_chat_reply("行", "natural"), "Sounds good.")
            self.assertIsNone(tr.lookup_short_chat_reply("我想说的是对", "natural"))

    def test_18b_supercharge_prenorm_glossary_and_faithfulness_guard(self):
        """验证 1.8B 五重精调：口语空格转逗号、语境敏感术语干预、0ms 物理守恒门控与回译相似度。"""
        # 1. 口语空格自动转中文逗号，同时保护英文/数字/反引号代码内部空格
        self.assertEqual(tr.normalize_zh_input("对不起 我以为你说的意思是回顾"), "对不起，我以为你说的意思是回顾")
        self.assertEqual(tr.normalize_zh_input("帮我改 `git status` 和 node.json 里的 8443 端口"), "帮我改 `git status` 和 node.json 里的 8443 端口")

        # 2. 语境敏感术语匹配：句首请求"帮我"命中 Could you，而第三人称"他帮我"绝不误伤；"充值+pro会员"命中 subscribe to，"手机充值"绝不误伤
        hits_req = dict(tr.match_zh2en_glossary("帮我把这个按钮改成圆角"))
        self.assertEqual(hits_req.get("帮我"), "Could you")
        hits_third = dict(tr.match_zh2en_glossary("他帮我修好了这个按钮"))
        self.assertNotIn("帮我", hits_third)
        hits_sub = dict(tr.match_zh2en_glossary("我要不要充值一个pro会员"))
        self.assertEqual(hits_sub.get("充值"), "subscribe to")
        hits_phone = dict(tr.match_zh2en_glossary("我去给手机充值话费"))
        self.assertNotIn("充值", hits_phone)

        # 3. 0ms 物理守恒硬门控：检出丢文件名/丢端口/丢否定极性/严重截断，且不误报"没问题"
        iss_bad, anchors = tr.check_zh2en_faithfulness("别删 `node.json` 的 8443 端口", "Delete the config port.")
        self.assertIn("missing_code:node.json", iss_bad)
        self.assertIn("missing_num:8443", iss_bad)
        self.assertIn("lost_negation", iss_bad)
        self.assertEqual(anchors.get("node.json"), "node.json")

        iss_trunc, _ = tr.check_zh2en_faithfulness("请用中文回答我这个问题", "I need")
        self.assertIn("severe_truncation", iss_trunc)

        iss_ok, _ = tr.check_zh2en_faithfulness("没问题，帮我把 `node.json` 端口改成 8443", "Sure, could you change the port in `node.json` to 8443?")
        self.assertEqual(iss_ok, [])

        # 4. 回译相似度打分能准确区分忠实译文与跑偏译文（不被虚词字面重叠骗分）
        self.assertGreater(
            tr.cycle_zh_similarity("请用中文回答我", "请用中文回复"),
            tr.cycle_zh_similarity("请用中文回答我", "告诉我"),
        )
        self.assertGreater(
            tr.cycle_zh_similarity("不用那么麻烦，直接给我最简单的办法就行", "没必要折腾，直接给我最简单的办法就行"),
            tr.cycle_zh_similarity("不用那么麻烦，直接给我最简单的办法就行", "别这么挑剔"),
        )

    def test_dib_to_png_and_en2zh_quote_preservation(self):
        """验证微信/Windows 剪贴板 CF_DIB 无损转 PNG，以及伴读窗强锁 Claude 英文示范例句与口语短词。"""
        import struct
        import claude_reader_win as rwin

        # 1. 构造 2x2 的 32-bit CF_DIB（Alpha=0，模拟微信/Windows 位图），验证无损转出合法 PNG
        hdr = struct.pack("<IiiHHIIiiII", 40, 2, 2, 1, 32, 0, 16, 0, 0, 0, 0)
        pixels = bytes([255, 0, 0, 0, 0, 255, 0, 0, 0, 0, 255, 0, 255, 255, 255, 0])
        png = rwin.dib_to_png(hdr + pixels)
        self.assertIsNotNone(png)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(png.endswith(b"IEND\xaeB`\x82"))

        # 2. 验证伴读窗自动识别并强锁 Claude 教用户的英文示范句与讨论词
        sample_en = 'Your sentence was very clear, by the way. You could make it even more natural with **“I’m going to get the clothes out of the washing machine.”**'
        qs = tr.extract_preserved_en_quotes(sample_en)
        self.assertEqual(qs, ["I’m going to get the clothes out of the washing machine."])
        p_zh, _ = tr.build_en2zh_req(sample_en, True)
        self.assertIn("参考下面的翻译：", p_zh)
        self.assertIn("I’m going to get the clothes out of the washing machine.", p_zh)

        # 3. 验证猜词短应答"错"升级为自然美式口语而非冷硬 Wrong，且"我打算"命中 I'm going to
        self.assertEqual(tr.lookup_short_chat_reply("错", "natural"), "Nope, not quite.")
        self.assertEqual(tr.lookup_short_chat_reply("错", "casual"), "Nope!")
        self.assertIn("wrong", tr.BAD_ISOLATED_WORDS)
        self.assertEqual(dict(tr.match_zh2en_glossary("我打算去把洗衣机的衣服拿回来")).get("我打算"), "I'm going to")

    def test_native_composer_helpers_and_ime_fuzzy_config(self):
        """验证原地 Windows 原生暖风输入条热键解析、坐标布局、防划译回环及笼内拼音安全模糊项。"""
        import claude_host_ime_overlay as ov
        import claude_reader_win as rwin
        import setup_claude_ime as sime

        self.assertFalse(rwin.has_cjk("Hello Claude 2026!"))
        self.assertFalse(rwin.has_cjk("12345"))
        self.assertTrue(rwin.has_cjk("给我写一个"))
        self.assertIn("V_U=True", sime.PINYIN_CONF)
        self.assertIn("NG_GN=True", sime.PINYIN_CONF)
        self.assertNotIn("Correction=Qwerty", sime.PINYIN_CONF)

        # 验证热键解析、实时输入框像素级跟随（新对话页居中 vs 聊天页贴底）与切输入法防误隐
        self.assertEqual(ov.parse_hotkey_spec("Control+space"), (ov.MOD_NOREPEAT | ov.MOD_CONTROL, ov.VK_SPACE))
        self.assertEqual(ov.parse_hotkey_spec("Alt+space"), (ov.MOD_NOREPEAT | ov.MOD_ALT, ov.VK_SPACE))
        self.assertEqual(ov.parse_hotkey_spec("Control+semicolon"), (ov.MOD_NOREPEAT | ov.MOD_CONTROL, ov.VK_OEM_1))
        # 用真实新对话页实测坐标验证：输入框在屏幕中央 (693, 514, 632x51)，浮条紧贴其正上方而非写死在底边
        new_chat_box = {"rel_x": 431, "rel_y": 403, "w": 632, "h": 51, "win_w": 1198, "win_h": 790}
        x, y, w, h1 = ov.calc_overlay_rect((230, 79, 1492, 933), (0, 0, 1920, 1032), dpi=96, lines=1, input_box=new_chat_box)
        self.assertEqual(w, 632)
        self.assertEqual(x, 693)
        self.assertEqual(y + h1 + 10, 514)  # 像素级紧贴真实输入框正上方 10px
        _, _, _, h3 = ov.calc_overlay_rect((230, 79, 1492, 933), (0, 0, 1920, 1032), dpi=96, lines=3, input_box=new_chat_box)
        self.assertGreater(h3, h1)
        self.assertTrue(ov.is_ime_or_shell_window("Shell_InputSwitchTopLevelWindow"))
        self.assertTrue(ov.is_ime_or_shell_window("DoubaoIME_CandidateWnd"))
        self.assertFalse(ov.is_ime_or_shell_window("Chrome_WidgetWin_1", "Google Chrome"))

        # 验证中文连聊首键 0 吞字瞬唤判定边界（仅 Claude 前台纯小写 a-z 触发，快捷键/大写/注入/其他软件一律放行）
        base_kw = dict(
            chinese_mode=True, visible=False, busy=False, waking=False, muted=False,
            fg_is_claude=True, ctrl=False, alt=False, shift=False, win=False, caps_lock=False,
        )
        self.assertTrue(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("N"), 0, 0, **base_kw))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYUP, ord("N"), 0, 0, **base_kw))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("1"), 0, 0, **base_kw))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ov.VK_SPACE, 0, 0, **base_kw))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("C"), 0, 0, **{**base_kw, "ctrl": True}))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("A"), 0, 0, **{**base_kw, "alt": True}))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("A"), 0, 0, **{**base_kw, "shift": True}))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("H"), 0, 0, **{**base_kw, "win": True}))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("N"), 0, 0, **{**base_kw, "caps_lock": True}))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("N"), 0, 0, **{**base_kw, "fg_is_claude": False}))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("N"), 0, 0, **{**base_kw, "chinese_mode": False}))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("N"), 0, 0, **{**base_kw, "muted": True}))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("N"), ov.LLKHF_INJECTED, 0, **base_kw))
        self.assertFalse(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("N"), 0, ov.MAGIC_REPLAY_TAG, **base_kw))
        # 唤起途中极速连敲保序缓冲（允许字母与空格继续保序入队）
        self.assertTrue(ov.should_wake_on_key(ov.WM_KEYDOWN, ord("I"), 0, 0, **{**base_kw, "visible": True, "waking": True}))
        self.assertTrue(ov.should_wake_on_key(ov.WM_KEYDOWN, ov.VK_SPACE, 0, 0, **{**base_kw, "visible": True, "waking": True}))

        # 验证直发前防划译回环状态写入（不触碰真实系统剪贴板与窗口）
        br = rwin.Win32Bridge()
        br.set_clipboard_text = lambda _t: True
        br.focus_claude = lambda: False
        br.find_windows = lambda: (0, 0)
        orig_wsl = rwin.wsl_json
        rwin.wsl_json = lambda *_a, **_kw: {"ok": True, "bytes": 12}
        try:
            res = br.deliver_text_to_claude("Sounds good!", auto_paste=False, auto_submit=True)
            self.assertTrue(res["staged"])
            self.assertFalse(res["submitted"])
            self.assertEqual(br.last_clip_text, "Sounds good!")
            self.assertGreater(br.ignore_clip_until, time.monotonic())
        finally:
            rwin.wsl_json = orig_wsl


def run_live_verification() -> int:
    """真机端到端全量验证：笼内服务、systemd Watchdog、混沌强杀自愈、9句防抢答、Windows原生磁吸。"""
    print("\n================ 真机端到端验证 (--live) ================")
    ok_all = True

    # 1. 检查本地翻译与事件中心健康状态
    with urllib.request.urlopen("http://127.0.0.1:18765/health", timeout=4) as r:
        h = json.loads(r.read().decode("utf-8"))
    print(f"[LIVE 1] 翻译中心: model={h.get('model_name')} claude_alive={h.get('claude_alive')} collector_alive={h.get('collector_alive')}")
    if not (h.get("ok") and h.get("claude_alive")):
        print("  FAIL: 翻译中心或 Claude 状态异常")
        ok_all = False

    # 2. 15 句语境消歧 + 地道术语干预 + 物理守恒真机测试
    ctx_review = 'Claude: No need to be sorry! "Review" can mean both. So when you said you\'d review later, did you mean studying?'
    devil_cases = [
        ("对", ctx_review, ("yes", "yeah", "right", "yep")),
        ("我想说的是对", ctx_review, ("yes", "yeah", "right")),
        ("对", "", ("yes", "yeah")),
        ("不用那么麻烦 直接给我最简单的办法就行", "", ("hassle", "simplest", "simple", "easiest")),
        ("我要不要充值一个pro会员", "", ("subscribe", "pro")),
        ("帮我把这个按钮改成圆角", "", ("could you", "button", "round")),
        ("顺手帮我把这段代码优化一下", "", ("while you're at it", "optimize", "code")),
        ("刚才部署又踩坑了 整个服务崩了", "", ("snag", "crashed")),
        ("别删 `node.json` 里的 8443 端口", "", ("node.json", "8443")),
        ("介绍一下你自己", "", ("yourself",)),
        ("请用中文回答我", "", ("chinese",)),
        ("用中文回复我", "", ("chinese",)),
        ("你是什么模型", "", ("model",)),
        ("我觉得Claude 2026很可以", "", ("claude", "solid", "good")),
        ("这个功能怎么还是不行", "", ("feature", "work")),
    ]
    bad_hits = []
    t0 = time.monotonic()
    for zh, ctx, must_any in devil_cases:
        payload = {"text": zh, "direction": "zh2en", "record_history": False, "context": ctx}
        req = urllib.request.Request(
            "http://127.0.0.1:18765/translate",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.loads(r.read().decode("utf-8"))
        en = res.get("text", "")
        low = en.lower()
        semantic_ok = any(k in low for k in must_any)
        if (
            (not res.get("ok"))
            or (not semantic_ok)
            or any(w in low for w in ("qwen", "alibaba", "translate the following", "i am an ai", "i'm an ai", "as an ai", "fussy"))
            or any("\u4e00" <= c <= "\u9fff" for c in en)
        ):
            bad_hits.append((zh, en))
        print(f"  [ZH->EN {res.get('elapsed_ms',0):>3}ms] {zh}  =>  {en}")
    print(f"[LIVE 2] 12句语境消歧与魔鬼防抢答测试: {'PASS' if not bad_hits else f'FAIL {bad_hits}'} (总耗时 {int((time.monotonic()-t0)*1000)}ms)")
    if bad_hits:
        ok_all = False

    # 3. 混沌强杀测试：直接 kill -9 杀掉笼内无头采集器，验证 systemd 1.5 秒内自动秒拉新进程且 Claude 纹丝不动
    chaos_sh = r"""
su - claude -s /bin/bash <<'EOSU'
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"
P1=$(systemctl --user show -p MainPID --value claude-cage-collector.service)
C1=$(pgrep -u "$(id -u)" -x claude-desktop | wc -l)
kill -9 "$P1" 2>/dev/null || true
sleep 1.4
P2=$(systemctl --user show -p MainPID --value claude-cage-collector.service)
ST=$(systemctl --user is-active claude-cage-collector.service)
C2=$(pgrep -u "$(id -u)" -x claude-desktop | wc -l)
echo "P1=$P1 P2=$P2 ST=$ST C1=$C1 C2=$C2"
EOSU
"""
    b64 = base64.b64encode(chaos_sh.encode("utf-8")).decode("ascii")
    p = subprocess.run(["wsl.exe", "-d", "claude-cage", "-u", "root", "--", "bash", "-c", "base64 -d | bash"], input=b64.encode("ascii"), capture_output=True, timeout=20)
    out = p.stdout.decode("utf-8", "replace").strip()
    print(f"[LIVE 3] 混沌强杀自愈: {out}")
    kv = dict(x.split("=", 1) for x in out.split() if "=" in x)
    if not (kv.get("ST") == "active" and kv.get("P1") and kv.get("P2") and kv["P1"] != kv["P2"] and int(kv.get("C2", "0")) > 0):
        print("  FAIL: 采集器未自愈或 Claude 进程异常")
        ok_all = False

    # 4. Windows 原生伴读窗与 Claude DWM 贴边精度验证
    if sys.platform == "win32":
        import claude_reader_win as rwin
        br = rwin.Win32Bridge()
        ch, rh = br.find_windows()
        if ch and rh:
            if br.u32.IsIconic(ch):
                print(f"[LIVE 4] Windows原生联动: Claude={hex(ch)}(已最小化) Reader={hex(rh)}(iconic={bool(br.u32.IsIconic(rh))})")
            else:
                _, cr = br.get_rects(ch)
                _, rr = br.get_rects(rh)
                gap = rr[0] - cr[2]
                top_diff = abs(rr[1] - cr[1])
                print(f"[LIVE 4] Windows原生磁吸: Claude_DWM={cr} Reader_DWM={rr} gap={gap}px top_diff={top_diff}px")
        else:
            print(f"[LIVE 4] 窗口检测: claude_hwnd={hex(ch)} reader_hwnd={hex(rh)}")
            if not rh:
                ok_all = False

    print("================ LIVE 验收结果:", "ALL PASS" if ok_all else "HAS FAILURES", "================")
    return 0 if ok_all else 1


if __name__ == "__main__":
    live = "--live" in sys.argv
    args = [a for a in sys.argv if a != "--live"]
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    if not res.wasSuccessful():
        sys.exit(1)
    if live:
        sys.exit(run_live_verification())
