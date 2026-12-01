"""Where pipeline layers sit inside a web scene's ``operationalLayers`` (pure functions, no network).

Scenes group the layers by discipline (``GroupLayer`` "STR" holding ``IFC_STR_*``...). These helpers
keep that layout: a new layer goes next to its closest sibling (or into a new group named after its
discipline), pipeline layers are kept in alphabetical order inside each group, and layers that sit
outside the group where their siblings are get reported.
"""

from __future__ import annotations

import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

Layer = Dict[str, Any]


def _common(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a.split("_"), str(b).split("_")):
        if x != y:
            break
        n += 1
    return n


def _walk(layers: List[Layer], parent: Optional[Layer] = None):
    """Yield (container, index, layer, parent group) for every non-group layer."""
    for i, layer in enumerate(layers):
        if not isinstance(layer, dict):
            continue
        if layer.get("layerType") == "GroupLayer":
            yield from _walk(layer.setdefault("layers", []), layer)
        else:
            yield layers, i, layer, parent


def contains(layers: List[Layer], item_id: str) -> bool:
    return any(layer.get("itemId") == item_id for _, _, layer, _ in _walk(layers))


def ensure_layer(layers: List[Layer], title: str, item_id: str, url: str, min_common: int,
                 new_group_title: Optional[str] = None) -> Optional[str]:
    """Add a scene layer next to its closest sibling; without one, into ``new_group_title`` (created
    after the last group holding pipeline-style layers). Returns where it went, or None (already there,
    or nowhere to put it)."""
    if contains(layers, item_id):
        return None
    best: Optional[Tuple[int, List[Layer], int, Layer]] = None
    for container, i, layer, _ in _walk(layers):
        if layer.get("itemId"):
            score = _common(title, layer.get("title", ""))
            if score >= min_common and (best is None or score > best[0]):
                best = (score, container, i, layer)
    if best is not None:
        _, container, i, sibling = best
        template = sibling
    elif new_group_title:
        group = next((g for g in layers if g.get("layerType") == "GroupLayer" and g.get("title") == new_group_title), None)
        if group is None:
            group = {"id": uuid.uuid4().hex[:12], "title": new_group_title, "layerType": "GroupLayer",
                     "visibility": True, "layers": []}
            last = max((k for k, g in enumerate(layers) if g.get("layerType") == "GroupLayer"
                        and any(_common(title, c.get("title", "")) >= min_common - 1 for c in g.get("layers", []))),
                       default=len(layers) - 1)
            layers.insert(last + 1, group)
        container, i, template = group["layers"], len(group["layers"]) - 1, {"layerType": "ArcGISSceneServiceLayer"}
    else:
        return None
    new_layer = {k: template[k] for k in ("layerType", "visibility", "opacity", "listMode", "disablePopup", "showLegend")
                 if k in template}
    new_layer.update(id=uuid.uuid4().hex[:12], title=title, itemId=item_id,
                     url=url.rstrip("/") + ("/layers/0" if "/layers/" in str(template.get("url", "/layers/")) else ""))
    container.insert(i + 1, new_layer)
    return template.get("title") or new_group_title


def sort_pipeline_layers(layers: List[Layer], is_pipeline: Callable[[str], bool]) -> bool:
    """Alphabetical order of the pipeline layers inside every group (other layers keep their slots)."""
    changed = False

    def visit(container: List[Layer]) -> None:
        nonlocal changed
        slots = [i for i, layer in enumerate(container)
                 if layer.get("layerType") != "GroupLayer" and is_pipeline(str(layer.get("title", "")))]
        ordered = sorted((container[i] for i in slots), key=lambda layer: str(layer.get("title", "")).lower())
        for slot, layer in zip(slots, ordered):
            if container[slot] is not layer:
                container[slot] = layer
                changed = True
        for layer in container:
            if layer.get("layerType") == "GroupLayer":
                visit(layer.setdefault("layers", []))

    for group in layers:
        if group.get("layerType") == "GroupLayer":
            visit(group.setdefault("layers", []))
    return changed


def disable_popups(layers: List[Layer], is_pipeline: Callable[[str], bool]) -> List[str]:
    """Set ``disablePopup`` on every pipeline layer (for scenes whose models must not be queryable)."""
    changed = []
    for _, _, layer, _ in _walk(layers):
        if is_pipeline(str(layer.get("title", ""))) and layer.get("disablePopup") is not True:
            layer["disablePopup"] = True
            changed.append(str(layer.get("title")))
    return changed


def misplaced_layers(layers: List[Layer], is_pipeline: Callable[[str], bool], min_common: int) -> List[str]:
    """Pipeline layers outside the group where most of their siblings are."""
    placed = [(layer.get("title", ""), (parent or {}).get("title")) for _, _, layer, parent in _walk(layers)
              if is_pipeline(str(layer.get("title", "")))]
    notes = []
    for title, group in placed:
        siblings = [g for t, g in placed if t != title and _common(title, t) >= min_common]
        if siblings:
            usual = max(set(siblings), key=siblings.count)
            if group and group in title.split("_"):  # a group named after one of its tokens (e.g. "TUN") is deliberate
                continue
            if siblings.count(group) < siblings.count(usual):  # ties are not reported
                notes.append(f"{title} is in {group or 'no group'}, its siblings in {usual or 'no group'}")
    return notes
