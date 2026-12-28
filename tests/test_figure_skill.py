"""日本語の手順と同梱した描画ライブラリが一緒に動くか、架空の値で確認する。"""

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src import figures


class FigureSkillTest(unittest.TestCase):
    def test_guide_example_builds_a_print_sized_pdf_with_embedded_fonts(self):
        guide = figures.instructions("作図と検査")
        example = guide.split("```python\n", 1)[1].split("```", 1)[0]
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data = root / "results.csv"
        data.write_text("method,latency_ms,accuracy_pct\n検索なし,34,72\n検索あり,84,80\n")
        output = root / "figure.pdf"
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", example, figures.SKILL / "assets", data, "85", output],
            cwd=root, env={"MPLCONFIGDIR": str(root), "LANG": "C.UTF-8"}, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(b"UserWarning", result.stderr)
        pdf = output.read_bytes()
        self.assertIn(b"/FontFile2", pdf)
        self.assertNotIn(b"/Subtype /Type3", pdf)
        media = re.search(rb"/MediaBox\s*\[\s*0 0 ([\d.]+)", pdf)
        self.assertAlmostEqual(float(media[1]) * 25.4 / 72, 85, places=3)
