"""Where a meeting's files live on disk: ``<media_dir>/<meeting uid>/``."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path


class MediaStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def meeting_dir(self, uid: str) -> Path:
        path = self.root / uid
        path.mkdir(parents=True, exist_ok=True)
        return path

    def chunks_dir(self, uid: str) -> Path:
        path = self.meeting_dir(uid) / "chunks"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def exports_dir(self, uid: str, version: int) -> Path:
        path = self.meeting_dir(uid) / "exports" / f"v{version}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def import_source(self, uid: str, source: Path) -> Path:
        target = self.meeting_dir(uid) / f"source{source.suffix.lower()}"
        shutil.copyfile(source, target)
        return target

    def remove_meeting(self, uid: str) -> None:
        shutil.rmtree(self.root / uid, ignore_errors=True)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()
