"""状態ファイルを、書きかけの内容を見せずに置き換える。"""

from pathlib import Path
from tempfile import NamedTemporaryFile


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(text)
            output.flush()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
