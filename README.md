<div align="center">

# Claude Warm Bridge

**Windows 11 + WSL 2 轻量隔离桌面与 100% 纯离线中英双语伴读工作台**

**简体中文** · [English](README_EN.md) · [Releases](https://github.com/pp1372923652-ai/claude-warm-bridge/releases)

[![License: MIT](https://img.shields.io/badge/License-MIT-D97757.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%2011%20%2B%20WSL%202-2B8258.svg)](#环境要求)
[![Offline](https://img.shields.io/badge/Translation-100%25%20离线零API费-4A6FA5.svg)](#核心特性)
[![Zero Patch](https://img.shields.io/badge/Claude%20Desktop-零魔改官方原版-1F1E1D.svg)](#免责声明与安全说明)

</div>

在 Windows 上通过 WSL 2 独立沙盒安全运行官方原版 Linux **Claude Desktop（Chat + Claude Code）**，在不修改客户端任何一行代码、不花一分钱翻译 API 费用的前提下，实现：
- **原地无感 Windows 原生中文直发（全输入法支持 + 中文连聊首键瞬唤）**：在 Claude 窗口直接敲拼音即可原地弹出无边框暖风输入条，0 吞字直进**豆包/微软拼音/微信/搜狗/`Win+H` 语音**，回车 0.1 秒译成地道美式英语直接发送，发完隐身不挡字、下一句直接敲字续聊（另有笼内原生 C++ `fcitx5` 方案兜底）
- **右侧原生贴边实时中文同声伴读**（自动跟随 Claude 深浅色、支持链接/代码渲染、4 档字号调节与单段划译）
- **沙盒全盘隔离 + 最大 2 GB 跨系统安全拖放**（C/D/E 盘不可见，拖文件松手回 Claude 按 `Ctrl+V` 直接发附件或路径）

---

## 视觉预览（自动跟随 Claude 深浅色）

| 暗色模式（暖炭编辑风） | 浅色模式（暖纸编辑风） |
| :---: | :---: |
| ![Reader Dark](docs/images/reader-dark.png) | ![Reader Light](docs/images/reader-light.png) |

---

## 核心特性

1. **原地无感 Windows 原生暖风输入条（全 TSF 输入法 + 中文连聊首键 0 吞字瞬唤）**
   - 彻底突破 WSLg 无法调用 Windows 商用神经网络输入法的局限：采用 `OleInitialize` + `RICHEDIT50W` `SES_USECTF` + 隐藏 Owner 窗，满血支持**豆包输入法 / 微软拼音 / 微信 / 搜狗 / `Win+H` 语音**等任意 Windows 输入法，自动将笼内旧版 `fcitx5` 锁回英文态零打架。
   - **像素级动态跟随 + 中文连聊无缝续打**：按无障碍树实时回报的 Claude 真实输入框坐标精准贴合（新对话页居中、聊天页贴底，支持拖动记位与双击顶部复位）；默认开启 **「中文连聊态」**，发完一句输入条隐身后，下一轮直接敲小写拼音 `a-z` 通过零阻塞 `WH_KEYBOARD_LL` 守门员原地秒弹并 0 吞字保序重放进输入法，无需反复按 `Ctrl+Space`；随时按 `Ctrl+Space` 切回纯英文直输态，对其他所有 Windows 软件 0 干扰。
   - **一步直发与实用操控**：右上角内置可记忆的 **`回车直发` / `回车填入`** 胶囊（默认回车约 **60~150 ms** 译成美式英语并直接发送给 Claude，任意模式下 `Ctrl+Enter` 强制直发、`Shift+Enter` 发中文、按 `Tab` 主动原地预览译文、`Esc` 收起、空框 `↑` 召回、框内 `Ctrl+V` 自动中转微信截图）；同时保留笼内自研 `fcitx5` C++ 原生插件（`libcageencommit.so`）+ 零残影 GTK3/Cairo 暖风候选窗作为 Linux 原生兜底方案。
   - **WSLg 稳定性加固**：纯文本交付严格单源写入 Windows 剪贴板交由 WSLg 原生同步，并禁用笼内 `fcitx5` 无用 `clipboard` 插件（`--disable=wayland,waylandim,clipboard`），彻底规避上游 WSLg `weston` 剪贴板竞态 `SIGABRT` 闪退。
2. **100% 纯离线本地双向翻译引擎（`Hy-MT3-1.8B-Q8_0` 五重精调 + GPU/CPU 双模式）**
   - 基于 `llama.cpp` + 近无损 8-bit 专业端侧翻译模型 **`Hy-MT3-1.8B-Q8_0`**（自动兼容 `Q4_K_M` 与无损 `f16` KV 缓存），**双槽位独立 KV 缓存**（Slot 0 中译英 / Slot 1 英译中互不干扰）+ Keep-Alive 长连接 + 闲置 5 分钟及关 Claude 自动卸载显存。
   - 严格对齐官方 `ZH ⇄ XX` 原厂中文指令分布，内置 **五重精调管线**：近 1~2 轮活跃对话上下文消歧、语境敏感美式地道术语干预（支持热更新个人词表 `config/glossary.json`）、口语无标点自动分句、0ms 物理守恒硬门控（防丢数字/代码/专有名词与否定极性反转）+ 异常回译自检纠偏、以及孤立短应答护栏（如「对→Yeah.」「错→Nope, not quite.」）。
3. **确定性无头采集 + Windows 原生贴边伴读窗**
   - **不魔改客户端、不做 HTTPS 解密、不注入调试端口**：使用 Linux 标准只读 W3C WAI-ARIA 契约（`URI + feed + posinset + prose + HTML tag`）精确还原 Markdown、超链接、删除线、分割线与代码块，单线程无头守护进程配 `systemd WatchdogSec=12s` 内核级看门狗，内存仅 ~17 MB。
   - **Windows 原生 DWM 磁吸伴读窗**：彻底告别 WSLg 窗口病，支持 Z 轴双窗一体浮层、**Win11 暗/浅双色原生标题栏实时一体融合**、自动过滤思考加载动画词、**自动保留 Claude 教学示范的粗体引号英文例句与讨论原词**、**4 档阅读字号切换与记忆（顶栏 `Aa` 或 `Ctrl + / - / 0`）**、点击译文链接走宿主机默认浏览器安全打开、Claude 前台专属 `Ctrl+C` 划译（支持同一段反复划译、复制纯网址零闪卡，且 100% 屏蔽其他 Windows 软件剪贴板）、全文搜索与清空撤销。
4. **微信截图直接 `Ctrl+V` 粘贴 + Chat / Claude Code 双栖 2 GB 拖放中转**
   - **微信 `Alt+A` / QQ / 系统截图直接粘贴**：原生 64 位 Win32 剪贴板零依赖读取 `image/png`、`PNG` 与 `CF_DIB / CF_DIBV5` 并无损转 PNG，截完图切回 Claude 瞬间自动同步进笼内 X11 剪贴板并轻提示，直接按 `Ctrl+V` 秒贴图片。
   - **解决 WSLg 原生无法拖文件进 Linux 窗口的痛点**，同时严守全盘隔离（仅挂载专属 `workspace/`）：支持单文件最大 **2 GB** 流式传入，图片/文档/代码自动写入笼内 X11 剪贴板（`image/png` + `text/uri-list`），松手切回 Claude 按 `Ctrl+V` 直接挂附件；`.mp4` 视频与大文件自动备好笼内安全路径，在 Claude Code 按 `Ctrl+V` 直接引用；并自动感知 Claude Code 新产出文件一键打开/定位。
5. **零常驻控制中心与极速免重启直启**
   - 配套单实例防双开暖风控制中心（状态与双层内存监控、防泄露一键体检、输入法实时预览、安全升级）与零黑框 `quick_start.py` 一键直启；隧道已就绪且节点配置未变时免重启秒过，出口核验支持 `ipinfo.io` / `1.1.1.1` / `ipify` 多源自动兜底，关闭窗口即自动退出零常驻内存。

---

## 系统架构

```mermaid
flowchart LR
    subgraph WSL["WSL 2 隔离笼 (Ubuntu 24.04 · 纯 IPv4 · 全盘隔离)"]
        CD["官方 Claude Desktop<br/>(零魔改 · 标准只读无障碍)"]
        IME["fcitx5 + libcageencommit.so<br/>+ 零残影暖风候选窗"]
        COL["cage-a11y-collector<br/>(纯无头单线程 · systemd 看门狗)"]
        HUB["claude-cage-translator (127.0.0.1:18765)<br/>Hy-MT3-1.8B 双槽位 + 有序 SSE 中心"]
        CLIP["cage-clipboard-stage<br/>(X11 附件 / 安全路径暂存)"]
        CD -- "W3C ARIA (URI/posinset/prose)" --> COL
        COL -- "POST /reader/ingest" --> HUB
        IME -- "POST /translate (Slot 0)" --> HUB
        HUB -- "POST /clipboard/stage-files" --> CLIP
        CLIP -- "Ctrl+V" --> CD
    end

    subgraph WIN["Windows 11 宿主机 (零常驻)"]
        OVL["claude_host_ime_overlay.py<br/>原生 TSF 暖风输入条 (豆包/微软/语音 · 连聊瞬唤)"]
        RDR["claude_reader_win.py + reader.html<br/>原生 DWM 磁吸 + 微信截图直粘 + 2GB 拖放中转"]
        CTL["control_center.py / quick_start.py<br/>控制中心 & 零黑框直启"]
    end

    HUB -- "GET /reader/stream (SSE)" --> RDR
    OVL -- "POST /translate (Slot 0)" --> HUB
    RDR -- "POST /api/upload -> workspace/uploads" --> CLIP
```

---

## 环境要求

- **宿主机**：Windows 11（已启用 WSL 2 + WSLg）、Python 3.10+、Microsoft Edge（系统自带）
- **可选 GPU 加速**：NVIDIA 显卡（通过 WSL 2 原生 `/dev/dxg` 直通，8 GB 显存热态占用约 3 GB，也支持纯 CPU 模式）
- **笼内系统**：Ubuntu 24.04 LTS（WSL 2 独立实例 `claude-cage`）

---

## 快速开始

### 1. 准备配置文件
```powershell
Copy-Item config/node.example.json config/node.json
Copy-Item config/ime_prefs.example.json config/ime_prefs.json
# 可选：自定义个人中译英术语词表（热生效）
Copy-Item config/glossary.example.json config/glossary.json
```
按注释编辑 `config/node.json` 填入你自己的独享节点参数（`config/node.json` 已被 `.gitignore` 严格忽略）。

### 2. 初始化 WSL 2 隔离笼与双语组件
1. 将 Ubuntu 24.04 WSL rootfs 导入为 `claude-cage`（可参考 `scripts/cage_ops.ps1 -Action install-distro`），在笼内运行 `scripts/setup_inside_wsl.sh`。
2. 在笼内运行 `sudo bash scripts/install_bilingual_stack.sh`（或在 Windows 侧运行 `python scripts/sync_cage_services.py` 一键无感同步编译 C++ 输入法插件并注册全部用户服务）。
3. 自行从官方发布页获取 `llama.cpp` Linux 预编译二进制与 `tencent/Hy-MT3-1.8B-GGUF`（推荐 8-bit 近无损 `Hy-MT3-1.8B-Q8_0.gguf`，自动兼容 `Hy-MT3-1.8B-Q4_K_M.gguf`），放入笼内 `/opt/claude-cage/llama/` 与 `/opt/claude-cage/models/`。

### 3. 启动使用
- **打开控制中心**：`pythonw scripts/control_center.py`
- **零黑框一键直启 Claude + 伴读窗**：`pythonw scripts/quick_start.py`
- **单独唤出伴读窗**：`pythonw scripts/claude_reader_win.py`

---

## 自动化回归测试

项目内置 23 项纯离线契约回归测试（覆盖异步改标题、`/new` 跳转、第 50+ 条虚拟滚动、Markdown 内联与超链接/分割线还原、思考动画防吞段、极短回复 `No.`、并发不互杀、重复划译防闪卡、多源出口 IP 解析、中译英上下文消歧与五重物理守恒门控、CF_DIB 无损转 PNG 与伴读窗保留英文示范句、Windows 原生暖风输入条实时坐标跟随与中文连聊首键 0 吞字瞬唤安全边界、文件名防穿越）：

```powershell
# 运行全部纯离线单元测试（~1 秒，零副作用）
python tests/test_all.py

# 额外运行真机端到端验证（笼内服务、9 句防抢答、采集器自愈、DWM 磁吸）
python tests/test_all.py --live
```

发布前可运行隐私脱敏自检：
```powershell
python scripts/audit_privacy.py
```

---

## 免责声明与安全说明

- 本项目**不包含**任何代理节点、账号凭据、官方软件安装包或模型权重文件。
- 本项目**不修改**任何第三方官方客户端二进制或资源文件，不使用中间人 TLS 解密或注入调试脚本；所有翻译与伴读均在用户本机 100% 离线完成。
- 请在遵守所在地法律法规及目标服务条款的前提下使用本项目。

## License

[MIT License](LICENSE)
