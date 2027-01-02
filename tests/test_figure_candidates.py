"""実験が保存した図の受け渡しを、一時ディレクトリ内の合成画像だけで検証する。"""

import hashlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, PngImagePlugin

from src import figure_candidates as candidates, figures


class FigureCandidatesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run = self.root / "run"
        self.figures = self.run / "figures"
        self.figures.mkdir(parents=True)
        self.image = Image.new("RGBA", (3, 2), (10, 80, 150, 40))

    def test_paper_styles_keep_japanese_labels_print_width_and_series_colors(self):
        # 同梱フォントと描画設定を他のテストから分ける。
        script = """
import sys
import warnings
from contextlib import nullcontext
sys.path.insert(0, sys.argv[1])
import paper
from matplotlib import rcParams
from matplotlib.figure import Figure

warnings.filterwarnings("error", message="Glyph .*missing.*")
width = paper.width_inches(85)
initial = rcParams.copy()
for style in (None, "nature", "ieee"):
    with paper.style(style) if style else nullcontext():
        fig = Figure(figsize=(width, 2))
        ax = fig.subplots()
        ax.set_xlabel("検索件数")
        lines = [ax.plot(data)[0] for data in ([1, 2], [3, 4])]
        assert [line.get_color() for line in lines] == paper.series_colors[:2]
        if style == "ieee":
            assert lines[0].get_linestyle() != lines[1].get_linestyle()
        info = paper.save_pair(fig, "figure")
        assert fig.get_figwidth() == width
        assert info["pdf_width_mm"] == 85 and info["pdf_has_fontfile2"]
        assert info["png_pixels"] == (1004, 600)
    for key in ("axes.prop_cycle", "font.family", "xtick.direction"):
        assert rcParams[key] == initial[key]
"""
        subprocess.run([sys.executable, "-I", "-c", script, figures.SKILL / "assets"],
                       cwd=self.root, check=True, env={**os.environ, "MPLCONFIGDIR": str(self.root)})

    def test_only_pixels_survive_metadata_stripping(self):
        info = PngImagePlugin.PngInfo()
        info.add_text("Author", "private-name")
        path = self.figures / "学習率 0.01.png"
        self.image.save(path, pnginfo=info, dpi=(300, 300), icc_profile=b"private-profile")
        result = candidates.collect(self.run)
        data = result[path.name]
        self.assertNotIn(b"private", data)
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.tobytes(), self.image.tobytes())
        self.assertIn(b"private-name", path.read_bytes())

    def test_unsafe_names_and_nested_or_linked_files_are_not_read(self):
        for name in (".hidden", "<@U1>"):
            self.image.save(self.figures / (name + ".png"))
        child = self.figures / "nested"
        child.mkdir()
        source = child / "source.png"
        self.image.save(source)
        (self.figures / "hard.png").hardlink_to(source)
        (self.figures / "link.png").symlink_to(source)
        os.mkfifo(self.figures / "pipe.png")
        with patch.object(Image, "open") as opened:
            self.assertEqual(candidates.collect(self.run), {})
            opened.assert_not_called()

    def test_directory_swap_after_listing_does_not_redirect_reads(self):
        self.image.save(self.figures / "plot.png")
        original = (self.figures / "plot.png").read_bytes()
        scan = os.scandir

        def swap(directory):
            entries = scan(directory)
            self.run.rename(self.root / "original")
            self.figures.mkdir(parents=True)
            Image.new("RGB", (16, 16)).save(self.figures / "plot.png")
            return entries

        with patch.object(os, "scandir", side_effect=swap):
            self.assertEqual(candidates.collect(self.run), {"plot.png": original})

    def test_delivery_rechecks_only_the_selected_file_even_after_candidates_change(self):
        for name in ("a.png", "b.png", "c.png", "d.PNG"):
            self.image.save(self.figures / name)
        with patch.object(candidates, "_png", wraps=candidates._png) as read:
            png = candidates.collect(self.run)["d.PNG"]
            self.image.save(self.figures / "0.png")
            spec = {"name": "d", "filename": "d.PNG", "digest": hashlib.sha256(png).hexdigest()}
            self.assertEqual(figures.reviewed_png(self.run, spec), png)
            self.assertEqual(read.call_count, 5)
        self.assertEqual(figures.reviewed_png(self.run, {"name": "d", "digest": spec["digest"]}), png)
        Image.new("RGB", (2, 2)).save(self.figures / "d.PNG")
        with self.assertRaises(ValueError):
            figures.reviewed_png(self.run, spec)
        with self.assertRaises(ValueError):
            figures.reviewed_png(self.run, dict(spec, name="../d", filename="../d.PNG"))

    def test_file_bytes_pixels_and_long_edge_are_bounded(self):
        self.image.save(self.figures / "ordinary.png")
        Image.new("L", (8193, 1)).save(self.figures / "ultrawide.png")
        self.assertEqual(list(candidates.collect(self.run)), ["ordinary.png"])
        with patch.object(candidates, "MAX_PIXELS", 5):
            self.assertFalse(candidates.collect(self.run))
        with patch.object(candidates, "MAX_BYTES", 10), patch.object(Image, "open") as opened:
            self.assertFalse(candidates.collect(self.run))
            opened.assert_not_called()
