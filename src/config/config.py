# src/config/config.py

from __future__ import annotations

import os
import re
import warnings
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from etl.ifc_to_slpk.naming import NamingConfig

REPO_ROOT = Path(__file__).resolve().parents[2]

try:  # python-dotenv is optional: secrets may also come from the real environment
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

if load_dotenv is not None:
    load_dotenv(REPO_ROOT / ".env")  # the repository's .env first, then the working directory's
    load_dotenv()


@dataclass
class PathsConfig:
    input_ifc_root: Path
    working_root: Path
    cache_root: Path
    group_workspace: Path
    staging_root: Path
    logs_root: Path
    # Optional curated selection manifest (JSON). When set and enabled via the
    # `selection` section, it replaces the directory walk of `input_ifc_root`:
    # the upstream picks the best candidate per model across several source
    # trees, so no single root can describe the inputs.
    selection_manifest: Optional[Path] = None

    def ensure_directories(self) -> None:
        for path in [
            self.working_root,
            self.cache_root,
            self.group_workspace,
            self.staging_root,
            self.logs_root,
        ]:
            path.mkdir(parents=True, exist_ok=True)


@dataclass
class ProcessingConfig:
    dataset_name: str = "IFC_Dataset"
    max_workers: int = 4
    retry_limit: int = 1
    # BIMFileToGeodatabase costs ~145 s per call whatever the IFC size; converting several IFCs of a
    # group in one call amortises it (7 IFCs: 334 s instead of 1174 s). 1 restores one call per IFC.
    ifcs_per_conversion: int = 8
    max_batch_mb: int = 400
    # IFCs this big are converted on their own (in parallel with the rest), never batched.
    solo_above_mb: int = 50
    # A worker still running after this is killed and its IFCs retried / reported.
    worker_timeout_minutes: int = 240
    max_build_workers: int = 1
    arcpy_parallel_factor: Optional[str] = None
    numexpr_max_threads: Optional[int] = None
    target_wkid: int = 0
    keep_coded_fields: bool = False
    # Attribute names kept when keep_coded_fields is on (project classification codes such as
    # "ABC-X12 Description"). Matched against the upper-cased field name.
    coded_field_pattern: str = r"^[A-Z]{3}[-_][A-Z]\d{2}"
    # The IFCs' native coordinate system. When set, every batch is copied to a local folder with this .prj
    # beside it before conversion (BIMFileToGeodatabase reads the CRS from there).
    prj_file_name: str = "esri_CAD.prj"
    prj_content: str = ""
    # [xmin, ymin, xmax, ymax] in target_wkid: a conversion landing outside fails instead of being published.
    expected_extent: List[float] = field(default_factory=list)


@dataclass
class FilterConfig:
    exclude_name_patterns: List[str] = field(default_factory=list)
    persistent_exclude_file: Optional[Path] = None
    denylist_rules_file: Optional[Path] = None
    feature_class_whitelist: List[str] = field(default_factory=list)
    feature_class_blacklist: List[str] = field(default_factory=list)
    drop_empty_feature_classes: bool = True
    # Excluded feature classes are only listed in <cache>.gdb.layers.json by default (deleting
    # them costs ~1.4 s each); set true to also delete them from the cache GDB.
    physically_delete_excluded: bool = False


@dataclass
class SimplificationConfig:
    enable_geometry_repair: bool = True
    # Create3DObjectSceneLayerPackage texture_optimization: ALL | DESKTOP | MOBILE | NONE.
    texture_optimization: str = "ALL"
    drop_small_parts_threshold: float = 0.0
    preserve_fields: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        value = str(self.texture_optimization or "NONE").strip().upper()
        self.texture_optimization = "ALL" if value == "ADAPTIVE" else value  # "adaptive" was the old default
        if self.texture_optimization not in {"ALL", "DESKTOP", "MOBILE", "NONE"}:
            raise ValueError(f"texture_optimization must be ALL, DESKTOP, MOBILE or NONE (got {value!r})")




@dataclass
class AGOLConfig:
    org_url: str
    username_env: str
    password_env: str
    target_folder: str
    folder_prefix: str = ""
    item_title_prefix: str = ""
    default_tags: List[str] = field(default_factory=list)
    default_snippet: Optional[str] = None
    default_description: Optional[str] = None
    share_everyone: bool = True
    share_org: bool = False
    share_groups: List[str] = field(default_factory=list)
    delete_slpk_after_publish: bool = True
    # Web scenes/maps (ids or exact titles) that newly created layers are added to, next to the layer
    # of the same discipline; scenes without such a layer are left alone and reported.
    link_new_layers_to: List[str] = field(default_factory=list)
    # Web scenes (ids or titles) where pipeline layers must never open a popup (e.g. a public app).
    scenes_without_popups: List[str] = field(default_factory=list)
    # Hosted table listing every IFC and when it last changed; empty string disables it.
    status_table_title: str = "IFC Updates"

    @property
    def username(self) -> Optional[str]:
        return os.getenv(self.username_env)

    @property
    def password(self) -> Optional[str]:
        return os.getenv(self.password_env)

    def apply_folder_prefix(self, name: str) -> str:
        prefix = self.folder_prefix or ""
        if not prefix or name.startswith(prefix):
            return name
        return f"{prefix}{name}"

    def apply_item_prefix(self, title: str) -> str:
        prefix = self.item_title_prefix or ""
        if not prefix or title.startswith(prefix):
            return title
        return f"{prefix}{title}"

@dataclass
class PublishingPolicy:
    publish_when: str = "hash-changed"

    def __post_init__(self) -> None:
        if str(self.publish_when).lower() not in {"hash-changed", "always", "never"}:
            raise ValueError(f"publish_when must be hash-changed, always or never (got {self.publish_when!r})")


@dataclass
class PublishingConfig:
    agol: AGOLConfig
    max_publish_workers: int = 1
    policy: PublishingPolicy = field(default_factory=PublishingPolicy)


@dataclass
class NotificationConfig:
    enabled: bool = False
    credentials_file: Optional[Path] = None
    sender_email: Optional[str] = None
    sender_password: Optional[str] = None
    # Name of an environment variable holding the SMTP password (preferred over sender_password).
    sender_password_env: Optional[str] = None
    smtp_server: str = "smtp.office365.com"
    smtp_port: int = 587
    recipients: List[str] = field(default_factory=list)
    cc: List[str] = field(default_factory=list)
    bcc: List[str] = field(default_factory=list)

    subject_prefix: str = "[GIS 3D Pipeline]"
    # Shown in the e-mail footer ("contact ... for questions"); defaults to the first recipient.
    contact_email: Optional[str] = None
    signature: str = "GIS 3D Pipeline Automation"

    # New: email content options
    attach_metrics_json: bool = False
    max_list_items: int = 10

    def resolve_sender(self) -> tuple[Optional[str], Optional[str]]:
        """Resolve (email, password): credentials file, then env var, then inline settings."""
        if self.credentials_file:
            try:
                with Path(self.credentials_file).expanduser().open("r", encoding="utf-8") as fh:
                    lines = [line.strip() for line in fh if line.strip()]
                if len(lines) >= 2:
                    return lines[0], lines[1]
            except OSError:
                pass
        if self.sender_password_env:
            env_password = os.getenv(self.sender_password_env)
            if env_password:
                return self.sender_email, env_password
        return self.sender_email, self.sender_password

@dataclass
class SelectionConfig:
    """Controls the curated-selection inventory source.

    The manifest lists one entry per model with its absolute path, so the
    inventory reads it instead of globbing a directory. Paths are emitted with
    the upstream host name, which may not resolve locally; `host_map` rewrites
    it (e.g. build-server -> 10.0.0.12).
    """

    enabled: bool = False
    host_map: Dict[str, str] = field(default_factory=dict)
    # Skip entries the manifest itself flags as missing.
    require_exists: bool = True
    # Manifest entries are not deduplicated upstream: the same file_name can
    # appear at several version_number values. Keep only the highest.
    dedupe_by_version: bool = True
    # Manifest keys copied onto every element of the IFC as layer attributes: {manifest key: field name},
    # e.g. {lifecycle: Lifecycle}. A change in any of them rebuilds and republishes the group.
    attribute_fields: Dict[str, str] = field(default_factory=dict)
    # Refuse a run that would remove more than this share of the known IFCs at once (an empty or
    # truncated manifest would otherwise retire every layer).
    max_removed_fraction: float = 0.1

    def remap_host(self, unc_path: str) -> str:
        if not unc_path.startswith("\\\\"):
            return unc_path
        remainder = unc_path[2:]
        head, sep, tail = remainder.partition("\\")
        replacement = self.host_map.get(head.lower()) or self.host_map.get(head)
        if not replacement:
            return unc_path
        return f"\\\\{replacement}{sep}{tail}"


@dataclass
class TelemetryConfig:
    metrics_store: Optional[Path] = None
    postgres_dsn: Optional[str] = None
    # Name of an environment variable holding the DSN (preferred over postgres_dsn).
    postgres_dsn_env: Optional[str] = None


@dataclass
class Settings:
    paths: PathsConfig
    processing: ProcessingConfig
    filters: FilterConfig
    simplification: SimplificationConfig
    publishing: PublishingConfig
    telemetry: TelemetryConfig
    notifications: NotificationConfig
    selection: SelectionConfig = field(default_factory=SelectionConfig)

    naming: NamingConfig = field(default_factory=NamingConfig)
    source_path: Optional[Path] = None

    @classmethod
    def from_yaml(cls, path: Path) -> "Settings":
        with path.open("r", encoding="utf-8-sig") as fh:
            raw: Dict[str, Any] = yaml.safe_load(fh) or {}
        return cls.from_dict(raw, source_path=path)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any], *, source_path: Optional[Path] = None) -> "Settings":
        unknown_sections = set(raw) - _SECTIONS
        if unknown_sections:
            raise ConfigError(f"Unknown settings section(s): {', '.join(sorted(unknown_sections))}")

        paths_section = dict(raw.get("paths") or {})
        for required in ("input_ifc_root", "working_root"):
            if not paths_section.get(required):
                raise ConfigError(f"paths.{required} is required")
        working_root = Path(paths_section["working_root"])
        # Sub-folders default to <working_root>/<name>, so a minimal config only needs two paths.
        for key, default in (("cache_root", "cache"), ("group_workspace", "groups"), ("staging_root", "staging"), ("logs_root", "logs")):
            paths_section.setdefault(key, working_root / default)
        paths = _build(PathsConfig, paths_section, "paths", paths=("input_ifc_root", "working_root", "cache_root", "group_workspace", "staging_root", "logs_root", "selection_manifest"))

        processing_section: Dict[str, Any] = dict(raw.get("processing") or {})
        legacy = [processing_section.pop(key, None) for key in ("output_wkid", "import_wkid", "source_wkid")]
        if any(value is not None for value in legacy):
            warnings.warn(
                "processing.source_wkid/import_wkid/output_wkid are deprecated; use processing.target_wkid instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            if not processing_section.get("target_wkid"):
                processing_section["target_wkid"] = next(value for value in legacy if value)
        processing = _build(ProcessingConfig, processing_section, "processing")

        filters = _build(FilterConfig, raw.get("filters"), "filters", paths=("persistent_exclude_file", "denylist_rules_file"))
        simplification = _build(SimplificationConfig, raw.get("simplification"), "simplification")


        publishing_section = dict(raw.get("publishing") or {})
        agol_section = dict(publishing_section.pop("agol", None) or {})
        if not agol_section.get("org_url"):
            agol_section["org_url"] = "https://www.arcgis.com"
        agol_section.setdefault("username_env", "AGOL_USERNAME")
        agol_section.setdefault("password_env", "AGOL_PASSWORD")
        agol_section.setdefault("target_folder", "SLPK")
        agol = _build(AGOLConfig, agol_section, "publishing.agol")
        policy = _build(PublishingPolicy, publishing_section.pop("policy", None), "publishing.policy")
        publishing = _build(PublishingConfig, dict(publishing_section, agol=agol, policy=policy), "publishing")

        selection_section = dict(raw.get("selection") or {})
        selection_section["host_map"] = {str(k).lower(): str(v) for k, v in (selection_section.get("host_map") or {}).items()}
        selection = _build(SelectionConfig, selection_section, "selection")

        telemetry_section = dict(raw.get("telemetry") or {})
        dsn_env = telemetry_section.get("postgres_dsn_env")
        telemetry_section["postgres_dsn"] = telemetry_section.get("postgres_dsn") or (os.getenv(dsn_env) if dsn_env else None) or None
        telemetry = _build(TelemetryConfig, telemetry_section, "telemetry", paths=("metrics_store",))

        notifications = _build(NotificationConfig, raw.get("notifications"), "notifications", paths=("credentials_file",))
        if notifications.enabled and not notifications.recipients:
            raise ConfigError("notifications.enabled is true but notifications.recipients is empty")

        try:
            naming = NamingConfig.from_dict(raw.get("naming"))
        except (ValueError, TypeError, re.error) as exc:
            raise ConfigError(f"naming: {exc}") from exc

        settings = cls(
            paths=paths,
            processing=processing,
            filters=filters,
            simplification=simplification,
            publishing=publishing,
            telemetry=telemetry,
            notifications=notifications,
            selection=selection,
            naming=naming,
            source_path=source_path,
        )

        paths.ensure_directories()
        if settings.filters.persistent_exclude_file:
            settings.filters.persistent_exclude_file.parent.mkdir(parents=True, exist_ok=True)
        if settings.telemetry.metrics_store:
            settings.telemetry.metrics_store.parent.mkdir(parents=True, exist_ok=True)

        numexpr_limit = settings.processing.numexpr_max_threads
        if numexpr_limit and "NUMEXPR_MAX_THREADS" not in os.environ:
            os.environ["NUMEXPR_MAX_THREADS"] = str(numexpr_limit)

        return settings


class ConfigError(ValueError):
    """Raised for invalid settings, with the offending key in the message."""


_SECTIONS = {"paths", "processing", "filters", "simplification", "publishing", "telemetry", "notifications", "selection", "naming"}


# Options that existed in earlier versions but were never read by the code. They are accepted
# (with a warning) so old settings files keep loading; delete them from your YAML.
_DEPRECATED_OPTIONS: Dict[str, set] = {
    "processing": {"max_queue_size", "allow_overrides", "group_by_tokens", "chunking_strategy", "chunk_size_mb"},
    "simplification": {"enable_multipatch_simplification", "multipatch_tolerance", "truncate_z_precision"},
    "publishing.agol": {"backup_folder", "create_backups", "max_backups_per_item", "popup_hidden_fields"},
    "publishing.policy": {"compare_by", "keep_local_staging", "allow_new_item_on_replace_failure"},
    "telemetry": {"store_processing_stats", "store_publication_stats"},
    "notifications": {"inline_charts"},
}


def _build(cls_: type, section: Optional[Dict[str, Any]], name: str, *, paths: tuple = ()) -> Any:
    """Instantiate a settings dataclass, rejecting unknown keys (typos fail loudly, not silently)."""
    values = dict(section or {})
    deprecated = sorted(set(values) & _DEPRECATED_OPTIONS.get(name, set()))
    if deprecated:
        warnings.warn(f"Ignoring obsolete option(s) in '{name}': {', '.join(deprecated)}", DeprecationWarning, stacklevel=3)
        for key in deprecated:
            values.pop(key)
    allowed = {f.name for f in fields(cls_)}
    unknown = set(values) - allowed
    if unknown:
        raise ConfigError(f"Unknown option(s) in '{name}': {', '.join(sorted(unknown))} (allowed: {', '.join(sorted(allowed))})")
    for key in paths:
        if values.get(key) not in (None, ""):
            values[key] = Path(values[key])
        elif key in values:
            values[key] = None
    for f in fields(cls_):
        if f.name in values and values[f.name] is not None and str(f.type).startswith("List") and isinstance(values[f.name], str):
            values[f.name] = [values[f.name]]
    try:
        return cls_(**values)
    except TypeError as exc:
        raise ConfigError(f"Invalid '{name}' section: {exc}") from exc


_settings_cache: Optional[Settings] = None

# Environment variables that point at the settings file (first match wins).
SETTINGS_ENV_VARS = ("PIPELINE_SETTINGS",)


def default_settings_path() -> Path:
    """Resolve the settings file: ``$PIPELINE_SETTINGS``, else ``src/config/settings.yaml``.

    The repository only ships ``settings.example.yaml``; copy it to ``settings.yaml`` (git-ignored)
    or keep the real file outside the repository and point an environment variable at it.
    """
    for var in SETTINGS_ENV_VARS:
        override = os.environ.get(var)
        if override:
            return Path(override).expanduser()
    local = Path(__file__).with_name("settings.yaml")
    if local.exists():
        return local
    raise ConfigError(
        f"No settings file found. Copy {Path(__file__).with_name('settings.example.yaml')} to {local} "
        f"or set {SETTINGS_ENV_VARS[0]}=<path to your settings.yaml>."
    )


def get_settings() -> Settings:
    global _settings_cache
    if _settings_cache is None:
        _settings_cache = Settings.from_yaml(default_settings_path())
    return _settings_cache


def reset_settings_cache() -> None:
    """Drop the cached settings (tests and tooling that switch configuration at runtime)."""
    global _settings_cache
    _settings_cache = None
