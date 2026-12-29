#!/usr/bin/env python3
"""写入 Claude 暖风输入法精简配置（零废弃贴图生成，毫秒级完成）。"""

import argparse
import pathlib
import subprocess

PINYIN_CONF = """ShuangpinProfile=Ziranma
ShowShuangpinMode=False
PageSize=5
SpellEnabled=True
EmojiEnabled=True
ChaiziEnabled=True
ExtBEnabled=True
CloudPinyinEnabled=False
PreeditMode="Composing pinyin"
PreeditCursorPositionAtBeginning=False
PinyinInPreedit=True
Prediction=False
PredictionSize=5
SwitchInputMethodBehavior="Commit current preedit"
SecondCandidate=
ThirdCandidate=
UseKeypadAsSelection=False
BackSpaceToUnselect=True
Number of sentence=2
LongWordLengthLimit=4
QuickPhraseKey=semicolon
VAsQuickphrase=True
FirstRun=False

[ForgetWord]
0=Control+7

[PrevPage]
0=minus
1=Up
2=Page_Up
3=bracketleft

[NextPage]
0=equal
1=Down
2=Page_Down
3=bracketright

[PrevCandidate]
0=Shift+Tab

[NextCandidate]
0=Tab

[QuickPhrase trigger]
0=www.
1=ftp.
2=http:
3=mail.
4=https:
5=mailto:

[Fuzzy]
VE_UE=True
V_U=True
NG_GN=True
Inner=True
InnerShort=True
PartialFinal=True
PartialSp=False
"""

PUNCTUATION_CONF = """HalfWidthPuncAfterLetterOrNumber=True
TypePairedPunctuationsTogether=False
Enabled=True

[Hotkey]
0=Control+period
"""


def write_user_configs(home: pathlib.Path, theme: str = "auto", font_size: str = "10.5", hotkey: str = "Alt+space") -> None:
    conf_dir = home / ".config" / "fcitx5"
    addon_dir = conf_dir / "conf"
    addon_dir.mkdir(parents=True, exist_ok=True)

    # 暖风候选窗（claude-ime-panel）直接读取 Theme 与 Font 并实时热重载
    classicui = (
        "Vertical Candidate List=False\n"
        "WheelForPaging=True\n"
        f'Font="Noto Sans CJK SC {font_size}"\n'
        f"Theme={theme}\n"
        "DarkTheme=claude-dark\n"
        "UseDarkTheme=False\n"
        "PerScreenDPI=True\n"
    )
    (addon_dir / "classicui.conf").write_text(classicui, encoding="utf-8")
    (addon_dir / "pinyin.conf").write_text(PINYIN_CONF, encoding="utf-8")
    (addon_dir / "punctuation.conf").write_text(PUNCTUATION_CONF, encoding="utf-8")

    hotkeys = [hotkey] + [k for k in ("Alt+space", "Control+semicolon", "Control+space") if k != hotkey]
    triggers = "\n".join(f"{i}={k}" for i, k in enumerate(hotkeys))
    main_cfg = (
        "[Hotkey]\nEnumerateWithTriggerKeys=True\nEnumerateSkipFirst=False\nModifierOnlyKeyTimeout=250\n\n"
        f"[Hotkey/TriggerKeys]\n{triggers}\n\n"
        "[Behavior]\nActiveByDefault=False\nresetStateWhenFocusIn=No\nShareInputState=Program\n"
        "PreeditEnabledByDefault=True\nShowInputMethodInformation=True\n"
        "showInputMethodInformationWhenFocusIn=False\nCompactInputMethodInformation=True\n"
        "ShowFirstInputMethodInformation=False\nDefaultPageSize=5\nOverrideXkbOption=False\nPreloadWeight=100\n"
    )
    (conf_dir / "config").write_text(main_cfg, encoding="utf-8")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--theme", choices=["auto", "claude-light", "claude-dark"], default="auto")
    p.add_argument("--font-size", default="10.5")
    p.add_argument("--hotkey", default="Alt+space")
    p.add_argument("--home", default="/home/claude")
    p.add_argument("--reload", action="store_true")
    a = p.parse_args()
    write_user_configs(pathlib.Path(a.home), a.theme, a.font_size, a.hotkey)
    print(f"[OK] Claude 暖风输入法配置已更新: theme={a.theme}, font={a.font_size}, hotkey={a.hotkey}")
    if a.reload:
        subprocess.run(["pkill", "-u", "claude", "-x", "fcitx5"], check=False)


if __name__ == "__main__":
    main()
