from etl.ifc_to_slpk.worker import stage_inputs


def test_stage_inputs_puts_the_prj_beside_local_copies(tmp_path):
    src = tmp_path / "share" / "ab"
    src.mkdir(parents=True)
    (src / "9f3c.ifc").write_bytes(b"ISO-10303-21;")
    local = stage_inputs([str(src / "9f3c.ifc")], tmp_path / "stage", "esri_CAD.prj", "PROJCS[...]")
    assert local == [str(tmp_path / "stage" / "9f3c.ifc")]  # same stem: DocName still maps to the IFC
    assert (tmp_path / "stage" / "esri_CAD.prj").read_text(encoding="utf-8") == "PROJCS[...]"
    assert (tmp_path / "stage" / "9f3c.ifc").read_bytes() == b"ISO-10303-21;"


def test_drop_misplaced_counts_rows_per_ifc():
    from contextlib import contextmanager
    from types import SimpleNamespace

    from etl.ifc_to_slpk.worker import drop_misplaced

    rows = {"Walls": [("a.ifc", (10.0, 6700000.0)), ("b.ifc", (-574802.0, 1279812.0)), ("b.ifc", (None, None))]}
    kept = {}

    class Cursor:
        def __init__(self, fc):
            self.fc, self.rows, self.i = fc, rows[fc], -1
            kept[fc] = list(self.rows)

        def __iter__(self):
            for self.i, row in enumerate(self.rows):
                yield row

        def deleteRow(self):
            kept[self.fc].remove(self.rows[self.i])

    @contextmanager
    def update_cursor(path, fields):
        yield Cursor(path.rsplit("/", 1)[1])

    arcpy = SimpleNamespace(env=SimpleNamespace(workspace=None), ListFeatureClasses=lambda: ["Walls"],
                            ListFields=lambda p: [SimpleNamespace(name="FileName")],
                            da=SimpleNamespace(UpdateCursor=update_cursor))
    from pathlib import Path
    assert drop_misplaced(arcpy, Path("C:/c.gdb"), "D", [-150000, 6600000, 100000, 6850000]) == {"b.ifc": 2}
    assert kept["Walls"] == [("a.ifc", (10.0, 6700000.0))]
