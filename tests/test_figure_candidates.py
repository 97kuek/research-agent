"""実験が保存した図の受け渡しを、一時ディレクトリ内の合成画像だけで検証する。"""

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, PngImagePlugin

from src import figure_candidates as candidates


class FigureCandidatesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run = self.root / "run"
        self.figures = self.run / "figures"
        self.figures.mkdir(parents=True)
        self.image = Image.new("RGBA", (3, 2), (10, 80, 150, 40))

    def test_only_pixels_survive_metadata_stripping(self):
        info = PngImagePlugin.PngInfo()
        info.add_text("Author", "private-name")
        path = self.figures / "学習率 0.01.png"
        self.image.save(path, pnginfo=info, dpi=(300, 300), icc_profile=b"private-profile")
        result = candidates.collect(self.run)
        data = result["学習率 0.01"]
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
            self.assertEqual(candidates.collect(self.run), {"plot": original})

    def test_file_bytes_pixels_and_long_edge_are_bounded(self):
        self.image.save(self.figures / "ordinary.png")
        Image.new("L", (8193, 1)).save(self.figures / "ultrawide.png")
        self.assertEqual(list(candidates.collect(self.run)), ["ordinary"])
        with patch.object(candidates, "MAX_PIXELS", 5):
            self.assertFalse(candidates.collect(self.run))
        with patch.object(candidates, "MAX_BYTES", 10), patch.object(Image, "open") as opened:
            self.assertFalse(candidates.collect(self.run))
            opened.assert_not_called()
