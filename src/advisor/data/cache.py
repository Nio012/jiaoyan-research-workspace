from __future__ import annotations

import json
from pathlib import Path

import pandas as pd


class FileCache:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def frame_path(self, namespace: str, key: str) -> Path:
        safe = key.replace("/", "_").replace("^", "index_")
        path = self.root / namespace / f"{safe}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def put_frame(self, namespace: str, key: str, frame: pd.DataFrame) -> Path:
        path = self.frame_path(namespace, key)
        frame.to_csv(path, index=False)
        return path

    def get_frame(self, namespace: str, key: str) -> pd.DataFrame | None:
        path = self.frame_path(namespace, key)
        return pd.read_csv(path) if path.exists() else None

    def put_json(self, namespace: str, key: str, data: dict) -> Path:
        path = self.root / namespace / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

