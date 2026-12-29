<div align="center">

# Claude Warm Bridge

**A Lightweight, 100% Offline Bilingual Sidecar & Sandboxed WSL 2 Workspace for Official Claude Desktop (Windows 11)**

[简体中文](README.md) · **English** · [Releases](https://github.com/pp1372923652-ai/claude-warm-bridge/releases)

[![License: MIT](https://img.shields.io/badge/License-MIT-D97757.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%2011%20%2B%20WSL%202-2B8258.svg)](#requirements)
[![Offline](https://img.shields.io/badge/Translation-100%25%20Offline-4A6FA5.svg)](#key-features)
[![Zero Patch](https://img.shields.io/badge/Claude%20Desktop-Zero%20Client%20Patching-1F1E1D.svg)](#disclaimer--security)

Run the **official, unmodified Linux Claude Desktop (Chat + Claude Code)** inside an isolated WSL 2 sandbox on Windows 11 — with native **"Type Chinese → Press Enter for Idiomatic American English"** input, real-time side-by-side offline translation, native Win32 DWM window snapping, and drag-and-drop file bridging up to 2 GB.

</div>

---

## Why Claude Warm Bridge?

| Pain Point | How Claude Warm Bridge Solves It |
| :--- | :--- |
| **Wanting full disk isolation** while using Claude Desktop / Claude Code | Runs in an isolated Ubuntu 24.04 WSL 2 cage (`automount=false`, `interop=false`) where only a dedicated `workspace/` folder is visible — your `C:/D:/E:` drives stay completely invisible. |
| **Thinking in Chinese, prompting in natural English** without copy-pasting or weak Linux IME typo correction | **Seamless Windows-native floating composer** (`claude_host_ime_overlay.py`) with full TSF support for **any Windows IME** (Doubao, Microsoft Pinyin, WeType, Sogou, `Win+H` voice), **zero-drop first-key auto-wake** for continuous Chinese chatting (no repeated `Ctrl+Space` needed), pixel-accurate input-box tracking, and ~60–150 ms offline EN commit (plus native C++ `fcitx5` fallback). |
| **Reading long English replies smoothly** without API fees or client hacks | 100% offline local translation (`llama.cpp` + `Hy-MT3-1.8B`) paired with a headless read-only W3C ARIA collector and a native Windows 11 DWM-snapped companion reader. |
| **WSLg cannot paste WeChat screenshots or drag Windows files into Linux GUI windows** | Press `Alt+A` in WeChat or take any Windows screenshot, switch to Claude, and hit `Ctrl+V` directly (auto-bridged to X11 clipboard); or drag any image, PDF, code file, or `.mp4` video (up to 2 GB) onto the reader. |

---

## Visual Preview (Auto-Syncs with Claude Dark / Light Mode)

| Dark Mode (Warm Charcoal Editorial) | Light Mode (Warm Paper Editorial) |
| :---: | :---: |
| ![Reader Dark](docs/images/reader-dark.png) | ![Reader Light](docs/images/reader-light.png) |

---

## Key Features

1. **Seamless Windows-Native Floating Composer (Full TSF IME + Continuous Chinese Auto-Wake)**
   - Bridges the WSLg IME gap using `OleInitialize` + `RICHEDIT50W` (`SES_USECTF`) + hidden tool-owner window so modern pure-TSF neural IMEs (**Doubao, Microsoft Pinyin, WeType, Sogou, `Win+H` voice**) work at full fidelity right above Claude's real input box, while silently locking the guest `fcitx5` in English mode to avoid conflicts.
   - **Zero-drop first-key auto-wake & pixel-accurate tracking**: tracks Claude's live input-box coordinates via read-only ARIA (`/reader/input-box` — centered on New Chat, anchored at bottom in active chats, draggable with remembered offset & double-click reset). Stays in **Continuous Chinese Mode** by default: after sending a message, just start typing lowercase pinyin `a–z` inside Claude and a zero-blocking `WH_KEYBOARD_LL` gate pops up the bar and replays initial keystrokes in exact order with 0 dropped letters. Press `Ctrl+Space` anytime to switch to raw English passthrough; 0 interference with all other Windows apps or shortcuts (`Ctrl+C/V`, `Alt+A`, `Win+Space`).
   - **One-Enter send & WSLg crash-proofing**: includes a persistent **`Send on Enter` / `Fill on Enter`** pill (`Ctrl+Enter` always sends, `Shift+Enter` sends raw Chinese, `Tab` previews English on demand, `↑` recalls last message, `Ctrl+V` relays WeChat screenshots). Uses single-source Windows clipboard text sync plus `fcitx5 --disable=wayland,waylandim,clipboard` to completely eliminate upstream WSLg `weston` `SIGABRT` selection-race crashes. Also keeps the native C++ `fcitx5` addon (`libcageencommit.so`) + zero-ghosting GTK3/Cairo candidate panel as a Linux-native fallback.
2. **100% Offline Local Bidirectional Translation (`Hy-MT3-1.8B-Q8_0` 5-Layer Tuning + GPU/CPU)**
   - Powered by `llama.cpp` + near-lossless 8-bit **`Hy-MT3-1.8B-Q8_0`** (with automatic `Q4_K_M` fallback & lossless `f16` KV cache, ~3.5 GB VRAM hot on an 8 GB RTX GPU, or pure CPU mode).
   - **Dual-slot isolated KV cache** (Slot 0 for ZH→EN, Slot 1 for EN→ZH — never evicting each other) + HTTP Keep-Alive pooling + automatic VRAM unload after 5 min idle or when Claude exits.
   - Aligned with official `Hy-MT3` `ZH ⇄ XX` instruction distribution and enhanced with **recent 1–2 turn conversational context**, **context-aware idiomatic glossary injection** (with hot-reloading `config/glossary.json`), **unpunctuated colloquial segmentation**, **0 ms faithfulness guardrails** (code/numbers/entities/negation polarity + back-translation self-correction), and **short-reply disambiguation** (e.g. `对` → `Yeah.`, `错` → `Nope, not quite.`).
3. **Deterministic Headless Collector + Native Windows 11 Snapped Reader**
   - **Zero client modification, zero MITM HTTPS decryption, zero remote debugging ports**: reads only standard Linux W3C WAI-ARIA accessibility semantics (`URI + feed + posinset + prose + HTML tags`) in a single-threaded headless daemon (~17 MB RAM) guarded by `systemd WatchdogSec=12s`.
   - **Native Win32 DWM magnetic docking**: compensates for Windows 11 invisible shadow frames, links Z-order elevation with Claude without stealing focus, **seamlessly syncs Win11 native titlebar colors in both Dark and Light modes**, **preserves Claude's bold-quoted English example sentences & discussed terms intact**, renders Markdown links/strikethrough/rules/code blocks, provides **4 persistent font-size presets (`Aa` or `Ctrl + / - / 0`)**, supports repeated `Ctrl+C` selection translation exclusively inside Claude (blocking all other Windows apps' clipboards), full-text search (`Ctrl+F`), and undoable clear.
4. **Direct WeChat/System Screenshot `Ctrl+V` + 2 GB Safe Drag-and-Drop & Output Watcher**
   - **Zero-dependency Win32 clipboard image bridge**: reads WeChat `Alt+A` (`image/png`) and standard Windows `CF_DIB / CF_DIBV5` screenshots losslessly, auto-staging them into the cage X11 clipboard as soon as you switch back to Claude so `Ctrl+V` just works.
   - Streams files up to **2 GB** into `workspace/uploads/` (auto-cleaned after 7 days), staging attachments for Chat or Linux paths for Claude Code, and watches `workspace/` for newly generated artifacts with one-click **Open / Reveal in Explorer**.
5. **Zero-Resident Control Center & Fast Zero-Console Launcher**
   - Single-instance Control Center (dual-layer memory monitor, 6-point isolation health check, live IME preview, safe official apt upgrades) and zero-console `quick_start.py` with fast-path tunnel reuse and multi-source IPv4 verification (`ipinfo.io` / `1.1.1.1` / `ipify`). Closing the window leaves **0 resident background processes**.

---

## Architecture

```mermaid
flowchart LR
    subgraph WSL["WSL 2 Isolated Cage (Ubuntu 24.04 · IPv4 Only · Full Disk Isolation)"]
        CD["Official Claude Desktop<br/>(Unmodified · Read-Only W3C ARIA)"]
        IME["fcitx5 + libcageencommit.so<br/>+ Zero-Ghost Warm Candidate Panel"]
        COL["cage-a11y-collector<br/>(Headless Single-Thread · systemd Watchdog)"]
        HUB["claude-cage-translator (127.0.0.1:18765)<br/>Hy-MT3-1.8B Dual-Slot + Ordered SSE Hub"]
        CLIP["cage-clipboard-stage<br/>(X11 Attachment / Safe Path Stager)"]
        CD -- "W3C ARIA (URI/posinset/prose)" --> COL
        COL -- "POST /reader/ingest" --> HUB
        IME -- "POST /translate (Slot 0)" --> HUB
        HUB -- "POST /clipboard/stage-files" --> CLIP
        CLIP -- "Ctrl+V" --> CD
    end

    subgraph WIN["Windows 11 Host (Zero Resident)"]
        OVL["claude_host_ime_overlay.py<br/>Native TSF Composer (Any Win IME · Auto-Wake)"]
        RDR["claude_reader_win.py + reader.html<br/>Native DWM Snap + WeChat Paste + 2GB Drag-and-Drop"]
        CTL["control_center.py / quick_start.py<br/>Single-Instance Control Center & Fast Launcher"]
    end

    HUB -- "GET /reader/stream (SSE)" --> RDR
    OVL -- "POST /translate (Slot 0)" --> HUB
    RDR -- "POST /api/upload -> workspace/uploads" --> CLIP
```

---

## Requirements

- **Host**: Windows 11 (with WSL 2 + WSLg enabled), Python 3.10+, Microsoft Edge (pre-installed on Windows)
- **Optional GPU Acceleration**: NVIDIA GPU via native WSL 2 `/dev/dxg` passthrough (~3 GB VRAM when active; CPU mode also supported)
- **Guest Distro**: Ubuntu 24.04 LTS imported as an isolated WSL 2 instance (`claude-cage`)

---

## Quick Start

### 1. Prepare Local Configs
```powershell
Copy-Item config/node.example.json config/node.json
Copy-Item config/ime_prefs.example.json config/ime_prefs.json
# Optional: custom hot-reloading ZH->EN glossary
Copy-Item config/glossary.example.json config/glossary.json
```
Fill in your own network node parameters in `config/node.json` (`config/node.json` is strictly git-ignored).

### 2. Provision the WSL 2 Cage & Bilingual Stack
1. Import Ubuntu 24.04 WSL rootfs as `claude-cage` (see `scripts/cage_ops.ps1 -Action install-distro`) and run `scripts/setup_inside_wsl.sh` inside the distro.
2. Deploy the C++ IME module and headless services via `python scripts/sync_cage_services.py` from Windows (or `sudo bash scripts/install_bilingual_stack.sh` inside WSL).
3. Download the official `llama.cpp` Linux release binary and `tencent/Hy-MT3-1.8B-GGUF` (recommended near-lossless 8-bit `Hy-MT3-1.8B-Q8_0.gguf`, with automatic `Hy-MT3-1.8B-Q4_K_M.gguf` fallback), placing them into `/opt/claude-cage/llama/` and `/opt/claude-cage/models/`.

### 3. Launch
- **Control Center**: `pythonw scripts/control_center.py`
- **One-Click Fast Launch (Claude + Companion Reader)**: `pythonw scripts/quick_start.py`
- **Companion Reader Standalone**: `pythonw scripts/claude_reader_win.py`

---

## Automated Regression Tests

Includes **23 offline contract tests** (~1 second, zero side effects) covering Electron shell filtering, async title renaming, `/new → /chat/<uuid>` transitions, virtualized list scrolling, Markdown links/strikethrough/hr/code fidelity, thinking-spinner suppression, repeated `Ctrl+C` selection translation without URL flash, multi-source exit IP parsing, conversational ZH→EN context & faithfulness guardrails, lossless CF_DIB-to-PNG conversion, English teaching quote preservation, Windows-native composer live tracking & zero-drop first-key auto-wake boundaries, filename sanitization, and workspace output detection:

```powershell
# Run all 23 offline unit & contract tests
python tests/test_all.py

# Run live end-to-end verification against an active cage
python tests/test_all.py --live

# Run zero-privacy-leak audit before publishing changes
python scripts/audit_privacy.py
```

---

## Disclaimer & Security

- This repository contains **no** proxy nodes, credentials, third-party installers, or model weights.
- This project **never modifies** any official client binaries or resources, performs **no** TLS MITM interception, and opens **no** remote debugging ports; all translation and companion features run **100% locally offline**.
- Please use this software in compliance with local laws and applicable terms of service.

## License

[MIT License](LICENSE)
