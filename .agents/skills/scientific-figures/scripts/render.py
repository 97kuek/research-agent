"""隔離した作図プロセス。実験の測定値と作図コードを読み、図を一つ返す。"""

import contextlib
import json
import resource
import sys
import warnings


def main():
    for limit, maximum in (
        (resource.RLIMIT_CPU, 12), (resource.RLIMIT_AS, 1024**3),
        (resource.RLIMIT_FSIZE, 12 * 1024**2), (resource.RLIMIT_NPROC, 0), (resource.RLIMIT_CORE, 0),
    ):
        resource.setrlimit(limit, (maximum, maximum))
    sys.path[:0] = ["/packages", "/assets"]
    import paper
    import matplotlib.pyplot as plt
    import numpy as np

    data = json.load(sys.stdin)
    png = data["format"] == "png"
    width = paper.width_inches(data["width_mm"], dpi=300 if png else None)
    size = data["font_pt"]
    plt.rcParams.update({"font.size": size, "legend.fontsize": size, "axes.labelsize": size,
                         "axes.titlesize": size, "xtick.labelsize": size, "ytick.labelsize": size,
                         "text.parse_math": False, "axes.formatter.useoffset": False})
    warnings.filterwarnings("error", message=".*Glyph .* missing.*")
    fig = plt.figure(figsize=(width, width * 0.7), layout="constrained")
    fig.get_layout_engine().set(w_pad=0.04, h_pad=0.04)
    scope = dict(metrics=data["metrics"], fig=fig, plt=plt, np=np, paper=paper,
                 width_mm=data["width_mm"], font_pt=size)
    with contextlib.redirect_stdout(sys.stderr):
        exec(compile(data["code"], "<figure>", "exec"), scope)
        fig = scope["fig"]
        if not fig.axes and not fig.texts and not fig.images:
            raise ValueError("fig に図を描いてください。")
        fig.set_figwidth(width)
        fig.savefig(sys.__stdout__.buffer, format=data["format"], dpi=300, facecolor="white")


if __name__ == "__main__":
    main()
