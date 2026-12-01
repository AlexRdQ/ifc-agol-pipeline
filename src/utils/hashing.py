# src/utils/hashing.py

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Iterable

BUFFER_SIZE = 1024 * 1024  # 1MB blocks


def file_md5(path: Path) -> str:
    md5 = hashlib.md5()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(BUFFER_SIZE), b""):
            md5.update(chunk)
    return md5.hexdigest()


def hash_strings(values: Iterable[str]) -> str:
    md5 = hashlib.md5()
    for value in values:
        md5.update(value.encode("utf-8"))
    return md5.hexdigest()


def combine_hashes(*hashes: str) -> str:
    return hash_strings(hashes)
