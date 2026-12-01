"""Run-wide index of Web Maps / Web Scenes and the layers they reference.

Publishing a group must find every web map/scene that points at the old Scene Layer;
verification must check every Scene Layer is referenced somewhere. Both used to
download the JSON of every web item once *per group* (O(groups x web items) HTTP
calls: ~13 min of verification alone). This index downloads each web item's JSON once
per run, in parallel, and answers "who references item X / URL Y" from memory.

Updates still re-read the item right before writing it (see AGOLPublisher), so the
index is only used to find candidates and can never cause a lost update.
"""

from __future__ import annotations

import concurrent.futures
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

from utils.logger import get_logger

logger = get_logger("utils.agol_index")

_ITEM_ID = re.compile(r"\b[0-9a-f]{32}\b")


def normalize_url(url: str) -> str:
    return (url or "").strip().lower().replace("http://", "https://").rstrip("/")


def search_all(con: Any, query: str, *, num: int = 100, cap: int = 10000) -> List[Dict[str, Any]]:
    """Raw /search results (dicts carry id, title, owner, ownerFolder, type, url)."""
    results: List[Dict[str, Any]] = []
    start = 1
    while len(results) < cap:
        payload = con.get("/search", params={"f": "json", "q": query, "num": num, "start": start}, try_json=True)
        if not isinstance(payload, dict):
            break
        batch = payload.get("results") or []
        results.extend(batch)
        next_start = int(payload.get("nextStart", -1) or -1)
        if not batch or next_start <= start:
            break
        start = next_start
    return results


@dataclass
class WebEntry:
    id: str
    title: str
    owner: str
    type: str
    data: Any
    item_ids: Set[str]
    urls: Set[str]


def _collect_refs(data: Any) -> tuple[Set[str], Set[str]]:
    ids: Set[str] = set()
    urls: Set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            ids.update(_ITEM_ID.findall(node.lower()))
            if node.startswith("http"):
                urls.add(normalize_url(node))

    walk(data)
    return ids, urls


class WebContentIndex:
    def __init__(self, fetch_data: Callable[[str], Any]) -> None:
        self._fetch_data = fetch_data
        self._entries: Dict[str, WebEntry] = {}
        self._lock = threading.Lock()

    @classmethod
    def build(cls, con: Any, query: str, *, workers: int = 8) -> "WebContentIndex":
        """Search web items with ``query`` and download their JSON in parallel."""

        def fetch(item_id: str) -> Any:
            return con.get(f"/content/items/{item_id}/data", params={"f": "json"}, try_json=True)

        index = cls(fetch)
        hits = [h for h in search_all(con, query) if h.get("id")]
        index.add_many(hits, workers=workers)
        logger.info("Indexed %s web map(s)/scene(s) for: %s", len(index), query)
        return index

    def add_many(self, hits: Iterable[Dict[str, Any]], *, workers: int = 8) -> None:
        hits = list(hits)

        def load(hit: Dict[str, Any]) -> Optional[WebEntry]:
            try:
                data = self._fetch_data(hit["id"])
            except Exception as exc:
                logger.warning("Could not read data of web item %s (%s): %s", hit.get("title"), hit["id"], exc)
                return None
            ids, urls = _collect_refs(data)
            return WebEntry(hit["id"], hit.get("title") or "", hit.get("owner") or "", hit.get("type") or "", data, ids, urls)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for entry in pool.map(load, hits):
                if entry is not None:
                    with self._lock:
                        self._entries[entry.id] = entry

    def __len__(self) -> int:
        return len(self._entries)

    def entries(self) -> List[WebEntry]:
        with self._lock:
            return list(self._entries.values())

    def referencing(self, item_id: Optional[str], url: Optional[str] = None) -> List[str]:
        """Ids of web items that reference ``item_id`` or any URL under ``url``."""
        item_id = (item_id or "").lower()
        prefix = normalize_url(url or "")
        hits = []
        for entry in self.entries():
            if item_id and item_id in entry.item_ids:
                hits.append(entry.id)
            elif prefix and any(u.startswith(prefix) for u in entry.urls):
                hits.append(entry.id)
        return hits

    def update(self, item_id: str, data: Any) -> None:
        """Record new JSON for an item this run has just rewritten."""
        with self._lock:
            entry = self._entries.get(item_id)
            if entry is None:
                return
            entry.data = data
            entry.item_ids, entry.urls = _collect_refs(data)
