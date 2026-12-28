"""Markdown の報告を両 CLI で共通の、外部読み込みのない HTML にする。"""

import base64
from html import escape
from string import Template
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt

from .prompts import AGENTS_DIR

TEMPLATE = AGENTS_DIR / "skills/research-report/assets/report.html"


def image_names(report):
    """今回の添付のうち、本文または付録で参照したものだけを調べる。"""
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    return {unquote(child.attrGet("src")) for key in ("body", "appendix")
            for token in md.parse(report.get(key, "")) for child in token.children or ()
            if child.type == "image"}


def render(report, images=None):
    """画像は呼び出し側で確認した添付だけを参照する。本文からファイルを開かない。"""
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    images = images or {}
    seen = {}
    nav = []

    def image(tokens, index, options, env):
        token = tokens[index]
        name = unquote(token.attrGet("src"))
        label = escape(token.content or name)
        if name in seen:
            return f'<a href="#{seen[name]}">{label}</a>'
        data = images.get(name)
        if not data:
            return f'<span class="caption">図を埋め込めませんでした（{label}）</span>'
        src = base64.b64encode(data).decode("ascii")
        seen[name] = f"figure-{len(seen) + 1}"
        return (f'<span class="plate" id="{seen[name]}"><img src="data:image/png;base64,{src}" alt="{label}">'
                f'<span class="caption">{label}</span></span>')

    def markup(text, *, appendix=False):
        tokens = md.parse(text)
        for i, token in enumerate(tokens):
            if token.type == "heading_open":
                heading = tokens[i + 1]
                if not appendix and token.level == 0 and token.tag in ("h1", "h2"):
                    key = f"section-{len(nav) + 1}"
                    token.attrSet("id", key)
                    label = "".join(c.content for c in heading.children if c.type in ("text", "code_inline", "image"))
                    nav.append(f'<li><a href="#{key}">{escape(label)}</a></li>')
                    token.tag = tokens[i + 2].tag = "h2"
                else:
                    token.tag = tokens[i + 2].tag = "h3"
            for child in token.children or ():
                if child.type == "link_open":
                    url = child.attrGet("href")
                    if not url.startswith(("https://", "http://", "#")):
                        child.attrs.pop("href", None)
        return md.renderer.render(tokens, md.options, {})

    md.renderer.rules["image"] = image
    md.renderer.rules["table_open"] = lambda *_: '<div class="table"><table>'
    md.renderer.rules["table_close"] = lambda *_: '</table></div>'
    body = markup(report["body"])
    appendix, next_step = "", ""
    if extra := report.get("appendix"):
        appendix = f'<details><summary>補足資料</summary>{markup(extra, appendix=True)}</details>'
    if step := report.get("next_step"):
        next_step = f'<p class="next"><b>次の判断</b>{escape(step)}</p>'
    return Template(TEMPLATE.read_text()).substitute(
        title=escape(report["title"]), summary=escape(report["summary"]), next_step=next_step,
        toc='<b>目次</b><ol>' + ''.join(nav) + '</ol>' if nav else "", body=body, appendix=appendix,
    ).encode("utf-8")


def file_link(client, file):
    """Slack が返した同じファイルの非公開リンクだけを案内する。再送はしない。"""
    if not (identifier := file.get("id")):
        return
    url = file.get("permalink")
    if not url:
        response = client.files_info(file=identifier)
        if response.get("ok") is not True or response.get("file", {}).get("id") != identifier:
            return
        url = response["file"].get("permalink")
    if isinstance(url, str) and url and not any(c.isspace() or c in "<>[]()|@\\" for c in url):
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.netloc.endswith(".slack.com"):
            return url


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    from .figure_candidates import attachments

    parser = argparse.ArgumentParser(description="原稿と指定した PNG から研究報告書を作る。")
    parser.add_argument("draft", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("images", type=Path, nargs="*", help="同じフォルダにある図のパス")
    args = parser.parse_args()
    report = json.loads(args.draft.read_text(encoding="utf-8"))
    names = image_names(report)
    files = [path for path in args.images if path.name in names]
    images = attachments(files[0].parent, files) if files else {}
    if names != images.keys():
        parser.error("原稿が参照する PNG を確認できません。ファイル名、形式、枚数、容量を確認してください。")
    content = render(report, images)
    with args.output.open("xb") as output:
        output.write(content)
