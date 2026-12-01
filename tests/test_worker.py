from etl.ifc_to_slpk.worker import stage_inputs


def test_stage_inputs_puts_the_prj_beside_local_copies(tmp_path):
    src = tmp_path / "share" / "ab"
    src.mkdir(parents=True)
    (src / "9f3c.ifc").write_bytes(b"ISO-10303-21;")
    local = stage_inputs([str(src / "9f3c.ifc")], tmp_path / "stage", "esri_CAD.prj", "PROJCS[...]")
    assert local == [str(tmp_path / "stage" / "9f3c.ifc")]  # same stem: DocName still maps to the IFC
    assert (tmp_path / "stage" / "esri_CAD.prj").read_text(encoding="utf-8") == "PROJCS[...]"
    assert (tmp_path / "stage" / "9f3c.ifc").read_bytes() == b"ISO-10303-21;"
