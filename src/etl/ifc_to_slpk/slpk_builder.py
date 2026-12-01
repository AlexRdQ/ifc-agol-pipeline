"""Package a group's merged multipatch as a 3D Object Scene Layer Package (.slpk)."""

from __future__ import annotations

import os
from pathlib import Path

import arcpy

from config.config import Settings
from utils.logger import get_logger

logger = get_logger("etl.ifc_to_slpk.slpk_builder")


def build_slpk(merged_feature_class: str, output_slpk: Path, settings: Settings) -> Path:
    """Write the package next to its final name and swap it in, so a failed build keeps the old one."""
    output_slpk.parent.mkdir(parents=True, exist_ok=True)
    partial = output_slpk.with_name(output_slpk.stem + ".partial.slpk")
    partial.unlink(missing_ok=True)
    layer = f"slpk_{os.getpid()}_{Path(merged_feature_class).stem}"
    wkid = settings.processing.target_wkid
    try:
        arcpy.management.MakeFeatureLayer(merged_feature_class, layer)
        arcpy.management.Create3DObjectSceneLayerPackage(
            in_dataset=layer, out_slpk=str(partial),
            out_coor_system=arcpy.SpatialReference(wkid) if wkid and wkid > 0 else None,
            texture_optimization=settings.simplification.texture_optimization)
    finally:
        if arcpy.Exists(layer):
            arcpy.management.Delete(layer)
    os.replace(partial, output_slpk)
    logger.info("Created %s (%.1f MB)", output_slpk.name, output_slpk.stat().st_size / 1e6)
    return output_slpk
