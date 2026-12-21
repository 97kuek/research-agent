"""Slack に添付する HTML をオフラインで読めるようにする。"""

from base64 import b64encode
from html import escape
from pathlib import Path

FONTS = Path(__file__).with_name("fonts")


def faces(*weights: int) -> str:
    # 研究資料を開いたときに外部への通信が発生しないようにする。
    rules = []
    for weight in weights:
        data = b64encode((FONTS / f"noto-sans-jp-{weight}.woff2").read_bytes()).decode("ascii")
        rules.append(f'@font-face{{font-family:"Noto Sans JP";font-weight:{weight};src:url(data:font/woff2;base64,{data}) format("woff2")}}')
    return "".join(rules)


def license_html() -> str:
    return f'<template id="font-license"><pre lang="en">{escape((FONTS / "OFL.txt").read_text(encoding="utf-8"))}</pre></template>'
