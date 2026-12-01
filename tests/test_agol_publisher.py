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
                {"id": "c", "title": "IFC_STR_CN", "itemId": "3" * 32, "layerType": "ArcGISSceneServiceLayer"}]}]


def test_new_layer_goes_next_to_its_discipline():
    from utils.agol_publisher import insert_next_to_sibling

    layers = _scene()
    assert insert_next_to_sibling(layers, "IFC_GEO_FS", "9" * 32, "https://h/n/SceneServer") == "IFC_GEO_DE"
    geo = layers[1]["layers"]
    added = geo[1]
    assert [x["title"] for x in geo] == ["IFC_GEO_DE", "IFC_GEO_FS", "IFC_GEO_EXC_FS"]
    assert added["itemId"] == "9" * 32 and added["url"] == "https://h/n/SceneServer/layers/0"
    assert added["visibility"] is False and added["opacity"] == 0.8 and added["layerType"] == "ArcGISSceneServiceLayer"
    # idempotent: the item is already there
    assert insert_next_to_sibling(layers, "IFC_GEO_FS", "9" * 32, "https://h/n/SceneServer") is None


def test_no_sibling_means_no_change():
    from utils.agol_publisher import insert_next_to_sibling

    layers = _scene()
    before = repr(layers)
    assert insert_next_to_sibling(layers, "IFC_WSS_CN", "8" * 32, "https://h/w/SceneServer") is None  # only "DF" shared
    assert repr(layers) == before
