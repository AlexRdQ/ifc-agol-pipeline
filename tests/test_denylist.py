import textwrap

import pytest

from etl.ifc_to_slpk import denylist as denylist_module
from etl.ifc_to_slpk.denylist import EXAMPLE_RULES_PATH, Denylist


@pytest.fixture
def rules_file(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text(
        textwrap.dedent(
            """
            rules:
              - discipline: STR
                designers: [NO, PI]
                conditions: ["a_shared = 1", "b_shared = 2"]
              - discipline: STR
                designers: [NO]
                conditions: ["c_only_no = 3"]
              - discipline: STR
                conditions: ["d_default = 4"]
              - discipline: LAN
                designers: []
                conditions: ["e_lan = 5"]
              - discipline: EMPTY
                designers: [XX]
                conditions: []
            """
        ),
        encoding="utf-8",
    )
    return path


def test_rules_apply_to_exactly_what_they_list(rules_file):
    denylist = Denylist.from_file(rules_file)
    assert denylist.conditions_for("STR", "PI") == ["a_shared = 1", "b_shared = 2", "d_default = 4"]
    assert denylist.conditions_for("STR", "NO") == ["a_shared = 1", "b_shared = 2", "c_only_no = 3", "d_default = 4"]
    assert denylist.conditions_for("STR", "SY") == ["d_default = 4"]  # not listed in the designer-specific rules
    assert denylist.conditions_for("LAN", "ANY") == ["e_lan = 5"]
    assert denylist.conditions_for("ROA", "NO") == []
    assert denylist.conditions_for("EMPTY", "XX") == []


def test_yaml_booleans_are_designer_codes(tmp_path):
    rules = tmp_path / "rules.yaml"
    rules.write_text('rules:\n  - discipline: STR\n    designers: [NO, YES]\n    conditions: ["A = 1"]\n', encoding="utf-8")
    assert Denylist.from_file(rules).rules[0].designers == ["NO", "YES"]


def test_referenced_fields_are_extracted_from_sql_conditions():
    denylist = Denylist(
        [
            denylist_module.DenylistRule(
                discipline="STR",
                designers=[],
                conditions=[
                    "tColor = '255,102,255'",
                    "layerDesignation LIKE '%Sub-base%'",
                    "(textureName = 'T_Asphalt01' AND Name NOT LIKE '%f-veg%' ESCAPE '\\\\')",
                    "UPPER(GEN_B01_Elementnavn_Element_name) LIKE 'MEMBRAN'",
                    "Description IS NULL",
                    "GEN_B01_Elementnavn_Element-name = 'x = y AND z LIKE w'",
                ],
            )
        ]
    )
    assert denylist.referenced_fields() == {
        "tColor",
        "layerDesignation",
        "textureName",
        "Name",
        "GEN_B01_Elementnavn_Element_name",
        "Description",
        "GEN_B01_Elementnavn_Element-name",
    }


def test_missing_file_is_an_error(tmp_path):
    # Regression: a missing rules file used to be logged and ignored, which silently disabled
    # filtering for a whole 19-hour run.
    with pytest.raises(FileNotFoundError):
        Denylist.from_file(tmp_path / "nope.yaml")


def test_unknown_rule_keys_are_rejected(tmp_path):
    rules = tmp_path / "rules.yaml"
    rules.write_text("rules:\n  - discipline: STR\n    designer: [NO]\n    conditions: [\"A = 1\"]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="designer"):
        Denylist.from_file(rules)


def test_bundled_example_rules_load():
    assert EXAMPLE_RULES_PATH.exists(), EXAMPLE_RULES_PATH
    assert len(Denylist.from_file(EXAMPLE_RULES_PATH).rules) > 0


def test_get_denylist_fails_fast_when_configured_file_is_missing(settings):
    configured = settings.filters.denylist_rules_file
    if configured.exists():
        configured.unlink()
    denylist_module.refresh()
    try:
        with pytest.raises(FileNotFoundError, match="denylist_rules_file"):
            denylist_module.get_denylist()
        configured.parent.mkdir(parents=True, exist_ok=True)
        configured.write_text(EXAMPLE_RULES_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        denylist_module.refresh()
        loaded = denylist_module.get_denylist()
        assert len(loaded.rules) > 0
        assert denylist_module.get_denylist() is loaded, "get_denylist caches the instance"
    finally:
        denylist_module.refresh()
