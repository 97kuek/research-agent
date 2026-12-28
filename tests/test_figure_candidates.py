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
        self.assertEqual(list(result), ["学習率 0.01"])
        data = result["学習率 0.01"]
        self.assertNotIn(b"private", data)
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.tobytes(), self.image.tobytes())
            self.assertFalse(image.info)
        self.assertIn(b"private-name", path.read_bytes())

    def test_palette_transparency_is_preserved(self):
        image = Image.new("P", (2, 1))
        image.putpalette([255, 0, 0, 0, 0, 255])
        image.putpixel((1, 0), 1)
        image.save(self.figures / "palette.png", transparency=0)
        data = candidates.collect(self.run)["palette"]
        with Image.open(io.BytesIO(data)) as decoded:
            self.assertEqual(decoded.getpixel((0, 0)), (255, 0, 0, 0))
            self.assertEqual(decoded.getpixel((1, 0)), (0, 0, 255, 255))

    def test_malformed_animated_and_disguised_images_are_skipped_individually(self):
        self.image.save(self.figures / "good.png")
        data = (self.figures / "good.png").read_bytes()
        (self.figures / "bad.png").write_bytes(data[:-14] + b"xx" + data[-12:])
        (self.figures / "truncated.png").write_bytes(data[:-2])
        self.image.save(self.figures / "fake.png", format="GIF")
        self.image.save(self.figures / "animated.png", save_all=True, append_images=[Image.new("RGBA", (3, 2))])
        self.assertEqual(list(candidates.collect(self.run)), ["good"])

    def test_unsafe_names_and_nested_or_linked_files_are_not_read(self):
        for name in ("x" * 65, ".hidden", "a\nb", "a\\b", "<@U1>", "x\u202e", " spaces "):
            self.image.save(self.figures / (name + ".png"))
        self.image.save(self.figures / "not-an-image.txt", format="PNG")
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

    def test_missing_or_redirected_figure_directories_are_ignored(self):
        self.assertEqual(candidates.collect(self.root / "missing"), {})
        self.image.save(self.figures / "outside.png")
        for folder in (self.figures, self.run):
            original = folder.rename(folder.with_name(folder.name + ".actual"))
            folder.symlink_to(original)
            self.assertEqual(candidates.collect(self.run), {})
            folder.unlink()
            original.rename(folder)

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

    def test_reencoding_must_also_fit_the_byte_limit(self):
        # 1ビット画像の透過を RGBA に変換すると保存後の容量が大きくなる。
        path = self.figures / "transparent.png"
        Image.new("1", (1000, 1000)).save(path, transparency=0)
        original = path.stat().st_size
        self.assertGreater(len(candidates.collect(self.run)["transparent"]), original)
        with patch.object(candidates, "MAX_BYTES", original):
            self.assertFalse(candidates.collect(self.run))

    def test_count_and_total_encoded_size_are_bounded(self):
        for name in "edcba":
            self.image.save(self.figures / (name + ".png"))
        result = candidates.collect(self.run)
        self.assertEqual(list(result), list("abcd"))
        with patch.object(candidates, "MAX_TOTAL", len(result["a"]) * 2):
            self.assertEqual(list(candidates.collect(self.run)), ["a", "b"])
