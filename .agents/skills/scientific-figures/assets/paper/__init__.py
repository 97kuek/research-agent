"""Paper figures in the paper-figure design. `import paper` finds the DESIGN.md above this folder and
applies it to matplotlib; scripts then read `paper.colors` and call the helpers below.

design.py reads DESIGN.md; layout.py sizes the figure; palette.py keeps colors apart for color-blind
readers and in black and white; checks.py reports what reads badly; helpers.py holds helpers for drawing."""
import math
from pathlib import Path

from . import design as _design
from .helpers import add_legend_rows
from .layout import finalize_figure
from .palette import contrast_ratio, make_part_colors, make_shades, shift_lightness

__all__ = ["finalize_figure", "contrast_ratio", "shift_lightness", "make_shades", "make_part_colors", "add_legend_rows", "width_inches"]

# 指定した作業場の祖先にある別用途の DESIGN.md は適用しない。
_design.apply_design(Path(__file__).resolve().parent.parent / "DESIGN.md")


def width_inches(width_mm, *, dpi=None):
    """掲載幅をインチに換算する。画像では必要な画素数を切り上げる。"""
    width = width_mm / 25.4
    return width if dpi is None else math.ceil(width * dpi) / dpi


def __getattr__(name):
    # design values (colors, dashed_linewidth, highlight_markersize, ...) live in design.py
    return getattr(_design, name)

# 日本語の軸名も、欧文用の Inter と同じ図に出力できるようにする。
import matplotlib_fontja as _fontja
from matplotlib import rcParams as _params

_params["font.family"] = [_params["font.sans-serif"][0], "IPAexGothic"]
