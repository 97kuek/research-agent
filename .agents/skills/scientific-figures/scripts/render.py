"""同じ図の測定値を、スレッド用 PNG と原稿の掲載幅に合わせた PDF に描き分ける。"""

import argparse
import json
import warnings
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib_fontja  # noqa: F401  日本語フォントを登録する
from matplotlib.ticker import MaxNLocator

STYLE = Path(__file__).resolve().parents[1] / "assets/paper.mplstyle"
COLORS = ("#146486", "#bf5523", "#167451", "#7155a5", "#915171")
SHAPES = ("o", "s", "^", "D", "v")
LINES = ("-", "--", "-.", ":", (0, (6, 2, 1, 2)))


def draw(data, target, width_mm=None, font_pt=None):
    paper = target.suffix == ".pdf"
    if paper and not (width_mm and 45 <= width_mm <= 250 and font_pt and 6 <= font_pt <= 16):
        raise ValueError("論文用には掲載幅と文字サイズを指定してください。")
    if not paper and target.suffix != ".png":
        raise ValueError("出力は PNG または PDF を指定してください。")
    series = data["series"]
    kind = data["kind"]
    unit = series[0]["unit"]
    names = [s["name"] for s in series]
    values = [s["values"] for s in series]
    n = len(values[0])
    if (not n or not 1 <= len(series) <= len(COLORS)
            or any(s["unit"] != unit or len(s["values"]) != n for s in series)):
        raise ValueError("測定値の個数と単位を確認してください。")
    width = width_mm / 25.4 if paper else 7.2
    size = font_pt if paper else 13
    height = max(width * 0.60, size * (15 + len(series)) / 72)
    plt.style.use(STYLE)
    plt.rcParams.update({"font.size": size, "legend.fontsize": size, "axes.labelsize": size,
                         "lines.linewidth": size * 0.15, "lines.markersize": size * 0.5})
    warnings.filterwarnings("error", message=".*(?:Glyph .* missing|constrained_layout not applied).*")
    fig, ax = plt.subplots(figsize=(width, height), layout="constrained")
    unit_text = f" ({unit})" if unit != "1" else ""
    if kind == "histogram" and len(series) == 1 and n >= 2:
        ax.hist(values[0], bins="sturges", color=COLORS[0], edgecolor="white", linewidth=0.6)
        ax.set_xlabel(names[0] + unit_text)
        ax.set_ylabel("Count" if paper else "件数")
        ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    elif n == 1 and kind in {"dot", "bar"}:
        y = range(len(names))
        x = [v[0] for v in values]
        ax.grid(False)
        ax.xaxis.grid(True)
        if kind == "bar":
            ax.barh(y, x, height=0.52, color=COLORS[0])
        else:
            ax.plot(x, y, marker="o", linestyle="none", markersize=size * 0.85, color=COLORS[0])
        ax.set_yticks(y, names)
        ax.set_ylim(len(names) - 0.5, -0.5)
        ax.set_xlabel(("Value" if paper else "測定値") + unit_text)
        ax.margins(x=0.15)
    elif n > 1 and kind in {"line", "dot"}:
        for i, ys in enumerate(values):
            # paper-figure のマーカー規則。各観測点を残し、密な折れ線では線種で区別する。
            marker = SHAPES[i] if kind == "dot" or n <= 30 else None
            ax.plot(range(1, n + 1), ys, color=COLORS[i], marker=marker,
                    linestyle=LINES[i] if kind == "line" else "none",
                    markeredgewidth=0.5, markeredgecolor="white")
        ax.xaxis.set_major_locator(MaxNLocator(nbins=7, integer=True, min_n_ticks=2))
        ax.set_xlim(1 - (n - 1) * 0.03, n + (n - 1) * 0.03)
        ax.set_xlabel("Observation order" if paper else "記録順")
        if len(series) > 1:
            ax.legend(handles=ax.lines, labels=names, loc="lower left", bbox_to_anchor=(0, 1.01), borderaxespad=0,
                      ncols=min(2, len(series)), columnspacing=1.1)
            ax.set_ylabel(("Value" if paper else "測定値") + unit_text)
        else:
            ax.set_ylabel(names[0] + unit_text)
        ax.margins(y=0.12)
    else:
        raise ValueError("図の種類と測定回数が一致しません。")
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    for labels in [ax.get_xticklabels(), ax.get_yticklabels()]:
        boxes = [label.get_window_extent(renderer) for label in labels if label.get_visible()]
        if any(a.overlaps(b) for a, b in zip(boxes, boxes[1:])):
            raise ValueError("目盛りが重なっています。")
    bounds = ax.get_tightbbox(renderer)
    if not fig.bbox.contains(*bounds.min) or not fig.bbox.contains(*bounds.max):
        raise ValueError("図の外にはみ出すラベルがあります。")
    fig.savefig(target, dpi=300 if paper else 170, facecolor="white")
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--width-mm", type=float)
    parser.add_argument("--font-pt", type=float)
    args = parser.parse_args()
    draw(json.loads(args.source.read_text(encoding="utf-8")), args.target, args.width_mm, args.font_pt)
