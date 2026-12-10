"""Run summary e-mail: subject, plain text and HTML built from the same facts."""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Sequence, Tuple

STAGES = ("scan", "plan-jobs", "process-ifcs", "assemble", "build-slpk", "publish", "verify")


def format_duration(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{seconds:.2f}s" if seconds < 10 else f"{seconds:.0f}s"
    minutes, secs = divmod(int(round(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m {secs:02d}s" if hours else f"{minutes}m {secs:02d}s"


@dataclass
class RunSummary:
    run_id: str
    run_type: str
    started_at: datetime
    seconds: float
    publish_enabled: bool
    stage_metrics: Dict[str, Dict[str, object]]
    stage_seconds: Dict[str, float]
    failed_ifcs: Sequence[str] = ()
    published: List[Tuple[str, str, str, float]] = field(default_factory=list)  # (title, item id, status, seconds)
    publish_errors: List[str] = field(default_factory=list)
    naming_problems: List[Tuple[str, str]] = field(default_factory=list)  # (IFC name, why)
    misplaced: List[Tuple[str, int]] = field(default_factory=list)  # (IFC name, rows outside the project area)
    scene_notes: List[str] = field(default_factory=list)  # web scene layout: added layers, misplaced ones
    portal_url: str = "https://www.arcgis.com"
    max_list_items: int = 10

    def metric(self, stage: str, key: str) -> int:
        try:
            return int(self.stage_metrics.get(stage, {}).get(key, 0) or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def ok(self) -> bool:
        return not self.failed_ifcs and not self.publish_errors and not any(
            self.metric(stage, "errors") for stage in self.stage_metrics)

    def kpis(self) -> List[Tuple[str, str]]:
        rows = [
            ("IFCs", f"{self.metric('scan', 'ifcs_found')}/{self.metric('scan', 'ifcs_total')} in {self.metric('scan', 'group_candidates')} groups"),
            ("Processed OK / failed", f"{self.metric('process-ifcs', 'succeeded')} / {self.metric('process-ifcs', 'failed')}"),
            ("Rebuilt groups", f"{self.metric('build-slpk', 'rebuilt')}/{self.metric('build-slpk', 'total_groups')}"),
        ]
        if self.publish_enabled:
            rows.append(("Published", f"{self.metric('publish', 'published')}/{self.metric('publish', 'total')}"))
        verify = self.stage_metrics.get("verify") or {}
        if verify and "expected" in verify:
            rows.append(("AGOL folder", f"{verify.get('present')}/{verify.get('expected')} present, {verify.get('missing')} missing, "
                                        f"{verify.get('duplicates')} duplicated, {verify.get('extras')} extra"))
            rows.append(("AGOL links", f"{verify.get('orphans_count')} unused layer(s), {verify.get('mismatched')} stale link(s)"))
        return rows

    def subject(self) -> str:
        status = "OK" if self.ok else "FAIL"
        return (f"[{status}] {self.run_type} - {format_duration(self.seconds)} - IFC ok:{self.metric('process-ifcs', 'succeeded')}"
                f" - Pub:{self.metric('publish', 'published') if self.publish_enabled else 0} - {self.started_at:%Y-%m-%d}")

    def _lists(self) -> List[Tuple[str, List[str]]]:
        published = [f"{title} ({status}, {format_duration(secs)}) {self.portal_url}/home/item.html?id={item_id}"
                     for title, item_id, status, secs in self.published]
        lists = [("Published layers", published), ("Publish failures", list(self.publish_errors)),
                 ("Failed IFCs", list(self.failed_ifcs)),
                 ("IFCs not following the naming convention", [f"{n}: {why}" for n, why in self.naming_problems]),
                 ("IFCs with elements outside the project area (not published; check the model's georeference)",
                  [f"{n}: {rows} element(s)" for n, rows in self.misplaced]),
                 ("Web scenes", list(self.scene_notes))]
        return [(title, items) for title, items in lists if items]

    def plain(self) -> str:
        lines = [f"GIS 3D Pipeline - {self.run_type}", f"Run {self.run_id}, started {self.started_at:%Y-%m-%d %H:%M} UTC, "
                 f"took {format_duration(self.seconds)}", ""]
        lines += [f"{label}: {value}" for label, value in self.kpis()]
        lines += ["", "Stages:"]
        for stage in STAGES:
            metrics = self.stage_metrics.get(stage) or {}
            detail = ", ".join(f"{k}={v}" for k, v in sorted(metrics.items()))
            lines.append(f"  {stage:13s} {format_duration(self.stage_seconds.get(stage, 0.0)):>11s}  {detail}")
        for title, items in self._lists():
            lines += ["", f"{title}:"] + [f"  - {item}" for item in items[: self.max_list_items]]
            if len(items) > self.max_list_items:
                lines.append(f"  ... and {len(items) - self.max_list_items} more")
        return "\n".join(lines)

    def html(self) -> str:
        esc = html.escape
        longest = max(self.stage_seconds.values() or [0.0]) or 1.0
        out = [f"<h2 style='margin:0 0 4px'>GIS 3D Pipeline - {esc(self.run_type)} "
               f"<span style='color:{'#059669' if self.ok else '#dc2626'}'>{'OK' if self.ok else 'FAIL'}</span></h2>",
               f"<p style='color:#6b7280;margin:0 0 12px'>Run <code>{esc(self.run_id)}</code> · "
               f"{self.started_at:%Y-%m-%d %H:%M} UTC · {format_duration(self.seconds)}</p>",
               "<table cellpadding='4' style='border-collapse:collapse;font-size:14px'>"]
        out += [f"<tr><td style='color:#6b7280'>{esc(label)}</td><td><b>{esc(value)}</b></td></tr>" for label, value in self.kpis()]
        out.append("</table><h3>Stages</h3><table cellpadding='3' style='border-collapse:collapse;font-size:13px;width:100%'>")
        for stage in STAGES:
            secs = self.stage_seconds.get(stage, 0.0)
            detail = ", ".join(f"{k}={v}" for k, v in sorted((self.stage_metrics.get(stage) or {}).items()))
            out.append(f"<tr><td><b>{stage}</b></td><td style='text-align:right;white-space:nowrap'>{format_duration(secs)}</td>"
                       f"<td style='width:40%'><div style='background:#4f46e5;height:8px;width:{int(100 * secs / longest)}%'></div></td>"
                       f"<td style='color:#6b7280;font-size:12px'>{esc(detail)}</td></tr>")
        out.append("</table>")
        for title, items in self._lists():
            out.append(f"<h3>{esc(title)}</h3><ul>")
            out += [f"<li>{esc(item)}</li>" for item in items[: self.max_list_items]]
            if len(items) > self.max_list_items:
                out.append(f"<li>... and {len(items) - self.max_list_items} more</li>")
            out.append("</ul>")
        return "\n".join(out)
