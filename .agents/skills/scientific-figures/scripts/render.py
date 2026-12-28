"""測定値を原稿の掲載寸法で描き、同じ図を PNG または PDF で出力する。"""

import argparse
import json
import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets"))
import paper
import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator

COLORS = paper.series_colors
SHAPES = ("o", "s", "^", "D", "v")
LINES = ("-", "--", "-.", ":", (0, (6, 2, 1, 2)))
DPI = 300


def draw(data, target, width_mm, font_pt):
    if not (45 <= width_mm <= 250 and 6 <= font_pt <= 16):
        raise ValueError("掲載幅と文字サイズを確認してください。")
    if target.suffix not in {".png", ".pdf"}:
        raise ValueError("出力は PNG または PDF を指定してください。")
    series = data["series"]
    kind = data["kind"]
    unit = series[0]["unit"]
    names = [s["name"] for s in series]
    values = [s["values"] for s in series]
    n = len(values[0])
    if (not n or not 1 <= len(series) <= len(SHAPES)
            or any(s["unit"] != unit or len(s["values"]) != n for s in series)):
        raise ValueError("測定値の個数と単位を確認してください。")
    width = paper.width_inches(width_mm, dpi=DPI if target.suffix == ".png" else None)
    size = font_pt
    height = max(width * 0.60, size * (15 + len(series)) / 72)
    plt.rcParams.update({"font.size": size, "legend.fontsize": size, "axes.labelsize": size,
                         "xtick.labelsize": size, "ytick.labelsize": size,
                         "text.parse_math": False, "axes.formatter.useoffset": False,
                         "lines.linewidth": size * 0.15, "lines.markersize": size * 0.5})
    warnings.filterwarnings("error", message=".*(?:Glyph .* missing|constrained_layout not applied).*")
    fig, ax = plt.subplots(figsize=(width, height), dpi=DPI, layout="constrained")
    fig.get_layout_engine().set(w_pad=0.04, h_pad=0.04)
    unit_text = f" ({unit})" if unit != "1" else ""
    if kind == "histogram" and len(series) == 1 and n >= 2:
        ax.hist(values[0], bins="sturges", color=COLORS[0], edgecolor="white", linewidth=0.6)
        ax.set_xlabel(names[0] + unit_text)
        ax.set_ylabel("Count")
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
        ax.set_xlabel("Value" + unit_text)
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
        ax.set_xlabel("Observation order")
        if len(series) > 1:
            ax.legend(handles=ax.lines, labels=names, loc="lower left", bbox_to_anchor=(0, 1.01), borderaxespad=0,
                      ncols=min(2, len(series)), columnspacing=1.1)
            ax.set_ylabel("Value" + unit_text)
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
    fig.savefig(target, dpi=DPI, facecolor="white")
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--width-mm", type=float, default=85)
    parser.add_argument("--font-pt", type=float, default=8)
    args = parser.parse_args()
    draw(json.loads(args.source.read_text(encoding="utf-8")), args.target, args.width_mm, args.font_pt)
