from utils.agol_index import WebContentIndex, normalize_url
from utils.agol_verifier import find_orphans, find_title_link_mismatches, summarize_folder

SCENE_A = "a" * 32
SCENE_B = "b" * 32
URL_A = "https://tiles.arcgis.com/x/arcgis/rest/services/IFC_STR_CN/SceneServer"


def _index(payloads):
    index = WebContentIndex(fetch_data=lambda item_id: payloads[item_id])
    index.add_many([{"id": k, "title": f"web {k}", "owner": "me", "type": "Web Scene"} for k in payloads], workers=2)
    return index


def test_referencing_by_item_id_and_by_url_prefix():
    index = _index({
        "w1": {"operationalLayers": [{"itemId": SCENE_A, "title": "IFC_STR_CN"}]},
        "w2": {"operationalLayers": [{"url": URL_A.replace("https", "http") + "/layers/0", "title": "x"}]},
        "w3": {"operationalLayers": [{"itemId": SCENE_B}]},
    })
    assert sorted(index.referencing(SCENE_A, URL_A)) == ["w1", "w2"]
    assert index.referencing(SCENE_B) == ["w3"]
    assert index.referencing("c" * 32) == []


def test_update_refreshes_references():
    index = _index({"w1": {"layers": [{"itemId": SCENE_A}]}})
    index.update("w1", {"layers": [{"itemId": SCENE_B}]})
    assert index.referencing(SCENE_A) == []
    assert index.referencing(SCENE_B) == ["w1"]


def test_unreadable_items_are_skipped():
    def fetch(item_id):
        raise RuntimeError("403")

    index = WebContentIndex(fetch)
    index.add_many([{"id": "w1"}])
    assert len(index) == 0


def test_normalize_url():
    assert normalize_url("HTTP://Host/Path/") == "https://host/path"


def test_summarize_folder():
    scenes = [{"id": "1", "title": "IFC_A"}, {"id": "2", "title": "IFC_A"}, {"id": "3", "title": "IFC_X"}]
    out = summarize_folder(["IFC_A", "IFC_B"], scenes)
    assert out["missing"] == ["IFC_B"] and out["duplicates"] == ["IFC_A"] and out["extras"] == ["IFC_X"]
    assert out["ok"] is False


def test_orphans_and_title_link_mismatches():
    scenes = [{"id": SCENE_A, "title": "IFC_STR_CN", "url": URL_A, "created": 2},
              {"id": SCENE_B, "title": "IFC_LONELY", "url": "https://h/s2/SceneServer", "created": 1}]
    index = _index({
        "w1": {"operationalLayers": [{"itemId": SCENE_A, "title": "IFC_STR_CN"}]},
        "w2": {"operationalLayers": [{"itemId": "d" * 32, "title": "IFC_STR_CN"}]},  # stale link
    })
    orphans = find_orphans(scenes, index)
    assert orphans == {"linked_count": 1, "orphans": ["IFC_LONELY"]}
    mis = find_title_link_mismatches(["IFC_STR_CN"], scenes, index)
    assert mis["mismatched"] == 1 and mis["details"][0]["id"] == "w2"


def test_mismatch_check_survives_non_text_titles():
    # Regression: a layer whose "title" is an object crashed the old check, which then reported 0.
    scenes = [{"id": SCENE_A, "title": "IFC_STR_CN", "url": URL_A}]
    index = _index({"w1": {"operationalLayers": [{"title": {"text": "x"}}, {"itemId": "e" * 32, "title": "IFC_STR_CN"}]}})
    assert find_title_link_mismatches(["IFC_STR_CN"], scenes, index)["mismatched"] == 1
