"""Paper figures in the paper-figure design. `import paper` finds the DESIGN.md above this folder and
applies it to matplotlib; scripts then read `paper.colors` and call the helpers below.

design.py reads DESIGN.md; layout.py sizes the figure; palette.py keeps colors apart for color-blind
readers and in black and white; checks.py reports what reads badly; helpers.py holds helpers for drawing."""
import math
import re
from pathlib import Path

from . import design as _design
from .helpers import add_legend_rows
from .layout import finalize_figure
from .palette import contrast_ratio, make_part_colors, make_shades, shift_lightness

__all__ = ["finalize_figure", "contrast_ratio", "shift_lightness", "make_shades", "make_part_colors", "add_legend_rows", "width_inches", "save_pair", "style"]

# 指定した作業場の祖先にある別用途の DESIGN.md は適用しない。
_design.apply_design(Path(__file__).resolve().parent.parent / "DESIGN.md")


def width_inches(width_mm, *, dpi=None):
    """掲載幅をインチに換算する。画像では必要な画素数を切り上げる。"""
    width = width_mm / 25.4
    return width if dpi is None else math.ceil(width * dpi) / dpi


def save_pair(fig, stem, *, dpi=300):
    """同じ図から掲載幅の PDF と確認用の PNG を書き出し、実際の寸法を返す。"""
    from PIL import Image

    width = fig.get_figwidth()
    pdf, png = Path(f"{stem}.pdf"), Path(f"{stem}.png")
    fig.savefig(pdf, dpi=dpi, facecolor="white", transparent=False)
    # PNG を整数画素に切り上げても、次の出力や修正に影響させない。
    try:
        fig.set_figwidth(math.ceil(width * dpi) / dpi)
        fig.savefig(png, dpi=dpi, facecolor="white", transparent=False)
    finally:
        fig.set_figwidth(width)
    with Image.open(png) as image:
        size = image.size
        image.verify()
    # Matplotlib が今書いた単ページ PDF に限る。全書体の適合性は投稿先に合わせて確認する。
    raw = pdf.read_bytes()
    box = re.search(rb"/MediaBox\s*\[\s*0 0 ([\d.]+)", raw)
    return {"pdf_width_mm": round(float(box[1]) * 25.4 / 72, 3) if box else None,
            "pdf_has_fontfile2": b"/FontFile2" in raw, "png_pixels": size}


def __getattr__(name):
    # design values (colors, dashed_linewidth, highlight_markersize, ...) live in design.py
    return getattr(_design, name)

# 日本語の軸名も、欧文用の Inter と同じ図に出力できるようにする。
import matplotlib_fontja as _fontja
from matplotlib import rcParams as _params

_params["font.family"] = [_params["font.sans-serif"][0], "IPAexGothic"]


def style(name):
    """SciencePlots 2.2.2 の書式を掲載幅・文字サイズ・配色を保って適用する。軸を作る前に with で使う。"""
    from cycler import cycler
    from matplotlib import rc_context

    if name not in ("nature", "ieee"):
        raise ValueError("書式は 'nature' か 'ieee' を指定してください。")
    ieee = name == "ieee"
    settings = {
        "font.family": ["STIXGeneral" if ieee else "DejaVu Sans", "IPAexGothic"],
        "mathtext.fontset": "stix" if ieee else "dejavusans",
        "text.usetex": False, "savefig.bbox": None, "pdf.fonttype": 42,
        "axes.grid": False, "legend.frameon": False, "xtick.top": True, "ytick.right": True,
        "xtick.direction": "in", "ytick.direction": "in",
        "xtick.major.size": 3, "ytick.major.size": 3,
        "xtick.minor.size": 1.5, "ytick.minor.size": 1.5,
        "xtick.minor.visible": True, "ytick.minor.visible": True,
    }
    if ieee:
        cycle = _params["axes.prop_cycle"]
        lines = ("-", "--", ":", "-.")
        props = cycle.by_key()
        props["linestyle"] = [lines[i % len(lines)] for i in range(len(cycle))]
        settings["axes.prop_cycle"] = cycler(**props)
    return rc_context(settings)
