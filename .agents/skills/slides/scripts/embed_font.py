"""Slide Craft と同じ Noto Sans JP と OFL を単体の HTML に埋め込む。"""

import argparse
import base64
from pathlib import Path
import re
import tarfile

ARCHIVE = Path(__file__).resolve().parents[1] / "assets" / "noto-sans-jp-5.3.0.tgz"


def font_css():
    with tarfile.open(ARCHIVE, "r:gz") as package:
        def read(name):
            return package.extractfile("package/" + name).read()

        def inline(match):
            data = base64.b64encode(read("files/" + match[1])).decode("ascii")
            return f"url(data:font/woff2;base64,{data})"

        css = read("index.css").decode().replace("'Noto Sans JP Variable'", "'Noto Sans JP'")
        css = re.sub(r"url\(\./files/([a-z0-9-]+\.woff2)\)", inline, css)
        return "/*\n" + read("LICENSE").decode() + "\n*/\n" + css


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    html = args.source.read_text(encoding="utf-8")
    if "</head>" not in html or '@font-face' in html:
        parser.error("雛形から作ったフォント埋め込み前の HTML を指定してください。")
    style = f'<style id="slide-fonts">\n{font_css()}\n</style>\n'
    with args.output.open("x", encoding="utf-8") as out:
        out.write(html.replace("</head>", style + "</head>", 1))


if __name__ == "__main__":
    main()
