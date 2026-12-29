#!/usr/bin/env python3
"""Claude 隔离笼本地纯离线双向翻译与伴读事件中心（127.0.0.1:18765，零外联）。

架构职责（第一性原理分层）：
1. 算力托管（LlamaManager）：按需拉起 Hy-MT3-1.8B（回退 Qwen3-4B），双槽位独立 KV 缓存
   （Slot 0 中译英 / Slot 1 英译中）+ Keep-Alive 长连接 + 闲置/关 Claude 自动释放显存。
2. 单源真理状态中心（ReaderHub）：统一托管对话历史、按确定性主键 (conv_uuid#M<posinset>)
   幂等去重、有序单队列句级流式翻译（彻底废除全局互杀）、向 Windows 原生伴读窗广播 SSE。
3. 零依赖标准库 HTTP/SSE 服务：供笼内输入法、无头采集器、Windows 伴读窗与控制中心共享。
"""

import http.client
import json
import os
import pathlib
import queue
import re
import signal
import subprocess
import threading
import time
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST, PORT = "127.0.0.1", 18765
LLAMA_HOST, LLAMA_PORT = "127.0.0.1", 18766

LLAMA_DIR = pathlib.Path("/opt/claude-cage/llama")
LLAMA_BIN = LLAMA_DIR / "llama-server"
HYMT3_Q8_MODEL = pathlib.Path("/opt/claude-cage/models/Hy-MT3-1.8B-Q8_0.gguf")
HYMT3_MODEL = pathlib.Path("/opt/claude-cage/models/Hy-MT3-1.8B-Q4_K_M.gguf")
QWEN4B_MODEL = pathlib.Path("/opt/claude-cage/models/Qwen3-4B-Instruct-2507-Q4_K_M.gguf")
PREFS_FILE = pathlib.Path.home() / ".config" / "claude-cage" / "translate_prefs.json"
GLOSSARY_FILE = pathlib.Path.home() / ".config" / "claude-cage" / "glossary.json"
HISTORY_FILE = pathlib.Path.home() / ".local" / "share" / "claude-cage" / "reader_history.json"
DETECTED_THEME_FILE = pathlib.Path("/tmp/claude-cage-detected-theme")
WORKSPACE_ROOT = pathlib.Path.home() / "workspace"
CLIP_STAGE_BIN = pathlib.Path("/usr/local/bin/cage-clipboard-stage")
CODE_PATH_EXTS = {
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv", ".wmv", ".m4v",
    ".mp3", ".wav", ".m4a", ".flac", ".ogg",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz",
    ".iso", ".exe", ".msi", ".apk", ".dmg", ".bin", ".gguf", ".pt", ".onnx", ".db", ".sqlite", ".sqlite3",
}
CHAT_ATTACH_MAX_BYTES = 30 * 1024 * 1024
MAX_HISTORY = 100

DEFAULT_PREFS = {
    "en_commit_enabled": True,
    "en_style": "natural",
    "device_mode": "gpu",
    "idle_unload_sec": 300,
    "reader_autostart": True,
    "reader_auto_translate": True,
}

# Hy-MT3 官方原厂模板标记（零思考直出，极致低延迟）
HY_BOS = "<｜hy_begin▁of▁sentence｜>"
HY_USR = "<｜hy_User｜>"
HY_AST = "<｜hy_Assistant｜>"
HY_STOPS = ["<｜hy_place▁holder▁no▁2｜>", "<｜hy_User｜>", "<｜hy_place▁holder▁no▁8｜>"]

# 严格遵循腾讯 Hy-MT3 官方训练分布（ZH <-> XX 使用中文原厂指令 + 完整"美式英语"目标语名称）
# 实测证明：英文指令会导致 1.8B 对中文短句/单字先验退化（如"对"误译为"for"、"我想说的是对"误译为"about it"）；
# 切回原厂中文指令并引入近期对话上下文后，准确传意与美式自然度同步大幅提升。
HY_ZH2EN_TARGETS = {
    "natural": "地道的美式英语",
    "casual": "地道的美式英语",
    "formal": "专业得体的美式职场英语",
}
HY_ZH2EN_TEMP = {
    "natural": 0.10,
    "casual": 0.22,
    "formal": 0.08,
}
HY_ZH2EN_EN_FALLBACK = (
    f"{HY_BOS}{HY_USR}Translate the following text into natural, idiomatic American English. "
    "Note that you should only output the translated result without any additional explanation:\n\n"
)

# 信息论欠定的极短孤立中文聊天应答词消歧表（仅在无上下文或模型误译成孤立介词/错词时兜底）
SHORT_CHAT_REPLIES: dict[str, dict[str, str]] = {
    "对": {"natural": "Yeah.", "casual": "Yeah.", "formal": "Yes."},
    "对的": {"natural": "Yeah, that's right.", "casual": "Yeah.", "formal": "Yes, that's correct."},
    "对呀": {"natural": "Yeah.", "casual": "Yeah!", "formal": "Yes."},
    "没错": {"natural": "Exactly.", "casual": "Yep, exactly.", "formal": "That's right."},
    "是的": {"natural": "Yes.", "casual": "Yeah.", "formal": "Yes."},
    "是": {"natural": "Yes.", "casual": "Yeah.", "formal": "Yes."},
    "嗯": {"natural": "Yeah.", "casual": "Yeah.", "formal": "Yes, got it."},
    "嗯嗯": {"natural": "Yeah, got it.", "casual": "Yep.", "formal": "Understood."},
    "行": {"natural": "Sounds good.", "casual": "Sounds good.", "formal": "Sure, that works."},
    "中": {"natural": "Sounds good.", "casual": "Sounds good.", "formal": "Sure, that works."},
    "好": {"natural": "Sounds good.", "casual": "Sounds good.", "formal": "Sure."},
    "好的": {"natural": "Sounds good.", "casual": "Okay, sounds good.", "formal": "Sure, sounds good."},
    "可以": {"natural": "Sounds good.", "casual": "Works for me.", "formal": "That works."},
    "不是": {"natural": "Not quite.", "casual": "Nope.", "formal": "Not quite."},
    "不对": {"natural": "Not quite.", "casual": "Nope, not quite.", "formal": "Not quite right."},
    "错": {"natural": "Nope, not quite.", "casual": "Nope!", "formal": "Not quite."},
    "错了": {"natural": "Nope, not quite.", "casual": "Nope, wrong guess!", "formal": "Not quite."},
    "猜错了": {"natural": "Nope, wrong guess!", "casual": "Nope, try again!", "formal": "Not quite right."},
    "答对了": {"natural": "You got it!", "casual": "Spot on!", "formal": "That's right."},
    "猜对了": {"natural": "You got it!", "casual": "Nailed it!", "formal": "That's right."},
    "再猜": {"natural": "Guess again!", "casual": "Try again!", "formal": "Feel free to guess again."},
    "没": {"natural": "Nope.", "casual": "Nope.", "formal": "No."},
    "没了": {"natural": "That's all.", "casual": "Nope, that's it.", "formal": "Nothing else, thanks."},
    "没有了": {"natural": "That's all.", "casual": "Nope, that's it.", "formal": "Nothing else, thanks."},
    "算了": {"natural": "Never mind.", "casual": "Never mind.", "formal": "Never mind, let's skip it."},
    "懂了": {"natural": "Got it.", "casual": "Got it.", "formal": "Understood."},
    "明白了": {"natural": "Got it, makes sense.", "casual": "Got it.", "formal": "Understood."},
}
BAD_ISOLATED_WORDS = {"for", "to", "regarding", "about", "go", "gone", "line", "row", "middle", "in", "not", "wrong", "error", "mistake", "false"}
CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")

# 语境敏感的内置美式地道术语干预规则（仅在源句命中且符合语境时动态按腾讯 Hy-MT3 原厂模板注入，零误伤、未命中零开销）
# 格式: (中文触发词, 地道美式表达, 可选正则守卫/额外要求)
BUILTIN_ZH2EN_GLOSSARY: list[tuple[str, str, str]] = [
    ("请用中文回答", "Please reply in Chinese", ""),
    ("用中文回答", "reply in Chinese", ""),
    ("用中文回复", "reply in Chinese", ""),
    ("充会员", "subscribe to", ""),
    ("开会员", "subscribe to", ""),
    ("续费会员", "renew the subscription", ""),
    ("充值", "subscribe to", r"(?:会员|pro|plus|max|套餐|订阅)"),
    ("帮我", "Could you", r"^(?:(?:请|麻烦|顺手|能不能|可以|再|先|直接|快|帮忙)\s*)*帮我|[，,。！？]\s*(?:(?:请|麻烦|顺手|能不能|可以|再|先|直接)\s*)*帮我"),
    ("我打算", "I'm going to", ""),
    ("打算去", "going to", ""),
    ("不用那么麻烦", "no need for all that hassle", ""),
    ("太麻烦", "too much of a hassle", ""),
    ("麻烦", "hassle", r"(?!你|您|帮|把|给)"),
    ("顺手", "while you're at it", ""),
    ("踩坑", "hit a snag", ""),
    ("崩了", "crashed", ""),
    ("闪退", "crashes", ""),
    ("卡住了", "got stuck", ""),
    ("卡死", "froze", ""),
    ("搞定", "all set", ""),
    ("很可以", "pretty solid", ""),
    ("靠谱", "reliable", ""),
    ("凑合", "good enough", ""),
    ("白嫖", "get for free", ""),
    ("拉满", "maxed out", ""),
    ("折腾", "mess around with", ""),
    ("报错", "throws an error", ""),
    ("复现", "reproduce", ""),
    ("回退", "roll back", ""),
    ("重跑", "rerun", ""),
    ("打不开", "won't open", ""),
    ("发不过去", "won't go through", ""),
    ("划译", "highlight-to-translate", ""),
    ("盲检", "blind audit", ""),
    ("硬编码", "hardcoded", ""),
    ("热更新", "hot-reload", ""),
]

_USER_GLOSSARY_CACHE: tuple[float, dict[str, str]] = (0.0, {})

NEG_ZH_RE = re.compile(r"(?:不要再?|别再?|千万别|不能|不是|不对|没有|没(?!问题|事|错|关系)|不用(?!谢|客气)|不行|打不开|发不出|发不过去|不要|无需|不需要)")
NEG_EN_RE = re.compile(
    r"\b(?:not|no|never|without|nope|nothing|none|neither|nor|stop|avoid|skip|fail(?:ed|s|ing)?|unable|refuse|wrong|incorrect|broken|stuck|crash(?:ed|es|ing)?)\b|n['’]t\b",
    re.IGNORECASE,
)

# 英译中严格用官方中文指令（100% 保留 Markdown 格式与代码原样；讨论英文原词时保留原词防双语回译误会）
HY_EN2ZH_PREFIX = (
    f"{HY_BOS}{HY_USR}将以下文本翻译为自然流畅的简体中文，严格保留Markdown格式、粗体斜体标记、行内代码与专有名词原样不变，"
    "当原文用引号专门讨论某个英文单词或短语本身时保留原英文词并可附中文释义，"
    "注意只需要输出翻译后的结果，不要额外解释：\n\n"
)

QWEN_EN2ZH_PREFIX = (
    "<|im_start|>system\n你是纯粹的英译中翻译引擎，只输出自然流畅的简体中文译文，保留行内代码与 Markdown 格式，不要解释。<|im_end|>\n"
    "<|im_start|>user\n请翻译：\n<source>"
)

FENCED_CODE_RE = re.compile(r"(```[\w+-]*\n[\s\S]*?```)", re.MULTILINE)
THINK_TAG_RE = re.compile(r"<think>[\s\S]*?</think>\s*", re.IGNORECASE)
WRAP_TAG_RE = re.compile(r"</?(?:source|translation)>", re.IGNORECASE)
URL_ONLY_RE = re.compile(r"^\s*https?://\S+\s*$")


def active_model() -> tuple[pathlib.Path, bool]:
    """返回 (当前生效模型路径, 是否为 Hy-MT3 架构)；优先加载 8-bit 近无损 Hy-MT3-1.8B-Q8_0。"""
    if HYMT3_Q8_MODEL.exists():
        return HYMT3_Q8_MODEL, True
    if HYMT3_MODEL.exists():
        return HYMT3_MODEL, True
    return QWEN4B_MODEL, False


def normalize_prefs(raw: dict) -> dict:
    cfg = {**DEFAULT_PREFS, **{k: raw[k] for k in DEFAULT_PREFS if k in raw}}
    if cfg["en_style"] not in HY_ZH2EN_TARGETS:
        cfg["en_style"] = "natural"
    if cfg["device_mode"] not in ("gpu", "cpu"):
        cfg["device_mode"] = "gpu"
    try:
        cfg["idle_unload_sec"] = max(60, min(3600, int(cfg["idle_unload_sec"])))
    except Exception:
        cfg["idle_unload_sec"] = 300
    return cfg


def load_prefs() -> dict:
    if PREFS_FILE.exists():
        try:
            return normalize_prefs(json.loads(PREFS_FILE.read_text(encoding="utf-8-sig")))
        except Exception:
            pass
    return dict(DEFAULT_PREFS)


def save_prefs(updates: dict) -> dict:
    cfg = normalize_prefs({**load_prefs(), **updates})
    PREFS_FILE.parent.mkdir(parents=True, exist_ok=True)
    PREFS_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return cfg


def is_claude_running() -> bool:
    """直接读 /proc/<pid>/comm 判定官方 claude-desktop 存活（免疫 Electron 重写 cmdline）。"""
    my_uid = os.getuid()
    try:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            try:
                if os.stat(entry.path).st_uid != my_uid:
                    continue
                if pathlib.Path(entry.path, "comm").read_text(encoding="utf-8", errors="ignore").strip() == "claude-desktop":
                    return True
            except OSError:
                continue
    except Exception:
        return True
    return False


def query_vram_mb() -> tuple[int, int]:
    smi = pathlib.Path("/usr/lib/wsl/lib/nvidia-smi")
    if not smi.exists():
        return 0, 0
    try:
        p = subprocess.run(
            [str(smi), "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2,
        )
        if p.returncode == 0 and "," in p.stdout:
            u, t = p.stdout.strip().splitlines()[0].split(",", 1)
            return int(float(u)), int(float(t))
    except Exception:
        pass
    return 0, 0


def should_skip_en2zh(text: str) -> tuple[bool, str]:
    """判定一段文本是否无需英译中（如纯链接、主体已是中文、纯代码片段）。"""
    s = text.strip()
    if len(s) < 2:
        return True, "文本过短"
    if URL_ONLY_RE.match(s):
        return True, "纯链接无需翻译"
    # 包含 Markdown 代码块时，即使代码块占多数，只要有英文说明或整段本身含代码块都保留交由分段器处理
    has_fenced = bool(FENCED_CODE_RE.search(s))
    prose = re.sub(r"`[^`\n]+`", " ", FENCED_CODE_RE.sub(" ", s))
    en_n = len(re.findall(r"[A-Za-z]", prose))
    zh_n = len(re.findall(r"[\u4e00-\u9fff]", prose))
    if has_fenced and en_n == 0 and zh_n == 0:
        return False, ""
    if en_n < 2:
        return True, "已是中文内容" if zh_n else "无英文自然语言"
    if zh_n and zh_n >= en_n * 0.65:
        return True, "主体已是中文"

    lines = [ln.strip() for ln in prose.splitlines() if ln.strip()]
    code_like = sum(
        1 for ln in lines
        if ln.endswith((";", "{", "}", "};", ");"))
        or re.match(r"^(import |from |def |class |const |let |var |function |return |#include|public |private |export )", ln)
        or re.search(r"(=>|===|!==|::|\$\(|&&|\|\|)", ln)
    )
    if not has_fenced and len(lines) >= 2 and code_like / len(lines) >= 0.72:
        return True, "检测到纯代码片段"
    if not has_fenced and len(lines) == 1 and len(re.findall(r"[{}()\[\];=<>\\/$|]", prose)) >= max(6, int(en_n * 0.45)):
        return True, "检测到命令行或代码片段"
    return False, ""


def split_markdown_segments(text: str, max_chars: int = 1100) -> list[tuple[str, str]]:
    """将 Markdown 切分为 prose（送模型翻译）与 code（原样透传）序列。"""
    segs: list[tuple[str, str]] = []

    def add_prose(raw: str) -> None:
        buf = ""
        for p in (x.strip() for x in re.split(r"\n\s*\n", raw.strip()) if x.strip()):
            if not buf:
                buf = p
            elif len(buf) + 2 + len(p) <= max_chars:
                buf = f"{buf}\n\n{p}"
            else:
                segs.append(("prose", buf))
                buf = p
        if buf:
            segs.append(("prose", buf))

    pos = 0
    for m in FENCED_CODE_RE.finditer(text):
        add_prose(text[pos : m.start()])
        segs.append(("code", m.group(1)))
        pos = m.end()
    add_prose(text[pos:])
    return segs


def normalize_zh_input(text: str) -> str:
    """口语无标点自动分句规范化：仅在反引号代码外，把纯汉字之间的孤立空格转为中文逗号，保护英文/数字/代码空格。"""
    one_line = " ".join(ln.strip() for ln in text.splitlines() if ln.strip())
    parts = re.split(r"(`[^`]+`)", one_line)
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "，", parts[i])
    return "".join(parts)


def load_user_glossary() -> dict[str, str]:
    global _USER_GLOSSARY_CACHE
    try:
        if not GLOSSARY_FILE.exists():
            return {}
        mt = GLOSSARY_FILE.stat().st_mtime
        if mt == _USER_GLOSSARY_CACHE[0]:
            return _USER_GLOSSARY_CACHE[1]
        raw = json.loads(GLOSSARY_FILE.read_text(encoding="utf-8-sig"))
        mapping = raw.get("zh2en", raw) if isinstance(raw, dict) else {}
        clean = {str(k).strip(): str(v).strip() for k, v in mapping.items() if str(k).strip() and str(v).strip() and not str(k).startswith("_")}
        _USER_GLOSSARY_CACHE = (mt, clean)
        return clean
    except Exception:
        return {}


def match_zh2en_glossary(text: str, extra_terms: dict[str, str] | None = None, max_terms: int = 4) -> list[tuple[str, str]]:
    """语境敏感地匹配需通过 Hy-MT3 官方术语干预模板注入的词条（用户词表优先，最长匹配，零误伤）。"""
    hits: list[tuple[str, str]] = []
    seen_src: set[str] = set()
    # 1. 额外动态锚定词（如物理守恒门控纠偏时强制保留的文件名/代码词）
    if extra_terms:
        for k, v in extra_terms.items():
            if k and v and k not in seen_src:
                hits.append((k, v))
                seen_src.add(k)
    # 2. 用户自定义词表（优先级高于内置）
    user_map = load_user_glossary()
    for k in sorted(user_map, key=len, reverse=True):
        if len(hits) >= max_terms:
            return hits
        if k in text and k not in seen_src and not any(k in prev for prev in seen_src):
            hits.append((k, user_map[k]))
            seen_src.add(k)
    # 3. 内置语境敏感美式地道词表
    for k, v, guard in BUILTIN_ZH2EN_GLOSSARY:
        if len(hits) >= max_terms:
            break
        if k not in text or k in seen_src or any(k in prev for prev in seen_src):
            continue
        if guard and not re.search(guard, text, re.IGNORECASE):
            continue
        hits.append((k, v))
        seen_src.add(k)
    return hits


def check_zh2en_faithfulness(src_zh: str, cand_en: str) -> tuple[list[str], dict[str, str]]:
    """0ms 物理守恒硬门控：检查实体/数字/代码词守恒、否定极性、长度压缩比与中文残留。"""
    issues: list[str] = []
    missing_anchors: dict[str, str] = {}
    en = (cand_en or "").strip()
    if not en:
        return ["empty"], {}
    if CJK_CHAR_RE.search(en):
        issues.append("cjk_leak")

    en_low = en.lower()
    # 1. 反引号代码/文件名必须原样保留
    for code_tok in re.findall(r"`([^`\n]+)`", src_zh):
        tok = code_tok.strip()
        if len(tok) >= 2 and tok.lower() not in en_low:
            issues.append(f"missing_code:{tok}")
            missing_anchors[tok] = tok

    # 2. 2 位以上数字/小数/端口号守恒（放过单个数字 1，常自然翻成 a/one）
    src_no_code = re.sub(r"`[^`\n]+`", " ", src_zh)
    for num in re.findall(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?(?![A-Za-z0-9_.])", src_no_code):
        if len(num) >= 2 and num not in en:
            issues.append(f"missing_num:{num}")
            missing_anchors[num] = num

    # 3. 长度 >= 3 的英文专有名词/文件名守恒
    for word in re.findall(r"\b[A-Za-z][A-Za-z0-9_.-]{2,}\b", src_no_code):
        if word.lower() not in en_low:
            issues.append(f"missing_en:{word}")
            missing_anchors[word] = word

    # 4. 否定极性守恒（防止“别删/不要/没/不是”被翻成肯定句）
    if NEG_ZH_RE.search(src_no_code) and not NEG_EN_RE.search(en):
        issues.append("lost_negation")

    # 5. 信息压缩比异常拦截（抓死 "请用中文回答我" -> "I need to" 或短句复读长上文）
    zh_cnt = len(CJK_CHAR_RE.findall(src_no_code))
    en_words = re.findall(r"[A-Za-z0-9']+", en)
    if zh_cnt >= 6 and len(en_words) <= 2:
        issues.append("severe_truncation")
    if 0 < zh_cnt <= 10 and len(en_words) > max(26, zh_cnt * 4 + 8):
        issues.append("context_hallucination")

    return issues, missing_anchors


def cycle_zh_similarity(src_zh: str, back_zh: str) -> float:
    """去虚词单字/双字混合 + 肯定否定极性对齐的回译保真度打分，避免被字面虚词复读误导。"""
    stop_chars = set("的了呢啊吧嘛呀着过就都也把被")

    def feat(s: str) -> tuple[set[str], set[str]]:
        clean = re.sub(r"[\s，。！？,.!?:：;；、\"'“”‘’()（）\-—~～]+", "", s.lower())
        core = "".join(c for c in clean if c not in stop_chars) or clean
        u = set(core)
        # 归一高频口语同义核心词（如“对/是的”“回复/回答”“不要/别”）
        if re.search(r"(?:^|是|说|指)(?:对|是的|没错|正确)", clean):
            u.add("__AFFIRM__")
        if NEG_ZH_RE.search(clean):
            u.add("__NEG__")
        if any(w in clean for w in ("回答", "回复")):
            u.add("__REPLY__")
        if any(w in clean for w in ("回顾", "回头看", "回看")):
            u.add("__LOOKBACK__")
        b = {core[i : i + 2] for i in range(len(core) - 1)} if len(core) > 1 else set()
        return u, b

    u1, b1 = feat(src_zh)
    u2, b2 = feat(back_zh)
    if not u1 or not u2:
        return 0.0
    f1_u = (2.0 * len(u1 & u2)) / (len(u1) + len(u2))
    f1_b = (2.0 * len(b1 & b2)) / (len(b1) + len(b2)) if (b1 and b2) else f1_u
    return 0.65 * f1_u + 0.35 * f1_b


def lookup_short_chat_reply(text: str, style: str) -> str | None:
    """识别整句严格属于高频孤立聊天应答词的情况，防止无上文时单字多义误译成介词（如"对"->"for"）。"""
    norm = re.sub(r"[\s。！!？?，,、~～.]+$", "", text.strip())
    norm = re.sub(r"^[\s，,]+", "", norm)
    entry = SHORT_CHAT_REPLIES.get(norm)
    if not entry:
        return None
    return entry.get(style, entry["natural"])


def build_zh2en_req(
    style: str,
    text: str,
    is_hymt3: bool,
    context: str = "",
    force_en_prompt: bool = False,
    glossary_hits: list[tuple[str, str]] | None = None,
) -> tuple[str, list[str]]:
    one_line = normalize_zh_input(text)
    if is_hymt3:
        if force_en_prompt:
            return f"{HY_ZH2EN_EN_FALLBACK}{one_line}{HY_AST}", HY_STOPS + ["\n"]
        tgt = HY_ZH2EN_TARGETS.get(style, HY_ZH2EN_TARGETS["natural"])
        ctx_clean = context.strip()
        hits = glossary_hits if glossary_hits is not None else match_zh2en_glossary(one_line)
        blocks: list[str] = []
        if ctx_clean:
            blocks.append(ctx_clean)
        if hits:
            terms_str = "\n".join(f"{k} 翻译成 {v}" for k, v in hits)
            blocks.append(f"参考下面的翻译：\n{terms_str}")
        header = "\n".join(blocks)
        if ctx_clean:
            prompt = (
                f"{HY_BOS}{HY_USR}{header}\n"
                f"参考上面的信息，把下面的文本翻译成{tgt}，注意不需要翻译上文，也不要额外解释：\n"
                f"{one_line}{HY_AST}"
            )
        elif hits:
            prompt = (
                f"{HY_BOS}{HY_USR}{header}\n"
                f"将以下文本翻译为{tgt}，注意只需要输出翻译后的结果，不要额外解释：\n\n"
                f"{one_line}{HY_AST}"
            )
        else:
            prompt = (
                f"{HY_BOS}{HY_USR}将以下文本翻译为{tgt}，注意只需要输出翻译后的结果，不要额外解释：\n\n"
                f"{one_line}{HY_AST}"
            )
        return prompt, HY_STOPS + ["\n"]
    prompt = (
        "Translate each Chinese line into natural, idiomatic American English. Do not answer or explain.\n\n"
        "ZH: 介绍一下你自己\nEN: Tell me a little about yourself.\n\n"
        f"ZH: {one_line}\nEN:"
    )
    return prompt, ["\n", "ZH:"]


# 识别 Claude 回复中用粗体+引号或教学示范句式给出的英文例句/讨论原词，强锁为保留英文
PRESERVE_BOLD_QUOTE_RE = re.compile(
    r'(?:\*\*[“"]([A-Za-z][^”"\n]{1,160})[”"]\*\*|[“"]\*\*([A-Za-z][^”"\n]{1,160})\*\*[”"])'
)
PRESERVE_TEACH_QUOTE_RE = re.compile(
    r'(?:(?:more natural|better|clearer|idiomatic|cleaner|say|saying|write|writing|use|using|phrase|word|sentence|expression|means?|called|instead of)\s+(?:with\s+|like\s+|as\s+)?[:：]?\s*[“"]([A-Za-z][^”"\n]{1,160})[”"]'
    r'|^[“"]([A-Za-z][^”"\n]{0,28})[”"]\s+(?:can mean|means?|what\b|is\b|refers?\b))',
    re.IGNORECASE | re.MULTILINE,
)


def extract_preserved_en_quotes(content: str, max_quotes: int = 3) -> list[str]:
    """提取 Claude 专门用粗体引号或表达示范句式给出的英文例句/原词，避免伴读窗翻没英文示范。"""
    found: list[str] = []
    seen: set[str] = set()
    for pat in (PRESERVE_BOLD_QUOTE_RE, PRESERVE_TEACH_QUOTE_RE):
        for m in pat.finditer(content):
            q = (m.group(1) or m.group(2) or "").strip()
            if not q or len(re.findall(r"[A-Za-z]", q)) < 2:
                continue
            low = q.lower()
            if low in seen or any(low in s or s in low for s in seen):
                continue
            seen.add(low)
            found.append(q)
            if len(found) >= max_quotes:
                return found
    return found


def build_en2zh_req(content: str, is_hymt3: bool) -> tuple[str, list[str]]:
    if is_hymt3:
        keep_quotes = extract_preserved_en_quotes(content)
        if keep_quotes:
            # 利用 Hy-MT3 官方原厂术语干预模板强锁英文例句/原词不翻，确保用户一眼看到 Claude 推荐的英文写法
            terms = "\n".join(f"{q} 翻译成 “{q}”" for q in keep_quotes)
            prompt = (
                f"{HY_BOS}{HY_USR}参考下面的翻译：\n{terms}\n"
                "将以下文本翻译为自然流畅的简体中文，严格保留Markdown格式、粗体斜体标记、行内代码与参考翻译中的英文原句，"
                f"注意只需要输出翻译后的结果，不要额外解释：\n\n{content}{HY_AST}"
            )
            return prompt, HY_STOPS
        return f"{HY_EN2ZH_PREFIX}{content}{HY_AST}", HY_STOPS
    return f"{QWEN_EN2ZH_PREFIX}{content}</source><|im_end|>\n<|im_start|>assistant\n", ["<|im_end|>", "<|endoftext|>"]


def clean_zh2en(raw: str, source: str) -> str:
    s = WRAP_TAG_RE.sub("", THINK_TAG_RE.sub("", raw)).strip()
    s = re.sub(r"^(?:English|Translation)\s*:\s*", "", s, flags=re.IGNORECASE).strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'", "“", "”") and not any(q in source for q in ('"', "'", "“", "”")):
        s = s[1:-1].strip()
    if "\n" not in source.strip():
        s = " ".join(ln.strip() for ln in s.splitlines() if ln.strip())
    return s


# 线程级 HTTP Keep-Alive 持久连接池，消灭本地 127.0.0.1:18766 重复握手延迟
_TLS = threading.local()


def _get_llama_conn(timeout: float = 45.0) -> http.client.HTTPConnection:
    conn = getattr(_TLS, "conn", None)
    if conn is None:
        conn = http.client.HTTPConnection(LLAMA_HOST, LLAMA_PORT, timeout=timeout)
        _TLS.conn = conn
    else:
        conn.timeout = timeout
    return conn


def _reset_llama_conn() -> None:
    if conn := getattr(_TLS, "conn", None):
        try:
            conn.close()
        except Exception:
            pass
        _TLS.conn = None


def llama_complete(
    prompt: str,
    max_tokens: int,
    temperature: float,
    stop: list[str],
    stream: bool = False,
    id_slot: int = -1,
    is_hymt3: bool = True,
):
    """走 llama-server 原生 /completion + Keep-Alive 长连接 + 双槽位独立 KV 缓存。"""
    body = {
        "prompt": prompt,
        "n_predict": max_tokens,
        "temperature": temperature,
        "top_k": 20 if is_hymt3 else 40,
        "top_p": 0.6 if is_hymt3 else 0.9,
        "repeat_penalty": 1.05 if is_hymt3 else 1.0,
        "cache_prompt": True,
        "stop": stop,
        "stream": stream,
    }
    if id_slot >= 0:
        body["id_slot"] = id_slot
    payload = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json", "Connection": "keep-alive"}

    def _open_resp(timeout: float):
        for attempt in range(2):
            conn = _get_llama_conn(timeout)
            try:
                conn.request("POST", "/completion", body=payload, headers=headers)
                resp = conn.getresponse()
                if resp.status == 200:
                    return resp
                resp.read()
                raise RuntimeError(f"llama-server HTTP {resp.status}")
            except Exception:
                _reset_llama_conn()
                if attempt == 1:
                    raise

    if not stream:
        resp = _open_resp(45.0)
        return str(json.loads(resp.read().decode("utf-8")).get("content", ""))

    def _gen():
        resp = _open_resp(90.0)
        finished = False
        try:
            while True:
                raw_line = resp.readline()
                if not raw_line:
                    finished = True
                    break
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line.startswith("data:"):
                    continue
                data_s = line[5:].strip()
                if data_s == "[DONE]":
                    continue
                try:
                    obj = json.loads(data_s)
                    if tok := obj.get("content", ""):
                        yield tok
                except Exception:
                    continue
        except Exception:
            _reset_llama_conn()
            raise
        finally:
            if not finished:
                _reset_llama_conn()

    return _gen()


class LlamaManager:
    """按需拉起 + 闲置/关 Claude 自动卸载显存 + GPU 故障自动回退 CPU。"""

    def __init__(self, on_claude_change=None) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._dev: str | None = None
        self.is_hymt3 = True
        self._last_used = 0.0
        self._busy = 0
        self._err = ""
        self.claude_alive = is_claude_running()
        self._on_claude_change = on_claude_change
        self._stop = threading.Event()
        threading.Thread(target=self._idle_loop, daemon=True).start()

    def _alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _health(self, timeout: float = 0.8) -> bool:
        try:
            with urllib.request.urlopen(f"http://{LLAMA_HOST}:{LLAMA_PORT}/health", timeout=timeout) as r:
                return r.status == 200 and json.loads(r.read().decode("utf-8", "ignore") or "{}").get("status", "ok") == "ok"
        except Exception:
            return False

    def _spawn(self, mode: str) -> bool:
        model_path, is_hymt3 = active_model()
        if not LLAMA_BIN.exists() or not model_path.exists():
            self._err = "缺少离线推理引擎或翻译模型文件"
            return False
        self.is_hymt3 = is_hymt3
        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = ":".join(p for p in (str(LLAMA_DIR), "/usr/lib/wsl/lib", env.get("LD_LIBRARY_PATH", "")) if p)
        cmd = [
            str(LLAMA_BIN), "-m", str(model_path),
            "--host", LLAMA_HOST, "--port", str(LLAMA_PORT),
            "-c", "4096", "-np", "2", "-b", "512", "-t", "4",
            "--no-webui", "--load-mode", "none",
        ]
        # 1.8B 在 8GB 显存下使用默认无损 f16 KV 缓存，彻底消除注意力层的 8-bit 量化抖动
        cmd += ["-ngl", "99", "--flash-attn", "on"] if mode == "gpu" else ["-ngl", "0", "--device", "none"]
        with open("/tmp/claude-cage-llama.log", "wb") as fp:
            self._proc = subprocess.Popen(cmd, stdout=fp, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        self._dev = mode

        deadline = time.monotonic() + 35.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                self._err = f"llama-server ({mode}) 启动退出"
                self._proc = self._dev = None
                return False
            if self._health():
                self._last_used, self._err = time.monotonic(), ""
                return True
            time.sleep(0.12)
        self.unload()
        self._err = f"llama-server ({mode}) 启动超时"
        return False

    def ensure_ready(self, preferred: str | None = None) -> str:
        want = preferred or load_prefs()["device_mode"]
        with self._lock:
            if self._alive() and self._dev == want and self._health():
                self._last_used = time.monotonic()
                return self._dev
            if self._alive():
                self.unload()
            if self._spawn(want):
                return want
            if want == "gpu" and self._spawn("cpu"):
                return "cpu"
            raise RuntimeError(self._err or "本地离线翻译模型未能启动")

    def unload(self) -> bool:
        with self._lock:
            if self._proc is None:
                self._dev = None
                return False
            proc, self._proc, self._dev = self._proc, None, None
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
            return True

    def mark_busy(self, delta: int) -> None:
        with self._lock:
            self._busy = max(0, self._busy + delta)
            self._last_used = time.monotonic()

    def status(self) -> dict:
        prefs = load_prefs()
        mpath, is_hymt3 = active_model()
        with self._lock:
            loaded = self._alive()
            idle_left = max(0, int(prefs["idle_unload_sec"] - (time.monotonic() - self._last_used))) if loaded and self._last_used else 0
            dev, err = (self._dev if loaded else None), self._err
        used, total = query_vram_mb()
        return {
            "ok": True, "model_name": mpath.name, "is_hymt3": is_hymt3,
            "model_exists": mpath.exists(), "engine_exists": LLAMA_BIN.exists(),
            "model_loaded": loaded, "running_device": dev, "idle_left_sec": idle_left,
            "vram_used_mb": used, "vram_total_mb": total, "last_error": err,
            "claude_alive": self.claude_alive, "prefs": prefs,
        }

    def _idle_loop(self) -> None:
        saw_claude = self.claude_alive
        prev_alive = self.claude_alive
        while not self._stop.wait(2.0):
            alive = is_claude_running()
            self.claude_alive = alive
            if alive != prev_alive:
                prev_alive = alive
                if self._on_claude_change:
                    try:
                        self._on_claude_change(alive)
                    except Exception:
                        pass
            if alive:
                saw_claude = True
            with self._lock:
                if self._alive() and self._busy == 0:
                    elapsed = time.monotonic() - self._last_used
                    if (saw_claude and not alive and elapsed >= 2.0) or elapsed >= load_prefs()["idle_unload_sec"]:
                        self.unload()
                        if not alive:
                            saw_claude = False

    def shutdown(self) -> None:
        self._stop.set()
        self.unload()


class ReaderHub:
    """单源真理伴读状态中心：有序翻译管线 + 确定性 msg_key 幂等去重 + 实时 SSE 广播。"""

    def __init__(self, translate_fn, history_file: pathlib.Path = HISTORY_FILE, start_worker: bool = True) -> None:
        self._translate_fn = translate_fn
        self._history_file = history_file
        self._lock = threading.RLock()
        self._items: list[dict] = []
        self._backup: list[dict] = []
        self._seq = 0
        self._paused = False
        self._theme = self._read_initial_theme()
        self._last_user_ts = 0.0
        self._collector_ping = 0.0
        self._input_box: dict | None = None
        self._input_box_ts = 0.0

        # 按 msg_key 精确跟踪已受理的序号与实时卡片状态（杜绝重复翻译与并发互杀）
        self._accepted_seqs: dict[str, set[int]] = {}
        self._done_keys: set[str] = set()
        self._live_cards: dict[str, dict] = {}
        self._clear_epoch = 0

        self._work_q: queue.Queue = queue.Queue()
        self._subs: set[queue.Queue] = set()
        self._stop = threading.Event()
        self._load_history()
        if start_worker:
            threading.Thread(target=self._worker_loop, daemon=True).start()

    @staticmethod
    def _read_initial_theme() -> str:
        try:
            if DETECTED_THEME_FILE.exists():
                t = DETECTED_THEME_FILE.read_text(encoding="utf-8").strip()
                if t in ("claude-dark", "claude-light"):
                    return t
        except OSError:
            pass
        return "claude-dark"

    def _load_history(self) -> None:
        if not self._history_file.exists():
            return
        try:
            file_mtime = self._history_file.stat().st_mtime
            data = json.loads(self._history_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._items = [x for x in data if isinstance(x, dict)][-MAX_HISTORY:]
                self._seq = max((int(x.get("id", 0)) for x in self._items), default=0)
                for idx, it in enumerate(self._items):
                    if "epoch" not in it and idx >= len(self._items) - 2:
                        # 兼容旧历史文件：仅对最后 2 条赋予文件修改时间，热更新重启不丢当前对话上下文
                        it["epoch"] = file_mtime
                    if mk := it.get("msg_key"):
                        self._done_keys.add(str(mk))
        except Exception:
            pass

    def recent_chat_context(
        self,
        max_turns: int = 2,
        max_age_sec: float = 600.0,
        max_chars: int = 440,
        now_ts: float | None = None,
    ) -> str:
        """提取最近 1~2 轮活跃聊天上文（仅限近 10 分钟内、排除划译选段，长回复优先保留末尾提问句）。"""
        now = time.time() if now_ts is None else now_ts
        selected: list[str] = []
        with self._lock:
            candidates = list(self._items)
        for it in reversed(candidates):
            if len(selected) >= max_turns:
                break
            if it.get("source") == "selection":
                continue
            ep = float(it.get("epoch") or 0.0)
            if ep <= 0.0 or (now - ep) > max_age_sec:
                continue
            role = "Claude" if it.get("role") == "assistant" else "User"
            raw_en = str(it.get("en") or "").strip()
            if not raw_en:
                continue
            # 去掉代码块噪音并单行折叠，长回复保留末尾部分（提问与核心结论通常在结尾）
            clean = FENCED_CODE_RE.sub(" [code] ", raw_en)
            clean = re.sub(r"\s+", " ", clean).strip()
            if not clean:
                continue
            per_limit = 260 if role == "Claude" else 140
            if len(clean) > per_limit:
                tail = clean[-per_limit:]
                sp = tail.find(" ")
                clean = ("..." + tail[sp + 1 :]) if 0 < sp < 32 else ("..." + tail)
            selected.append(f"{role}: {clean}")
        selected.reverse()
        ctx = "\n".join(selected)
        if len(ctx) > max_chars:
            ctx = ctx[-max_chars:]
        return ctx

    def _save_history(self) -> None:
        try:
            self._history_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._history_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._items[-MAX_HISTORY:], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self._history_file)
        except Exception:
            pass

    def _broadcast(self, event: str, payload: dict) -> None:
        with self._lock:
            dead = []
            for q in self._subs:
                try:
                    q.put_nowait((event, payload))
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subs.discard(q)

    def subscribe(self) -> tuple[queue.Queue, dict]:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            self._subs.add(q)
            snap = self.snapshot()
        return q, snap

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs.discard(q)

    def snapshot(self, claude_alive: bool = True) -> dict:
        with self._lock:
            items = [dict(x) for x in self._items]
            # 附带正在流式翻译中但尚未归档的卡片，新开窗瞬间也能无缝接力
            for card in self._live_cards.values():
                items.append(dict(card))
            return {
                "ok": True,
                "items": items,
                "latest_id": self._seq,
                "done_keys": sorted(self._done_keys)[-120:],
                "paused": self._paused,
                "theme": self._theme,
                "last_user_ts": self._last_user_ts,
                "collector_alive": (time.monotonic() - self._collector_ping) < 15.0,
                "claude_alive": claude_alive,
            }

    def list_since(self, since_id: int = 0) -> tuple[list[dict], int]:
        with self._lock:
            return [dict(x) for x in self._items if int(x.get("id", 0)) > since_id], self._seq

    def set_theme(self, theme: str) -> str:
        if theme not in ("claude-dark", "claude-light"):
            return self._theme
        changed = False
        with self._lock:
            if theme != self._theme:
                self._theme = theme
                changed = True
        try:
            DETECTED_THEME_FILE.write_text(theme, encoding="utf-8")
        except OSError:
            pass
        if changed:
            self._broadcast("theme", {"theme": theme})
        return theme

    def set_paused(self, paused: bool) -> bool:
        with self._lock:
            self._paused = bool(paused)
            p = self._paused
        self._broadcast("state", {"paused": p})
        return p

    def mark_collector_ping(self) -> None:
        self._collector_ping = time.monotonic()

    def set_input_box(self, box: dict) -> None:
        with self._lock:
            self._input_box = dict(box)
            self._input_box_ts = time.monotonic()

    def get_input_box(self, max_age: float = 8.0) -> dict | None:
        with self._lock:
            if not self._input_box or (time.monotonic() - self._input_box_ts) > max_age:
                return None
            return dict(self._input_box)

    def notify_claude_alive(self, alive: bool) -> None:
        self._broadcast("state", {"claude_alive": alive})

    def append_completed(self, role: str, zh: str, en: str = "", source: str = "auto", msg_key: str = "") -> dict:
        with self._lock:
            if self._items and (self._items[-1].get("role"), self._items[-1].get("zh"), self._items[-1].get("en")) == (role, zh, en):
                return dict(self._items[-1])
            self._seq += 1
            item = {
                "id": self._seq,
                "msg_key": msg_key or f"{role}#{self._seq}",
                "role": role,
                "zh": zh,
                "en": en,
                "source": source,
                "ts": time.strftime("%H:%M"),
                "epoch": time.time(),
                "streaming": False,
            }
            if role == "user":
                self._last_user_ts = time.time()
            if msg_key:
                self._done_keys.add(msg_key)
            self._items = (self._items + [item])[-MAX_HISTORY:]
            self._save_history()
        self._broadcast("item", {"item": item})
        return item

    def clear(self) -> int:
        with self._lock:
            n = len(self._items)
            if n:
                self._backup, self._items = [dict(x) for x in self._items], []
                self._save_history()
            self._live_cards.clear()
            self._clear_epoch += 1
        self._broadcast("clear", {"cleared": n})
        return n

    def restore(self) -> list[dict]:
        with self._lock:
            if self._backup:
                self._items, self._backup = [dict(x) for x in self._backup], []
                self._save_history()
            items = [dict(x) for x in self._items]
        self._broadcast("restore", {"items": items})
        return items

    def ingest(
        self,
        msg_key: str,
        seq: int,
        seg: str,
        sep: str = "\n\n",
        full_en: str = "",
        final: bool = False,
        source: str = "auto",
        ts: str = "",
        reset: bool = False,
    ) -> dict:
        """幂等受理一个结构化翻译片段（来自无头采集器或 Claude 前台剪贴板；支持 reset 原地重译）。"""
        msg_key = str(msg_key or "").strip()
        if not msg_key:
            return {"ok": False, "accepted": False, "reason": "empty msg_key"}
        self.mark_collector_ping()

        # 手动划译（selection 等非自动流）预先过滤纯网址/纯代码/过短文本，杜绝伴读窗闪出空卡片再消失
        if source != "auto":
            skip, reason = should_skip_en2zh(seg or full_en)
            if skip:
                return {"ok": True, "accepted": False, "reason": reason}

        with self._lock:
            if source == "auto" and self._paused:
                return {"ok": True, "accepted": False, "reason": "paused"}
            if source == "auto" and msg_key in self._done_keys:
                return {"ok": True, "accepted": False, "reason": "already_done"}
            if source != "auto" and (msg_key in self._done_keys or (seq == 0 and msg_key in self._live_cards)):
                self._seq += 1
                msg_key = f"{msg_key}@{self._seq}"
            seen_seqs = self._accepted_seqs.setdefault(msg_key, set())
            if reset:
                seen_seqs.clear()
            elif seq in seen_seqs:
                return {"ok": True, "accepted": False, "reason": "duplicate_seq"}
            seen_seqs.add(seq)
            epoch = self._clear_epoch
            if msg_key not in self._live_cards:
                if not seg.strip() and final:
                    self._done_keys.add(msg_key)
                    return {"ok": True, "accepted": False, "reason": "empty_final"}
                card = {
                    "id": 0,
                    "msg_key": msg_key,
                    "role": "assistant",
                    "zh": "",
                    "en": full_en or seg,
                    "source": source,
                    "ts": ts or time.strftime("%H:%M"),
                    "streaming": True,
                }
                self._live_cards[msg_key] = card
                self._broadcast("item", {"item": dict(card)})
            else:
                card = self._live_cards[msg_key]
                if reset:
                    card["zh"] = ""
                    self._broadcast("delta", {"msg_key": msg_key, "zh": "", "en": full_en})
                if full_en:
                    card["en"] = full_en
                    self._broadcast("meta", {"msg_key": msg_key, "en": full_en})

        self._work_q.put((epoch, msg_key, seg, sep, full_en, bool(final), source, bool(reset)))
        return {"ok": True, "accepted": True}

    def _worker_loop(self) -> None:
        """单消费者有序翻译循环：按入队顺序逐句调 Slot 1 翻译，绝不乱序、绝不互杀。"""
        while not self._stop.is_set():
            try:
                epoch, msg_key, seg, sep, full_en, final, source, reset = self._work_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._process_one(epoch, msg_key, seg, sep, full_en, final, source, reset)
            except Exception as e:
                self._broadcast("error", {"msg_key": msg_key, "error": str(e)})
            finally:
                self._work_q.task_done()

    def _process_one(self, epoch: int, msg_key: str, seg: str, sep: str, full_en: str, final: bool, source: str, reset: bool = False) -> None:
        with self._lock:
            if epoch != self._clear_epoch or msg_key not in self._live_cards:
                return
            card = self._live_cards[msg_key]
            if reset:
                card["zh"] = ""
            acc_zh = card["zh"]
            if full_en:
                card["en"] = full_en

        seg_clean = (seg or "").strip()
        if seg_clean:
            skip, _ = should_skip_en2zh(seg_clean)
            if not skip:
                prefix = (acc_zh + sep) if acc_zh else ""
                chunks: list[str] = []
                last_push = 0.0
                for _kind, part in self._translate_fn(seg_clean):
                    with self._lock:
                        if epoch != self._clear_epoch or msg_key not in self._live_cards:
                            return
                    chunks.append(part)
                    now = time.monotonic()
                    if last_push == 0.0 or now - last_push >= 0.03:
                        last_push = now
                        cur_zh = prefix + "".join(chunks)
                        with self._lock:
                            if msg_key in self._live_cards:
                                self._live_cards[msg_key]["zh"] = cur_zh
                        self._broadcast("delta", {"msg_key": msg_key, "zh": cur_zh, "en": full_en})
                res_seg = "".join(chunks).strip()
                if res_seg:
                    acc_zh = prefix + res_seg
                    with self._lock:
                        if msg_key in self._live_cards:
                            self._live_cards[msg_key]["zh"] = acc_zh
                    self._broadcast("delta", {"msg_key": msg_key, "zh": acc_zh, "en": full_en})
            elif source == "auto":
                # 自动伴读遇到纯数字（如猜数字答案 "83"）、纯中文或纯代码时，原样入流不悄悄吞掉
                prefix = (acc_zh + sep) if acc_zh else ""
                acc_zh = prefix + seg_clean
                with self._lock:
                    if msg_key in self._live_cards:
                        self._live_cards[msg_key]["zh"] = acc_zh
                self._broadcast("delta", {"msg_key": msg_key, "zh": acc_zh, "en": full_en})

        if final:
            with self._lock:
                if epoch != self._clear_epoch or msg_key not in self._live_cards:
                    return
                card = self._live_cards.pop(msg_key)
                self._accepted_seqs.pop(msg_key, None)
                self._done_keys.add(msg_key)
                if len(self._done_keys) > 400:
                    self._done_keys = set(list(self._done_keys)[-300:])
                final_zh = card["zh"].strip()
                if not final_zh:
                    self._broadcast("drop", {"msg_key": msg_key})
                    return
                self._seq += 1
                card["id"] = self._seq
                card["zh"] = final_zh
                card["epoch"] = time.time()
                card["streaming"] = False
                self._items = (self._items + [card])[-MAX_HISTORY:]
                self._save_history()
                done_card = dict(card)
            self._broadcast("done", {"item": done_card})

    def shutdown(self) -> None:
        self._stop.set()


def iter_en2zh_chunks(text: str):
    """使用 Slot 1 流式翻译单段或整篇英文 Markdown（代码块原样透传）。"""
    MANAGER.mark_busy(1)
    try:
        MANAGER.ensure_ready()
        for idx, (kind, content) in enumerate(split_markdown_segments(text)):
            if idx > 0:
                yield "sep", "\n\n"
            if kind == "code":
                yield "code", content
            else:
                prompt, stops = build_en2zh_req(content, MANAGER.is_hymt3)
                for tok in llama_complete(
                    prompt,
                    max(512, min(1800, len(content) * 3 + 200)),
                    0.15,
                    stops,
                    stream=True,
                    id_slot=1,
                    is_hymt3=MANAGER.is_hymt3,
                ):
                    if clean := WRAP_TAG_RE.sub("", tok):
                        yield "prose", clean
    finally:
        MANAGER.mark_busy(-1)


HUB: ReaderHub | None = None
MANAGER: LlamaManager | None = None


class TranslatorHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args): return

    def _send_json(self, data: dict, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

    def _sse(self, event: str, payload: dict) -> None:
        self.wfile.write(f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.flush()

    def do_GET(self):
        assert MANAGER is not None and HUB is not None
        path = self.path.split("?", 1)[0]
        if path == "/health":
            st = MANAGER.status()
            st["collector_alive"] = (time.monotonic() - HUB._collector_ping) < 15.0
            st["theme"] = HUB._theme
            return self._send_json(st)
        if path == "/prefs":
            return self._send_json({"ok": True, "prefs": load_prefs()})
        if path == "/reader/state":
            return self._send_json(HUB.snapshot(MANAGER.claude_alive))
        if path == "/reader/input-box":
            box = HUB.get_input_box()
            return self._send_json({"ok": bool(box), "box": box})
        if path == "/reader/stream":
            return self._serve_sse()
        if path == "/history":
            since = 0
            if "since=" in self.path:
                try:
                    since = int(self.path.split("since=", 1)[1].split("&", 1)[0])
                except Exception:
                    pass
            items, latest = HUB.list_since(since)
            return self._send_json({"ok": True, "items": items, "latest_id": latest, "claude_alive": MANAGER.claude_alive})
        self.send_error(HTTPStatus.NOT_FOUND)

    def _serve_sse(self) -> None:
        assert MANAGER is not None and HUB is not None
        q, snap = HUB.subscribe()
        snap["claude_alive"] = MANAGER.claude_alive
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self._sse("init", snap)
            while True:
                try:
                    ev, data = q.get(timeout=15.0)
                    self._sse(ev, data)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            HUB.unsubscribe(q)

    def do_POST(self):
        assert MANAGER is not None and HUB is not None
        path = self.path.split("?", 1)[0]
        if path == "/reader/ingest":
            try:
                b = self._read_json()
                res = HUB.ingest(
                    msg_key=str(b.get("msg_key", "")),
                    seq=int(b.get("seq", 0)),
                    seg=str(b.get("seg", "")),
                    sep=str(b.get("sep", "\n\n")),
                    full_en=str(b.get("full_en", "")),
                    final=bool(b.get("final", False)),
                    source=str(b.get("source", "auto")),
                    ts=str(b.get("ts", "")),
                    reset=bool(b.get("reset", False)),
                )
                return self._send_json(res)
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 400)
        if path == "/reader/ping":
            HUB.mark_collector_ping()
            return self._send_json({"ok": True, "claude_alive": MANAGER.claude_alive})
        if path == "/reader/input-box":
            try:
                b = self._read_json()
                if isinstance(b, dict) and int(b.get("w", 0)) >= 100 and int(b.get("win_w", 0)) >= 200:
                    HUB.set_input_box({
                        "x": int(b.get("x", 0)),
                        "y": int(b.get("y", 0)),
                        "w": int(b.get("w", 0)),
                        "h": int(b.get("h", 0)),
                        "rel_x": int(b.get("rel_x", 0)),
                        "rel_y": int(b.get("rel_y", 0)),
                        "win_w": int(b.get("win_w", 0)),
                        "win_h": int(b.get("win_h", 0)),
                        "focused": bool(b.get("focused", False)),
                    })
                return self._send_json({"ok": True})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 400)
        if path == "/reader/pause":
            try:
                b = self._read_json()
                p = HUB.set_paused(bool(b.get("paused", not HUB._paused)))
                return self._send_json({"ok": True, "paused": p})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 400)
        if path == "/clipboard/stage-files":
            try:
                b = self._read_json()
                rel_list = b.get("rel_paths") or []
                req_mode = str(b.get("mode", "auto"))
                if not isinstance(rel_list, list) or not rel_list:
                    return self._send_json({"ok": False, "error": "空文件列表"}, 400)
                root = WORKSPACE_ROOT.resolve()
                linux_paths: list[str] = []
                need_path_mode = False
                for rel in rel_list[:20]:
                    clean = str(rel).replace("\\", "/").lstrip("/")
                    p = (root / clean).resolve()
                    if p.is_file() and (p == root or root in p.parents):
                        linux_paths.append(str(p))
                        if p.suffix.lower() in CODE_PATH_EXTS or p.stat().st_size > CHAT_ATTACH_MAX_BYTES:
                            need_path_mode = True
                if not linux_paths:
                    return self._send_json({"ok": False, "error": "工作区未找到可投递文件"}, 404)
                if not CLIP_STAGE_BIN.exists():
                    return self._send_json({"ok": False, "error": "剪贴板暂存器未安装"}, 500)
                eff_mode = "path" if (req_mode == "path" or (req_mode == "auto" and need_path_mode)) else "files"
                cmd = ["/usr/bin/python3", str(CLIP_STAGE_BIN)]
                if eff_mode == "path":
                    cmd.append("--as-path")
                cmd.extend(linux_paths)
                env = {
                    **os.environ,
                    "DISPLAY": os.environ.get("DISPLAY", ":0"),
                    "GDK_BACKEND": "x11",
                    "NO_AT_BRIDGE": "1",
                }
                subprocess.Popen(
                    cmd,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return self._send_json({"ok": True, "mode": eff_mode, "count": len(linux_paths), "linux_paths": linux_paths})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 500)
        if path == "/clipboard/stage-text":
            try:
                b = self._read_json()
                text = str(b.get("text", ""))
                if not text:
                    return self._send_json({"ok": False, "error": "空文本"}, 400)
                env = {
                    **os.environ,
                    "DISPLAY": os.environ.get("DISPLAY") or ":0",
                    "LANG": "en_US.UTF-8",
                    "LC_ALL": "en_US.UTF-8",
                }
                # 停止旧的文件暂存进程，避免争抢 X11 CLIPBOARD 所有权
                subprocess.run(["pkill", "-f", "cage-clipboard-stage"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                # 纯 C xclip 写入 UTF8_STRING（~5ms），注意重定向 stdout/stderr 防 pipe 阻塞
                p = subprocess.Popen(
                    ["/usr/bin/xclip", "-selection", "clipboard", "-i"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    start_new_session=True,
                )
                assert p.stdin is not None
                p.stdin.write(text.encode("utf-8"))
                p.stdin.close()
                p.wait(timeout=2.0)
                return self._send_json({"ok": p.returncode == 0, "bytes": len(text.encode("utf-8"))})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 500)
        if path == "/ime/deactivate":
            try:
                uid = os.getuid()
                env = {
                    **os.environ,
                    "DISPLAY": os.environ.get("DISPLAY") or ":0",
                    "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}",
                    "DBUS_SESSION_BUS_ADDRESS": os.environ.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path=/run/user/{uid}/bus",
                }
                p = subprocess.run(
                    ["/usr/bin/fcitx5-remote", "-c"],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                    check=False,
                )
                return self._send_json({"ok": p.returncode == 0})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 500)
        if path == "/reader/theme":
            try:
                b = self._read_json()
                t = HUB.set_theme(str(b.get("theme", "")))
                return self._send_json({"ok": True, "theme": t})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 400)
        if path == "/history/append":
            try:
                b = self._read_json()
                it = HUB.append_completed(
                    str(b.get("role", "assistant")),
                    str(b.get("zh", "")).strip(),
                    str(b.get("en", "")).strip(),
                    str(b.get("source", "auto")),
                    str(b.get("msg_key", "")),
                )
                return self._send_json({"ok": True, "item": it})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 400)
        if path == "/history/clear":
            return self._send_json({"ok": True, "cleared": HUB.clear()})
        if path == "/history/restore":
            return self._send_json({"ok": True, "items": HUB.restore()})
        if path == "/unload":
            return self._send_json({"ok": True, "unloaded": MANAGER.unload(), "status": MANAGER.status()})
        if path == "/warmup":
            if "async=1" in self.path:
                threading.Thread(target=lambda: MANAGER.ensure_ready() if not MANAGER._alive() else None, daemon=True).start()
                return self._send_json({"ok": True, "warming": True})
            try:
                return self._send_json({"ok": True, "device": MANAGER.ensure_ready(), "status": MANAGER.status()})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 500)
        if path == "/prefs":
            try:
                old, new = load_prefs(), save_prefs(self._read_json())
                if new["device_mode"] != old["device_mode"]:
                    MANAGER.unload()
                return self._send_json({"ok": True, "prefs": new, "status": MANAGER.status()})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 400)
        if path == "/translate":
            try:
                b = self._read_json()
            except Exception as e:
                return self._send_json({"ok": False, "error": f"无效请求: {e}"}, 400)
            text = str(b.get("text", "")).strip()
            direction = str(b.get("direction", "zh2en"))
            if not text:
                return self._send_json({"ok": False, "error": "空文本"}, 400)
            if direction == "zh2en":
                use_ctx = bool(b.get("use_context", True))
                custom_ctx = b.get("context")
                return self._zh2en(
                    text,
                    str(b.get("style") or load_prefs()["en_style"]),
                    bool(b.get("record_history", True)),
                    context=str(custom_ctx) if isinstance(custom_ctx, str) else (HUB.recent_chat_context() if use_ctx else ""),
                )
            if direction == "en2zh":
                return self._en2zh(text, stream=bool(b.get("stream", False)))
            return self._send_json({"ok": False, "error": f"不支持的方向: {direction}"}, 400)
        self.send_error(HTTPStatus.NOT_FOUND)

    def _zh2en(self, text: str, style: str, record: bool, context: str = "") -> None:
        assert MANAGER is not None and HUB is not None
        t0 = time.monotonic()
        # 无上下文且整句属于极短孤立口语应答词时直接 0ms 消歧（根绝"对"->"for"、"行"->"Go"）
        short_fallback = lookup_short_chat_reply(text, style)
        if short_fallback and not context.strip():
            if record:
                HUB.append_completed("user", text, short_fallback, "ime")
            return self._send_json({
                "ok": True, "text": short_fallback, "device": MANAGER._dev or "instant",
                "style": style, "used_context": False, "elapsed_ms": int((time.monotonic() - t0) * 1000),
            })

        MANAGER.mark_busy(1)
        try:
            dev = MANAGER.ensure_ready()
            temp = HY_ZH2EN_TEMP.get(style, 0.10) if MANAGER.is_hymt3 else 0.15
            max_tok = max(96, min(512, len(text) * 4 + 48))
            norm_src = normalize_zh_input(text)
            hits = match_zh2en_glossary(norm_src) if MANAGER.is_hymt3 else []
            prompt, stops = build_zh2en_req(style, text, MANAGER.is_hymt3, context=context, glossary_hits=hits)
            raw = llama_complete(prompt, max_tok, temp, stops, id_slot=0, is_hymt3=MANAGER.is_hymt3)
            en = clean_zh2en(raw, text)
            refined = False

            # 0ms 物理守恒硬门控 + 条件触发回译自检纠偏（正常句子 0 额外开销，仅疑似翻车时秒级自愈）
            if MANAGER.is_hymt3:
                issues, anchors = check_zh2en_faithfulness(norm_src, en)
                if issues:
                    use_en_fb = ("cjk_leak" in issues) or ("severe_truncation" in issues)
                    retry_ctx = "" if ("context_hallucination" in issues or use_en_fb) else context
                    retry_hits = match_zh2en_glossary(norm_src, extra_terms=anchors, max_terms=6) if anchors else hits
                    p2, s2 = build_zh2en_req(
                        style,
                        text,
                        True,
                        context=retry_ctx,
                        force_en_prompt=use_en_fb,
                        glossary_hits=retry_hits,
                    )
                    raw2 = llama_complete(p2, max_tok, 0.06, s2, id_slot=0, is_hymt3=True)
                    en2 = clean_zh2en(raw2, text)
                    issues2, _ = check_zh2en_faithfulness(norm_src, en2)
                    if en2 and len(issues2) < len(issues):
                        en, refined = en2, True
                    elif en2 and en and en2 != en and len(issues2) == len(issues) and not CJK_CHAR_RE.search(en2):
                        # 缺陷数打平时用 Slot 1 极速反向回译比对原意保真度，择优输出
                        bt1_p, bt1_s = build_en2zh_req(en, True)
                        bt2_p, bt2_s = build_en2zh_req(en2, True)
                        bt1 = llama_complete(bt1_p, max_tok, 0.05, bt1_s, id_slot=1, is_hymt3=True)
                        bt2 = llama_complete(bt2_p, max_tok, 0.05, bt2_s, id_slot=1, is_hymt3=True)
                        if cycle_zh_similarity(norm_src, bt2) > cycle_zh_similarity(norm_src, bt1):
                            en, refined = en2, True

            # 孤立短应答词防介词错译保险（如极端上下文下仍把"对"误吐成"for"或"regarding"）
            if short_fallback and (not en or en.lower().strip(".!? ") in BAD_ISOLATED_WORDS):
                en = short_fallback

            en = en or text
            if record:
                HUB.append_completed("user", text, en, "ime")
            self._send_json({
                "ok": True, "text": en, "device": dev, "style": style,
                "used_context": bool(context.strip()), "glossary_hits": len(hits),
                "refined": refined, "elapsed_ms": int((time.monotonic() - t0) * 1000),
            })
        except Exception as e:
            self._send_json({"ok": False, "error": str(e), "fallback": text}, 500)
        finally:
            MANAGER.mark_busy(-1)

    def _en2zh(self, text: str, stream: bool) -> None:
        assert MANAGER is not None
        skip, reason = should_skip_en2zh(text)
        if not stream:
            if skip:
                return self._send_json({"ok": True, "skipped": True, "reason": reason, "text": ""})
            t0 = time.monotonic()
            try:
                out = THINK_TAG_RE.sub("", "".join(t for _, t in iter_en2zh_chunks(text))).strip()
                return self._send_json({"ok": True, "skipped": False, "text": out, "device": MANAGER._dev, "elapsed_ms": int((time.monotonic() - t0) * 1000)})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 500)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        if skip:
            return self._sse("skip", {"reason": reason})

        t0 = time.monotonic()
        try:
            for kind, chunk in iter_en2zh_chunks(text):
                self._sse("delta", {"kind": kind, "text": chunk})
            self._sse("done", {"ok": True, "device": MANAGER._dev, "elapsed_ms": int((time.monotonic() - t0) * 1000)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self._sse("error", {"error": str(e)})
            except Exception:
                pass


def main() -> None:
    global HUB, MANAGER
    HUB = ReaderHub(iter_en2zh_chunks)
    MANAGER = LlamaManager(on_claude_change=HUB.notify_claude_alive)
    server = ThreadingHTTPServer((HOST, PORT), TranslatorHandler)
    server.daemon_threads = True
    stop = lambda *_: threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        HUB.shutdown()
        MANAGER.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
