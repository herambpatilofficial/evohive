"""Content-addressed storage (CAS) for candidate programs and artifacts."""

from __future__ import annotations

import re
from pathlib import Path

from evohive.common.storage import Storage
from evohive.common.util import atomic_write, sha256_bytes

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class BlobStore:
    def __init__(self, storage: Storage):
        self.storage = storage

    def _path(self, sha: str) -> Path:
        if not _HEX64.match(sha or ""):
            raise ValueError("invalid sha256")
        return self.storage.blob_dir / sha[:2] / sha

    def put(self, data: bytes | str) -> str:
        raw = data.encode("utf-8") if isinstance(data, str) else data
        sha = sha256_bytes(raw)
        path = self._path(sha)
        if not path.is_file():
            atomic_write(path, raw)
        return sha

    def exists(self, sha: str) -> bool:
        try:
            return self._path(sha).is_file()
        except ValueError:
            return False

    def get(self, sha: str) -> bytes:
        return self._path(sha).read_bytes()

    def get_text(self, sha: str) -> str:
        return self.get(sha).decode("utf-8")

    def path(self, sha: str) -> Path:
        return self._path(sha)
