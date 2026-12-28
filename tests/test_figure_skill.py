"""日本語の手順と同梱した描画ライブラリが一緒に動くか、架空の値で確認する。"""

import io
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from src import figures


class FigureSkillTest(unittest.TestCase):
    def test_guide_links_resolve_to_the_same_topics_in_slack(self):
        # Slack の利用者はリンクの表示名を read_figure_guide に渡す。
        links = re.findall(r"\[([^\]\n]+)\]\(((?:references|assets)/[^)]+\.md)\)", figures.instructions())
        self.assertEqual(dict(links), {name: path for name, path in figures.GUIDES.items() if path != "SKILL.md"})

    def test_first_plot_and_pdf_use_the_same_column_width_and_data(self):
        groups = figures.series([(1, "正解率", 81, "%"), (2, "正解率", 84, "%")])
        plot = {"kind": "line", "metrics": ["m1"]}
        png, digest = figures.draw(groups, plot)
        with Image.open(io.BytesIO(png)) as image:
            self.assertEqual(image.width, 1004)
            self.assertAlmostEqual(image.info["dpi"][0], 300, places=1)
            ratio = image.height / image.width
        pdf, pdf_digest = figures.draw(groups, {**plot, "digest": digest}, {"width_mm": 85, "font_pt": 8})
        self.assertEqual(digest, pdf_digest)
        media = re.search(rb"/MediaBox\s*\[\s*0 0 ([\d.]+) ([\d.]+)", pdf)
        self.assertAlmostEqual(float(media[1]) * 25.4 / 72, 85, places=3)
        self.assertAlmostEqual(float(media[2]) / float(media[1]), ratio, delta=0.002)
        self.assertIn(b"/FontFile2", pdf)
        self.assertNotIn(b"/Subtype /Type3", pdf)

    def test_guide_example_preserves_pdf_size_and_rounds_png_width_up(self):
        guide = figures.instructions("作図と検査")
        example = guide.split("```python\n", 1)[1].split("```", 1)[0]
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data = root / "results.csv"
        data.write_text("method,latency_ms,accuracy_pct\n検索なし,34,72\n検索あり,84,80\n")
        output = root / "figure.pdf"
        preview = output.with_suffix(".png")
        for target in (output, preview):
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-c", example, figures.SKILL / "assets", data, "85", target],
                cwd=root, env={"MPLCONFIGDIR": str(root), "LANG": "C.UTF-8"}, capture_output=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(b"UserWarning", result.stderr)
        with Image.open(preview) as image:
            self.assertEqual(image.width, 1004)
        pdf = output.read_bytes()
        self.assertIn(b"/FontFile2", pdf)
        self.assertNotIn(b"/Subtype /Type3", pdf)
        media = re.search(rb"/MediaBox\s*\[\s*0 0 ([\d.]+)", pdf)
        self.assertAlmostEqual(float(media[1]) * 25.4 / 72, 85, places=3)
