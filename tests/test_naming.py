import pytest

from etl.ifc_to_slpk.naming import group_identifier, parse_ifc_name


@pytest.mark.parametrize(
    "name, designer, discipline, group",
    [
        ("PRJ_CN_08_3DM_STR_SDR_151303_ConcretePortal.ifc", "CN", "STR", "STR_CN"),
        ("PRJ_AC_03_3DM_STR_BRG_010202_PTBridge.ifc", "AC", "STR_BRG", "STR_BRG_AC"),
        ("PRJ_AC_11_3DM_STR_TUN_000001_Tunnel.ifc", "AC", "STR_TUN", "STR_TUN_AC"),
        ("PRJ_BX_03_3DM_GEO_EXC_030701_TrenchWSS.ifc", "BX", "GEO_EXC", "GEO_EXC_BX"),
        # GEO only combines with EXC; STR only with TUN/BRG
        ("PRJ_CN_08_3DM_GEO_TUN_000001_Rock.ifc", "CN", "GEO", "GEO_CN"),
        ("PRJ_CN_08_3DM_ROA_EXC_000001_Road.ifc", "CN", "ROA", "ROA_CN"),
        # not enough tokens -> UNK
        ("weird.ifc", "UNK", "UNK", "UNK_UNK"),
    ],
)
def test_parse_and_group(name, designer, discipline, group):
    tokens = parse_ifc_name(name)
    assert tokens.designer == designer
    assert tokens.discipline == discipline
    assert group_identifier(name, tokens) == group
    # group_identifier must be able to parse on its own as well
    assert group_identifier(name) == group


def test_regex_convention_and_custom_template():
    from etl.ifc_to_slpk.naming import NamingConfig

    naming = NamingConfig.from_dict({
        "pattern": r"^(?P<project>[A-Z0-9]+)-(?P<discipline>[A-Z]{2,3})-(?P<designer>[A-Z]+)",
        "group_template": "{project}/{discipline}",
        "compound_disciplines": {},
    })
    tokens = parse_ifc_name("P100-ARC-ACME-L01.ifc", naming)
    assert (tokens.discipline, tokens.designer, tokens.values["project"]) == ("ARC", "ACME", "P100")
    # characters that are unsafe in file names / AGOL titles are replaced
    assert group_identifier("P100-ARC-ACME-L01.ifc", tokens, naming) == "P100_ARC"


def test_template_can_use_stem_parent_and_unknown_tokens():
    from etl.ifc_to_slpk.naming import NamingConfig

    naming = NamingConfig.from_dict({"group_template": "{parent}-{nope}", "fields": {}})
    assert group_identifier("a.ifc", naming=naming, parent="Bridge 2") == "Bridge_2-UNK"
    assert group_identifier("model_v3.ifc", naming=NamingConfig.from_dict({"group_template": "{stem}"})) == "model_v3"


def test_extension_is_not_part_of_the_last_token():
    # Regression: the old split kept ".ifc" on the last token ("STR.ifc").
    assert parse_ifc_name("PRJ_CN_08_3DM_STR.ifc").discipline == "STR"


def test_sub_discipline_is_only_kept_when_known():
    assert parse_ifc_name("PRJ_AC_03_3DM_STR_BRG_x.ifc").sub_discipline == "BRG"
    assert parse_ifc_name("PRJ_AC_03_3DM_STR_SDR_x.ifc").sub_discipline is None
