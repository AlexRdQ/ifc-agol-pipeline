"""Operator tools for the pipeline state and the ArcGIS Online folder.

    python scripts/admin.py status                 groups, members, last build/publish, failed IFCs
    python scripts/admin.py retry GROUP [GROUP..]  publish these groups again on the next run
    python scripts/admin.py retry --failed-ifcs    convert IFCs that failed for good again on the next run
    python scripts/admin.py publish GROUP          publish a group's staged SLPK now
    python scripts/admin.py verify                 folder check: missing / duplicated / unused layers, stale links
    python scripts/admin.py consolidate [--apply]  remove duplicate layers (rewiring web maps first)
    python scripts/admin.py share [--apply]        apply publishing.agol.share_* to every layer in the folder
    python scripts/admin.py link [--apply] [--scene S]  add layers no web scene uses to the scenes (next to
                                                   their discipline); default scenes: link_new_layers_to
    python scripts/admin.py tidy [--apply]         web scenes: add missing layers to their discipline group, sort, report
    python scripts/admin.py fields [--out CSV]     attribute columns present in the caches (GDAL, no arcpy)

Uses the same settings (PIPELINE_SETTINGS) and .env as the pipeline. Commands that change
ArcGIS Online only print what they would do unless --apply is given.
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from config.config import get_settings  # noqa: E402
from etl.ifc_to_slpk.state_store import IFCStateStore  # noqa: E402
from utils.logger import setup_logging  # noqa: E402


def _state(settings) -> IFCStateStore:
    return IFCStateStore(settings.paths.working_root / "state" / "pipeline_state.db")


def _when(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def cmd_status(args, settings) -> int:
    state = _state(settings)
    members, errors = Counter(), defaultdict(list)
    for s in state.iter_ifcs():
        members[s.group_id] += 1
        if s.status != "success":
            errors[s.group_id].append(s.name)
    print(f"{'group':28} {'IFCs':>5} {'errors':>6}  {'built':16}  {'published':16}  retry  item")
    for g in sorted(state.iter_groups(), key=lambda g: g.group_id):
        print(f"{g.group_id:28} {members[g.group_id]:5} {len(errors[g.group_id]):6}  {_when(g.last_built):16}  "
              f"{_when(g.last_published):16}  {'yes' if g.publish_retry else '':5}  {g.scene_layer_item_id or '-'}")
    for group, names in sorted(errors.items()):
        print(f"\nFailed IFCs in {group}:", *names, sep="\n  ")
    return 0


def cmd_retry(args, settings) -> int:
    state = _state(settings)
    if args.failed_ifcs:
        from etl.ifc_to_slpk.inventory import IFCInventory

        inventory = IFCInventory()
        excludes = inventory.load_persistent_excludes()
        failed = {s.name for s in state.iter_ifcs() if s.status != "success"}
        inventory.save_persistent_excludes({k: v for k, v in excludes.items() if k not in failed})
        print(f"{len(failed & set(excludes))} IFC(s) will be converted again on the next run")
    for group in args.groups:
        if state.get_group(group) is None:
            print(f"unknown group {group}", file=sys.stderr)
            return 2
        state.update_group(group, publish_retry=1)
        print(f"{group} will be published on the next run")
    return 0


def cmd_publish(args, settings) -> int:
    from utils.agol_publisher import AGOLPublisher

    state = _state(settings)
    g = state.get_group(args.group)
    if not g or not g.slpk_path or not Path(g.slpk_path).exists():
        print(f"{args.group}: no staged SLPK (build it first)", file=sys.stderr)
        return 2
    title = settings.publishing.agol.apply_item_prefix(args.group)
    result = AGOLPublisher(settings).publish_slpk(Path(g.slpk_path), title=title, version_hash=g.version_hash,
                                                  target_item_id=g.scene_layer_item_id, tags=[args.group, "manual"])
    state.update_group(args.group, scene_layer_item_id=result["target_item_id"], last_published=time.time(), publish_retry=0)
    state.log_publication(args.group, g.slpk_path, result)
    print(result)
    return 0


def _expected_titles(settings):
    agol = settings.publishing.agol
    return [agol.apply_item_prefix(g.group_id) for g in _state(settings).iter_groups() if g.slpk_path]


def cmd_verify(args, settings) -> int:
    from utils.agol_verifier import verify_publication

    agol = settings.publishing.agol
    result = verify_publication(expected_titles=_expected_titles(settings), folder_title=agol.apply_folder_prefix(agol.target_folder))
    for key in ("missing", "duplicates", "extras", "orphans"):
        print(f"{key:10} {len(result.get(key) or [])}: {', '.join(map(str, result.get(key) or []))}")
    for detail in (result.get("link_mismatches") or {}).get("details", []):
        print(f"stale link  {detail['web']} ({detail['id']}): {', '.join(detail['layers'])}")
    return 0 if result["ok"] else 1


def cmd_consolidate(args, settings) -> int:
    from utils.agol_publisher import AGOLPublisher

    pub = AGOLPublisher(settings)
    agol = settings.publishing.agol
    folder_id = pub.folder_id(agol.apply_folder_prefix(agol.target_folder))
    for title in _expected_titles(settings):
        layers = pub.scenes_titled(title, folder_id)
        if len(layers) > 1:
            print(f"{title}: keep {layers[0].id}, remove {', '.join(x.id for x in layers[1:])}")
            if args.apply:
                print("  warnings:", pub.consolidate(title, folder_id, layers[0]) or "none")
    return 0


def cmd_share(args, settings) -> int:
    from utils.agol_publisher import AGOLPublisher

    pub = AGOLPublisher(settings)
    agol = settings.publishing.agol
    folder_id = pub.folder_id(agol.apply_folder_prefix(agol.target_folder))
    for title in _expected_titles(settings):
        for layer in pub.scenes_titled(title, folder_id):
            print(f"{title} ({layer.id}): everyone={agol.share_everyone} org={agol.share_org} groups={agol.share_groups}")
            if args.apply:
                pub.share(layer, everyone=agol.share_everyone, org=agol.share_org, groups=agol.share_groups)
    return 0


def cmd_link(args, settings) -> int:
    from utils.agol_publisher import AGOLPublisher
    from utils.agol_verifier import scenes_in_folder

    pub = AGOLPublisher(settings)
    agol = settings.publishing.agol
    scenes = args.scene or agol.link_new_layers_to
    if not scenes:
        print("No web scenes given: use --scene or set publishing.agol.link_new_layers_to", file=sys.stderr)
        return 2
    index = pub.web_index()
    layers = scenes_in_folder(pub.con, getattr(pub.gis.users.me, "orgId", None), agol.apply_folder_prefix(agol.target_folder))
    for hit in sorted(layers, key=lambda h: h.get("title") or ""):
        if index.referencing(hit["id"], hit.get("url")):
            continue
        layer = pub.gis.content.get(hit["id"])
        linked, notes = pub.link_to_scenes(layer, scenes, apply=args.apply)
        print(f"{layer.title} ({layer.id}): {'added to' if args.apply else 'would be added to'} {linked or 'nothing'}")
        for note in notes:
            print("   ", note)
    return 0


def cmd_tidy(args, settings) -> int:
    from utils.agol_publisher import AGOLPublisher

    pub = AGOLPublisher(settings)
    scenes = args.scene or settings.publishing.agol.link_new_layers_to
    layers = [layer for g in _state(settings).iter_groups() if g.scene_layer_item_id and g.slpk_path
              for layer in [pub.gis.content.get(g.scene_layer_item_id)] if layer is not None]
    for note in pub.tidy_scenes(scenes, layers, apply=args.apply) or ["nothing to do"]:
        print(note)
    return 0


def cmd_fields(args, settings) -> int:
    from osgeo import ogr

    ogr.UseExceptions()
    found = defaultdict(lambda: {"types": set(), "classes": set(), "caches": 0})
    caches = sorted(settings.paths.cache_root.rglob("*.gdb"))
    unreadable = []
    for gdb in caches:
        try:
            ds = ogr.Open(str(gdb))
        except RuntimeError as exc:
            unreadable.append(f"{gdb}: {exc}")
            continue
        for i in range(ds.GetLayerCount()):
            layer = ds.GetLayer(i)
            if not layer.GetFeatureCount():
                continue
            defn = layer.GetLayerDefn()
            for j in range(defn.GetFieldCount()):
                f = defn.GetFieldDefn(j)
                entry = found[f.GetName()]
                entry["types"].add(f.GetTypeName())
                entry["classes"].add(layer.GetName())
                entry["caches"] += 1
        ds = None
    out = Path(args.out or settings.paths.logs_root / "field_inventory.csv")
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["field", "types", "feature_classes", "caches"])
        for name, e in sorted(found.items()):
            writer.writerow([name, "|".join(sorted(e["types"])), "|".join(sorted(e["classes"])), e["caches"]])
    print(f"{len(found)} field(s) in {len(caches) - len(unreadable)} cache(s) -> {out}")
    for line in unreadable:
        print("unreadable:", line)
    return 1 if unreadable else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    p = sub.add_parser("retry")
    p.add_argument("groups", nargs="*")
    p.add_argument("--failed-ifcs", action="store_true")
    sub.add_parser("publish").add_argument("group")
    sub.add_parser("verify")
    sub.add_parser("consolidate").add_argument("--apply", action="store_true")
    sub.add_parser("share").add_argument("--apply", action="store_true")
    sub.add_parser("fields").add_argument("--out")
    p = sub.add_parser("tidy")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--scene", action="append")
    p = sub.add_parser("link")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--scene", action="append", help="web scene id or exact title (repeatable)")
    args = parser.parse_args()
    setup_logging()
    return globals()[f"cmd_{args.command}"](args, get_settings())


if __name__ == "__main__":
    sys.exit(main())
