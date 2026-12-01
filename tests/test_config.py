from pathlib import Path

import pytest
import yaml

from config import config as config_module
from config.config import NotificationConfig, Settings, get_settings


def _minimal_yaml(tmp_path: Path, processing: dict | None = None, telemetry: dict | None = None) -> Path:
    work = tmp_path / "work"
    data = {
        "paths": {
            "input_ifc_root": str(tmp_path / "in"),
            "working_root": str(work),
            "cache_root": str(work / "cache"),
            "group_workspace": str(work / "groups"),
            "staging_root": str(work / "staging"),
            "logs_root": str(work / "logs"),
        },
        "processing": {"dataset_name": "IFC_Dataset", **(processing or {})},
        "publishing": {"agol": {"org_url": "https://www.arcgis.com"}},
        "telemetry": {"metrics_store": None, **(telemetry or {})},
        "notifications": {"enabled": False},
    }
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_settings_come_from_env_override(settings, test_root):
    assert settings.paths.working_root == test_root / "work"
    assert settings.paths.working_root.exists(), "loader must create the working directories"


def test_prefix_helpers_are_idempotent(settings):
    agol = settings.publishing.agol
    assert agol.apply_item_prefix("STR_BX") == "IFC_STR_BX"
    assert agol.apply_item_prefix("IFC_STR_BX") == "IFC_STR_BX"
    assert agol.apply_folder_prefix("3d_scene_slpk") == "IFC_3d_scene_slpk"


def test_legacy_wkid_keys_fall_back_with_deprecation_warning(tmp_path):
    path = _minimal_yaml(tmp_path, processing={"output_wkid": 25833, "source_wkid": 5105})
    with pytest.warns(DeprecationWarning):
        loaded = Settings.from_yaml(path)
    assert loaded.processing.target_wkid == 25833


def test_default_settings_path_honours_env(monkeypatch, tmp_path):
    custom = tmp_path / "custom.yaml"
    monkeypatch.setenv(config_module.SETTINGS_ENV_VARS[-1], str(custom))
    assert config_module.default_settings_path() == custom
    monkeypatch.delenv(config_module.SETTINGS_ENV_VARS[-1])
    monkeypatch.delenv("PIPELINE_SETTINGS", raising=False)
    local = Path(config_module.__file__).with_name("settings.yaml")
    if local.exists():
        assert config_module.default_settings_path() == local
    else:
        with pytest.raises(config_module.ConfigError, match="settings.example.yaml"):
            config_module.default_settings_path()
    monkeypatch.setenv("PIPELINE_SETTINGS", str(custom))
    assert config_module.default_settings_path() == custom


def test_minimal_config_only_needs_two_paths(tmp_path):
    path = tmp_path / "s.yaml"
    path.write_text(yaml.safe_dump({"paths": {"input_ifc_root": str(tmp_path / "in"), "working_root": str(tmp_path / "w")}}), encoding="utf-8")
    loaded = Settings.from_yaml(path)
    assert loaded.paths.cache_root == tmp_path / "w" / "cache"
    assert loaded.paths.logs_root == tmp_path / "w" / "logs"
    assert loaded.publishing.agol.org_url == "https://www.arcgis.com"
    assert loaded.notifications.recipients == []


@pytest.mark.parametrize(
    "section, value, needle",
    [
        ("processing", {"max_wrokers": 3}, "max_wrokers"),
        ("publishing", {"agol": {"org_url": "x", "sharre_everyone": True}}, "sharre_everyone"),
        ("naming", {"group_templte": "{stem}"}, "group_templte"),
        ("bogus_section", {}, "bogus_section"),
    ],
)
def test_typos_fail_loudly(tmp_path, section, value, needle):
    path = _minimal_yaml(tmp_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data[section] = value
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(config_module.ConfigError, match=needle):
        Settings.from_yaml(path)


def test_agol_sharing_options_are_honoured(tmp_path):
    # Regression: share_everyone/share_org/share_groups/delete_slpk_after_publish were silently dropped.
    path = _minimal_yaml(tmp_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["publishing"]["agol"].update({"share_everyone": False, "share_org": True, "share_groups": ["g1"], "delete_slpk_after_publish": False})
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    agol = Settings.from_yaml(path).publishing.agol
    assert (agol.share_everyone, agol.share_org, agol.share_groups, agol.delete_slpk_after_publish) == (False, True, ["g1"], False)


def test_notifications_enabled_without_recipients_is_an_error(tmp_path):
    path = _minimal_yaml(tmp_path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["notifications"] = {"enabled": True}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(config_module.ConfigError, match="recipients"):
        Settings.from_yaml(path)


def test_example_settings_file_is_valid(monkeypatch, tmp_path):
    example = Path(config_module.__file__).with_name("settings.example.yaml")
    text = example.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    # Point every path into tmp so loading does not create folders on the real disk.
    data["paths"] = {"input_ifc_root": str(tmp_path / "in"), "working_root": str(tmp_path / "w")}
    for key in ("persistent_exclude_file", "denylist_rules_file"):
        if data.get("filters", {}).get(key):
            data["filters"][key] = str(tmp_path / key)
    if data.get("telemetry", {}).get("metrics_store"):
        data["telemetry"]["metrics_store"] = str(tmp_path / "m.db")
    loaded = Settings.from_dict(data)
    assert loaded.naming.group_template


def test_get_settings_is_cached():
    assert get_settings() is get_settings()


def test_sender_password_prefers_env_var(monkeypatch):
    cfg = NotificationConfig(sender_email="bot@example.com", sender_password="inline", sender_password_env="TEST_SMTP_PWD")
    monkeypatch.delenv("TEST_SMTP_PWD", raising=False)
    assert cfg.resolve_sender() == ("bot@example.com", "inline")
    monkeypatch.setenv("TEST_SMTP_PWD", "from-env")
    assert cfg.resolve_sender() == ("bot@example.com", "from-env")


def test_credentials_file_wins_over_everything(tmp_path, monkeypatch):
    creds = tmp_path / "creds.txt"
    creds.write_text("file@example.com\nfile-secret\n", encoding="utf-8")
    monkeypatch.setenv("TEST_SMTP_PWD", "from-env")
    cfg = NotificationConfig(credentials_file=creds, sender_email="x", sender_password="y", sender_password_env="TEST_SMTP_PWD")
    assert cfg.resolve_sender() == ("file@example.com", "file-secret")


def test_postgres_dsn_resolved_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_PG_DSN", "postgresql://u:p@localhost/db")
    loaded = Settings.from_yaml(_minimal_yaml(tmp_path, telemetry={"postgres_dsn_env": "TEST_PG_DSN"}))
    assert loaded.telemetry.postgres_dsn == "postgresql://u:p@localhost/db"

    monkeypatch.delenv("TEST_PG_DSN")
    loaded = Settings.from_yaml(_minimal_yaml(tmp_path, telemetry={"postgres_dsn_env": "TEST_PG_DSN"}))
    assert loaded.telemetry.postgres_dsn is None
