# src/etl/ifc_to_slpk/inventory.py

from __future__ import annotations

import fnmatch
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from config.config import get_settings
from utils.hashing import file_md5
from utils.logger import get_logger
from .naming import parse_ifc_name, group_identifier

logger = get_logger("etl.ifc_to_slpk.inventory")


def _entry_sort_key(entry: dict) -> tuple:
    """Rank two manifest entries sharing a file_name: newest version wins."""
    try:
        version = int(entry.get("version_number") or 0)
    except (TypeError, ValueError):
        version = 0
    modified = str(entry.get("modified_at") or "")
    return (version, modified)


@dataclass
class IFCDescriptor:
    path: Path
    name: str
    size: int
    mtime: float
    file_hash: str
    group_id: str
    designer: str
    discipline: str
    attributes: Dict[str, Optional[str]] = field(default_factory=dict)  # manifest values -> layer fields


class IFCInventory:
    """Builds the IFC inventory, applies filters and groups entries.

    Two sources are supported:
      * a curated selection manifest (JSON) listing one entry per model with
        its absolute path -- used when `selection.enabled` is set;
      * a recursive walk of `paths.input_ifc_root` (legacy fallback).
    """

    def __init__(self) -> None:
        self.settings = get_settings()
        state_dir = self.settings.paths.working_root / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        self.hash_cache_path = state_dir / "hash_cache.json"
        self._hash_cache = self._load_hash_cache()
        # Number of candidate IFCs before filtering, for KPI reporting.
        self.last_source_total: int = 0
        self.last_selection_fingerprint: Optional[str] = None
        # (IFC name, problem) for file names that break the naming convention, for the run e-mail.
        self.naming_problems: List[tuple] = []

    def _load_hash_cache(self) -> Dict[str, Dict[str, float]]:
        if not self.hash_cache_path.exists():
            return {}
        try:
            with self.hash_cache_path.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception as exc:
            logger.warning("Failed to load hash cache: %s", exc)
            return {}

    def _persist_cache(self) -> None:
        """Atomic write: a truncated cache would cost a full re-hash of the share (12 min)."""
        tmp = self.hash_cache_path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(self._hash_cache), encoding="utf-8")
            tmp.replace(self.hash_cache_path)
        except Exception as exc:
            logger.error("Failed to persist hash cache: %s", exc)

    def _should_exclude(self, name: str) -> bool:
        lowered = name.lower()
        for pattern in self.settings.filters.exclude_name_patterns:
            pl = pattern.lower()
            if fnmatch.fnmatch(lowered, pl):
                return True
            stripped = pl.strip("*")
            if stripped and stripped in lowered:
                return True
        return False

    def _resolve_hash(self, path: Path, stat_result, upstream_digest: Optional[str] = None) -> str:
        """Return the MD5 for `path`, reusing the cache when possible.

        The identity used across runs stays MD5 so existing `ifc_state` rows
        remain comparable. When the manifest supplies a digest we use it as the
        cache key instead of mtime: it survives re-downloads that change mtime
        without changing content, and avoids re-reading the file.
        """
        key = str(path)
        cache_entry = self._hash_cache.get(key) or {}
        if upstream_digest:
            if cache_entry.get("upstream") == upstream_digest and cache_entry.get("hash"):
                return cache_entry["hash"]
            file_hash = file_md5(path)
            self._hash_cache[key] = {
                "mtime": stat_result.st_mtime,
                "hash": file_hash,
                "upstream": upstream_digest,
            }
            return file_hash
        if cache_entry.get("mtime") == stat_result.st_mtime and cache_entry.get("hash"):
            return cache_entry["hash"]
        file_hash = file_md5(path)
        self._hash_cache[key] = {"mtime": stat_result.st_mtime, "hash": file_hash}
        return file_hash

    def _make_descriptor(self, path: Path, name: str, stat_result, file_hash: str) -> Optional[IFCDescriptor]:
        naming = self.settings.naming
        tokens = parse_ifc_name(name, naming)
        if tokens.problem:
            self.naming_problems.append((name, tokens.problem))
            if naming.skip_invalid:
                return None
        return IFCDescriptor(
            path=path,
            name=name,
            size=stat_result.st_size,
            mtime=stat_result.st_mtime,
            file_hash=file_hash,
            group_id=group_identifier(name, tokens, naming, parent=path.parent.name),
            designer=tokens.designer,
            discipline=tokens.discipline,
        )

    def scan(self) -> List[IFCDescriptor]:
        self.naming_problems = []
        selection = self.settings.selection
        manifest_path = self.settings.paths.selection_manifest
        if selection.enabled and manifest_path:
            return self._scan_from_manifest(manifest_path)
        return self._scan_from_directory()

    def _select_manifest_entries(self, models: List[dict]) -> List[dict]:
        """Drop entries the manifest flags as missing and collapse duplicates.

        The upstream selection is not deduplicated: the same `file_name` can
        appear at several `version_number` values. Two entries sharing a name
        would collide on the same cache GDB and the same `ifc_state` row, so
        only the highest version survives.
        """
        selection = self.settings.selection
        chosen: Dict[str, dict] = {}
        skipped_missing = 0
        collapsed = 0
        for entry in models:
            file_name = entry.get("file_name") or entry.get("display_name")
            if not file_name:
                continue
            if selection.require_exists and entry.get("exists") is False:
                skipped_missing += 1
                continue
            if not selection.dedupe_by_version:
                chosen[f"{file_name}#{entry.get('model_version_id')}"] = entry
                continue
            current = chosen.get(file_name)
            if current is None:
                chosen[file_name] = entry
                continue
            collapsed += 1
            if _entry_sort_key(entry) > _entry_sort_key(current):
                chosen[file_name] = entry
        if skipped_missing:
            logger.warning("Selection manifest: %s entr(ies) flagged as missing were skipped", skipped_missing)
        if collapsed:
            logger.info("Selection manifest: collapsed %s duplicate name(s), kept highest version", collapsed)
        return list(chosen.values())

    def _scan_from_manifest(self, manifest_path: Path) -> List[IFCDescriptor]:
        descriptors: List[IFCDescriptor] = []
        selection = self.settings.selection
        manifest_path = Path(selection.remap_host(str(manifest_path)))  # same host_map as the IFC paths
        try:
            with manifest_path.open("r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except Exception as exc:
            # Never answer "no IFCs": every layer would be retired as removed.
            raise RuntimeError(f"Could not read selection manifest {manifest_path}: {exc}") from exc
        if not isinstance(payload, dict) or not payload.get("models"):
            raise RuntimeError(f"Selection manifest {manifest_path} lists no models")

        models = payload.get("models") or []
        self.last_selection_fingerprint = payload.get("selection_fingerprint")
        logger.info(
            "Selection manifest %s: kind=%s count=%s generated_at=%s",
            manifest_path,
            payload.get("selection_kind"),
            payload.get("count"),
            payload.get("generated_at"),
        )

        entries = self._select_manifest_entries(models)
        self.last_source_total = len(entries)

        unreadable = 0
        for entry in entries:
            name = entry.get("file_name") or entry.get("display_name")
            if self._should_exclude(name):
                logger.debug("Excluding IFC by pattern: %s", name)
                continue
            raw_path = entry.get("unc_path") or entry.get("posix_path")
            if not raw_path:
                logger.warning("Selection entry %s has no path; skipped", name)
                continue
            path = Path(selection.remap_host(str(raw_path)))
            try:
                stat_result = path.stat()
            except OSError as exc:
                unreadable += 1
                logger.warning("Selection entry %s is not readable at %s: %s", name, path, exc)
                continue
            file_hash = self._resolve_hash(path, stat_result, upstream_digest=entry.get("sha256"))
            descriptor = self._make_descriptor(path, name, stat_result, file_hash)
            if descriptor:
                descriptor.attributes = {
                    fname: (None if entry.get(key) is None else str(entry.get(key)).lower() if isinstance(entry.get(key), bool)
                            else str(entry.get(key)))
                    for key, fname in selection.attribute_fields.items()}
                descriptors.append(descriptor)

        if unreadable:
            logger.error("Selection manifest: %s entr(ies) could not be read from this host", unreadable)

        self._persist_cache()
        return descriptors

    def _scan_from_directory(self) -> List[IFCDescriptor]:
        descriptors: List[IFCDescriptor] = []
        input_root: Path = self.settings.paths.input_ifc_root
        if not input_root.exists():
            logger.error("Input IFC root does not exist: %s", input_root)
            return descriptors

        candidates = list(input_root.glob("**/*.ifc"))
        self.last_source_total = len(candidates)
        for path in candidates:
            name = path.name
            if self._should_exclude(name):
                logger.debug("Excluding IFC by pattern: %s", name)
                continue
            stat_result = path.stat()
            file_hash = self._resolve_hash(path, stat_result)
            descriptor = self._make_descriptor(path, name, stat_result, file_hash)
            if descriptor:
                descriptors.append(descriptor)

        self._persist_cache()
        return descriptors

    def load_persistent_excludes(self) -> Dict[str, str]:
        """{IFC name: file hash} of IFCs that failed for good; skipped until their file changes."""
        path = self.settings.filters.persistent_exclude_file
        if not path or not path.exists():
            return {}
        entries: Dict[str, str] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            name, _, rest = line.strip().partition("|")
            if name.strip():
                entries[name.strip()] = rest.partition("|")[0].strip()
        return entries

    def save_persistent_excludes(self, entries: Dict[str, str]) -> None:
        path = self.settings.filters.persistent_exclude_file
        if path:
            stamp = int(time.time())
            path.write_text("".join(f"{name}|{h}|{stamp}\n" for name, h in sorted(entries.items())), encoding="utf-8")

    def append_persistent_exclude(self, name: str, file_hash: Optional[str] = None) -> None:
        path = self.settings.filters.persistent_exclude_file
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"{name}|{file_hash or ''}|{int(time.time())}\n")
