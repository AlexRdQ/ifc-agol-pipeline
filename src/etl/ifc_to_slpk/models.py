from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional


@dataclass
class IFCJob:
    src_path: Path
    name: str
    group_id: str
    file_hash: str
    size: int
    mtime: float
    designer: str
    discipline: str


@dataclass
class GroupWorkItem:
    group_id: str
    title: str
    slpk_path: Path
    gdb_path: Path
    version_hash: str
    needs_rebuild: bool
    changed_ifcs: List[str] = field(default_factory=list)
    removed_ifcs: List[str] = field(default_factory=list)
    target_item_id: Optional[str] = None
