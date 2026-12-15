"""常駐プロセスの排他ロック取得後、旧配置の状態を同じファイルシステム内で移す。"""

from pathlib import Path

STATE = ("sessions.json", "threads.json", "approvals.lock", "approvals.json", "experiments.json",
         "jobs.sqlite3-journal", "jobs.sqlite3-shm", "jobs.sqlite3-wal", "jobs.sqlite3", "last-night.txt")


def prepare(root: Path) -> None:
    moves = []
    for folder, names in (("state", STATE), ("logs", ("guard.log", "traces.jsonl"))):
        directory = root / folder
        if directory.is_symlink():
            raise ValueError(f"状態の保存先が不正です {directory}")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in names:
            source, target = root / name, directory / name
            if source.is_symlink() or target.is_symlink() or (source.exists() and target.exists()):
                raise ValueError(f"状態を上書きできません {name}")
            if source.exists():
                moves.append((source, target))
    for source, target in moves:
        source.rename(target)
