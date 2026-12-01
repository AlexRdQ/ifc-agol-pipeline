"""Pure helpers of the AGOL publisher (no network)."""
import types
from unittest.mock import patch

import pytest

from utils.agol_publisher import AGOLPublisher, is_transient, resolve_result, swap_references


class HttpError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


@pytest.mark.parametrize("exc, transient", [
    (HttpError(429), True), (HttpError(503), True), (HttpError(404), False),
    (RuntimeError("read timed out"), True), (RuntimeError("Too Many Requests"), True), (ValueError("bad payload"), False)])
def test_is_transient(exc, transient):
    assert is_transient(exc) is transient


def test_retry_retries_transient_errors_only(settings):
    pub = AGOLPublisher(settings)
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise HttpError(429)
        return "ok"

    def permanent():
        raise HttpError(404)

    with patch("utils.agol_publisher.time.sleep") as sleep:
        assert pub.retry(flaky) == "ok"
        assert sleep.call_count == 2
        with pytest.raises(HttpError):
            pub.retry(permanent)
        assert sleep.call_count == 2


OLD = "a" * 32
NEW = "b" * 32
OLD_URL = "https://tiles.arcgis.com/x/arcgis/rest/services/Old/SceneServer"
NEW_URL = "https://tiles.arcgis.com/x/arcgis/rest/services/New/SceneServer"


def test_swap_references_rewrites_ids_and_urls_everywhere():
    payload = {"operationalLayers": [{"itemId": OLD, "url": OLD_URL + "/",
                                      "layers": [{"serviceItemId": OLD, "url": OLD_URL.replace("https", "http") + "/layers/0"}],
                                      "popup": f"https://www.arcgis.com/home/item.html?id={OLD}"}]}
    assert swap_references(payload, old_id=OLD, old_url=OLD_URL, new_id=NEW, new_url=NEW_URL)
    layer = payload["operationalLayers"][0]
    assert layer["itemId"] == NEW and layer["url"] == NEW_URL
    assert layer["layers"][0] == {"serviceItemId": NEW, "url": NEW_URL + "/layers/0"}
    assert layer["popup"].endswith(NEW)


def test_swap_references_noop():
    payload = {"operationalLayers": [{"itemId": "c" * 32, "url": "https://elsewhere/SceneServer"}]}
    assert not swap_references(payload, old_id=OLD, old_url=OLD_URL, new_id=NEW, new_url=NEW_URL)


def test_resolve_result_unwraps_futures_and_jobs():
    item = types.SimpleNamespace(publish=lambda: None)
    future = types.SimpleNamespace(result=lambda: types.SimpleNamespace(item=item))
    assert resolve_result(future) is item
    assert resolve_result(None) is None


def _scene():
    return [{"title": "Basemaps", "layerType": "GroupLayer", "layers": [{"title": "Ortho", "itemId": "o" * 32}]},
            {"title": "GEO", "layerType": "GroupLayer", "layers": [
                {"id": "a", "title": "IFC_GEO_DE", "itemId": "1" * 32, "layerType": "ArcGISSceneServiceLayer",
                 "url": "https://h/a/SceneServer/layers/0", "visibility": False, "opacity": 0.8},
                {"id": "b", "title": "IFC_GEO_EXC_FS", "itemId": "2" * 32, "layerType": "ArcGISSceneServiceLayer",
                 "url": "https://h/b/SceneServer/layers/0", "visibility": True}]},
            {"title": "STR", "layerType": "GroupLayer", "layers": [
                {"id": "d", "title": "IFC_STR_DE", "itemId": "4" * 32, "layerType": "ArcGISSceneServiceLayer"},
                {"id": "c", "title": "IFC_STR_CN", "itemId": "3" * 32, "layerType": "ArcGISSceneServiceLayer"}]},
            {"title": "Roads 2D", "layerType": "GroupLayer", "layers": [{"title": "Centerlines", "itemId": "r" * 32}]}]


def test_new_layer_goes_next_to_its_discipline():
    from utils.scene_layout import ensure_layer

    layers = _scene()
    assert ensure_layer(layers, "IFC_GEO_FS", "9" * 32, "https://h/n/SceneServer", 2) == "IFC_GEO_DE"
    geo = layers[1]["layers"]
    added = geo[1]
    assert [x["title"] for x in geo] == ["IFC_GEO_DE", "IFC_GEO_FS", "IFC_GEO_EXC_FS"]
    assert added["itemId"] == "9" * 32 and added["url"] == "https://h/n/SceneServer/layers/0"
    assert added["visibility"] is False and added["opacity"] == 0.8
    assert ensure_layer(layers, "IFC_GEO_FS", "9" * 32, "https://h/n/SceneServer", 2) is None  # idempotent


def test_new_discipline_gets_its_own_group_after_the_discipline_groups():
    from utils.scene_layout import ensure_layer

    layers = _scene()
    assert ensure_layer(layers, "IFC_WSS_CN", "8" * 32, "https://h/w/SceneServer", 2) is None  # no group requested
    assert ensure_layer(layers, "IFC_WSS_CN", "8" * 32, "https://h/w/SceneServer", 2, new_group_title="WSS") == "WSS"
    assert [g["title"] for g in layers] == ["Basemaps", "GEO", "STR", "WSS", "Roads 2D"]
    assert layers[3]["layers"][0]["title"] == "IFC_WSS_CN"


def test_sort_and_misplaced():
    from utils.scene_layout import misplaced_layers, sort_pipeline_layers

    layers = _scene()
    layers[1]["layers"].append({"title": "IFC_STR_AC", "itemId": "5" * 32})  # a STR layer in the GEO group
    is_pipe = lambda t: t.startswith("IFC_")  # noqa: E731
    assert sort_pipeline_layers(layers, is_pipe) is True
    assert [x["title"] for x in layers[2]["layers"]] == ["IFC_STR_CN", "IFC_STR_DE"]
    assert sort_pipeline_layers(layers, is_pipe) is False
    assert misplaced_layers(layers, is_pipe, 2) == ["IFC_STR_AC is in GEO, its siblings in STR"]


def test_group_named_after_a_title_token_is_not_misplaced():
    from utils.scene_layout import misplaced_layers

    layers = [{"title": "STR", "layerType": "GroupLayer", "layers": [{"title": "IFC_STR_CN", "itemId": "1" * 32},
                                                                   {"title": "IFC_STR_AC", "itemId": "2" * 32}]},
              {"title": "TUN", "layerType": "GroupLayer", "layers": [{"title": "IFC_STR_TUN_AC", "itemId": "3" * 32}]}]
    assert misplaced_layers(layers, lambda t: t.startswith("IFC_"), 2) == []


def test_concurrent_rewires_of_the_same_scene_keep_both_changes(settings):
    import threading
    import time

    scene = {"operationalLayers": [{"itemId": "a" * 32}, {"itemId": "b" * 32}]}

    class Dep:
        id, title = "w" * 32, "scene"

        def get_data(self):
            data = __import__("copy").deepcopy(scene)
            time.sleep(0.05)  # widen the read-modify-write window
            return data

        def update(self, data):
            scene.clear()
            scene.update(data)

    pub = AGOLPublisher(settings)
    old_new = [("a" * 32, "c" * 32), ("b" * 32, "d" * 32)]
    threads = [threading.Thread(target=pub.rewire, args=([Dep()], types.SimpleNamespace(id=o, url=""),
                                                         types.SimpleNamespace(id=n, url=""))) for o, n in old_new]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert [layer["itemId"] for layer in scene["operationalLayers"]] == ["c" * 32, "d" * 32]


def test_popups_disabled_and_copied_from_sibling():
    from utils.scene_layout import disable_popups, ensure_layer

    layers = _scene()
    layers[1]["layers"][0]["disablePopup"] = True
    ensure_layer(layers, "IFC_GEO_FS", "9" * 32, "https://h/n/SceneServer", 2)
    assert layers[1]["layers"][1]["disablePopup"] is True  # copied from its sibling
    changed = disable_popups(layers, lambda t: t.startswith("IFC_"))
    assert "IFC_GEO_EXC_FS" in changed and "Ortho" not in changed
    assert disable_popups(layers, lambda t: t.startswith("IFC_")) == []
