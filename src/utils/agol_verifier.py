"""Post-publication checks of the ArcGIS Online folder.

* every expected Scene Layer title is present once in the target folder (missing,
  duplicates, extras);
* every Scene Layer in the folder is referenced by at least one Web Map/Scene (orphans);
* no web map/scene layer carries an expected title while pointing at another item
  (stale links after a failed swap).

All three use one org-wide scene search (raw REST results already carry ``ownerFolder``
and ``url``, so no per-item ``content.get``) and one ``WebContentIndex`` (each web item's
JSON downloaded once). The previous implementation made O(scenes x web items) calls.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from utils.agol_index import WebContentIndex, normalize_url, search_all
from utils.logger import get_logger

from .agol_publisher import AGOLPublisher

logger = get_logger("utils.agol_verifier")

SCENE_TYPES_QUERY = (
    'type:("Scene Layer" OR "Scene Service" OR "Building Scene Layer" OR '
    '"3D Object Scene Layer" OR "Integrated Mesh Layer" OR "Point Cloud Scene Layer")'
)


def _owner_folders(con: Any, owner: str) -> Dict[str, str]:
    try:
        payload = con.get(f"/content/users/{owner}", params={"f": "json"}, try_json=True)
    except Exception:
        return {}
    return {str(f["id"]): str(f["title"]) for f in (payload or {}).get("folders", []) or [] if f.get("id") and f.get("title")}


def scenes_in_folder(con: Any, org_id: Optional[str], folder_title: Optional[str]) -> List[Dict[str, Any]]:
    """Raw search results for every scene-type item in folders titled ``folder_title`` (any owner)."""
    query = f"orgid:{org_id} AND {SCENE_TYPES_QUERY}" if org_id else SCENE_TYPES_QUERY
    folders_by_owner: Dict[str, Dict[str, str]] = {}
    out = []
    for hit in search_all(con, query):
        if not folder_title:
            out.append(hit)
            continue
        owner = hit.get("owner") or ""
        if owner not in folders_by_owner:
            folders_by_owner[owner] = _owner_folders(con, owner)
        if folders_by_owner[owner].get(str(hit.get("ownerFolder"))) == folder_title.strip():
            out.append(hit)
    return out


def summarize_folder(expected_titles: List[str], scenes: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Presence / duplicates / extras. Pure function, unit-tested."""
    by_title: Dict[str, List[Dict[str, Any]]] = {}
    for hit in scenes:
        title = (hit.get("title") or "").strip()
        if title:
            by_title.setdefault(title, []).append(hit)
    expected = {t.strip() for t in expected_titles if t}
    present = expected & set(by_title)
    missing = sorted(expected - present)
    duplicates = sorted(t for t, hits in by_title.items() if len(hits) > 1)
    return {
        "expected_count": len(expected),
        "present_count": len(present),
        "missing": missing,
        "extras": sorted(set(by_title) - expected),
        "duplicates": duplicates,
        "total_in_folder": len(scenes),
        "ok": not missing and not duplicates,
    }


def find_orphans(scenes: List[Dict[str, Any]], index: WebContentIndex) -> Dict[str, Any]:
    orphans = [s.get("title") or s.get("id") for s in scenes if not index.referencing(s.get("id"), s.get("url"))]
    return {"linked_count": len(scenes) - len(orphans), "orphans": orphans}


def find_title_link_mismatches(expected_titles: List[str], scenes: List[Dict[str, Any]], index: WebContentIndex) -> Dict[str, Any]:
    """Web layers titled like an expected scene but pointing at a different item/URL."""
    expected = {t.strip() for t in expected_titles if t}
    current: Dict[str, Dict[str, Any]] = {}
    for hit in sorted(scenes, key=lambda h: h.get("created") or 0):  # newest wins
        title = (hit.get("title") or "").strip()
        if title in expected:
            current[title] = hit

    details: List[Dict[str, Any]] = []
    mismatched = 0
    for entry in index.entries():
        bad: List[str] = []

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                title = str(node.get("title") or (node.get("layerDefinition") or {}).get("name") or "").strip()
                target = current.get(title)
                if target is not None:
                    layer_id = str(node.get("itemId") or node.get("serviceItemId") or "").strip()
                    layer_url = normalize_url(str(node.get("url") or ""))
                    if layer_id and layer_id != target.get("id"):
                        bad.append(title)
                    elif not layer_id and layer_url and target.get("url") and not layer_url.startswith(normalize_url(target["url"])):
                        bad.append(title)
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(entry.data)
        if bad:
            mismatched += len(bad)
            details.append({"web": entry.title or entry.id, "id": entry.id, "layers": bad})
    return {"mismatched": mismatched, "details": details}


def verify_publication(*, expected_titles: List[str], folder_title: Optional[str], publisher: Optional[AGOLPublisher] = None) -> Dict[str, Any]:
    """Run all checks with one scene search and one web-item index (org-wide)."""
    pub = publisher or AGOLPublisher()
    org_id = getattr(pub.gis.users.me, "orgId", None)
    scenes = [s for s in scenes_in_folder(pub.con, org_id, folder_title) if s.get("id") not in pub.deleted_ids]
    result = summarize_folder(expected_titles, scenes)
    web_query = 'type:("Web Scene" OR "Web Map")'
    index = WebContentIndex.build(pub.con, f"orgid:{org_id} AND {web_query}" if org_id else web_query)
    result.update(find_orphans(scenes, index))
    result["link_mismatches"] = find_title_link_mismatches(expected_titles, scenes, index)
    return result
