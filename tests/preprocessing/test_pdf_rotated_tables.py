import csv
import json

import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from preprocessing.contracts import default_profile
from preprocessing.formats.pdf import PDFAdapter
from preprocessing.results import validate_table_evidence

ROWS = [
    ["Profile ID", "Offset (m)", "Limit"],
    ["AB-001", "-12.340", "<0.02"],
    ["AB-002", "+5.0", ""],
    ["AB-003", "-12.340", "0"],
]
X = [30, 150, 240, 310]
Y = [40, 74, 98, 124, 154]
WIDTH, HEIGHT = 420, 300


def source(tmp_path, *, page_rotation=180, turn_table=False, mixed=False):
    path = tmp_path / "grid.pdf"
    pdf = canvas.Canvas(str(path), pagesize=(WIDTH, HEIGHT))
    pdf.setPageRotation(page_rotation)
    pdf.drawString(30, 280, "Outside the grid")
    if turn_table:
        pdf.translate(WIDTH, HEIGHT)
        pdf.rotate(180)
    for x in X:
        pdf.line(x, HEIGHT - Y[0], x, HEIGHT - Y[-1])
    for y in Y:
        pdf.line(X[0], HEIGHT - y, X[-1], HEIGHT - y)
    # One glyph expands to two letters. Reversing extracted strings corrupts it.
    pdfmetrics.registerFont(TTFont("Vera", "Vera.ttf"))
    pdf.setFont("Vera", 10)
    for r, row in enumerate(ROWS):
        for c, value in enumerate(row):
            pdf.saveState()
            pdf.translate(X[c] + 8, HEIGHT - Y[r] - 17)
            if mixed and (r, c) == (1, 0):
                pdf.translate(60, 7)
                pdf.rotate(180)
            pdf.drawString(0, 0, value.replace("fi", "\ufb01"))
            pdf.restoreState()
    pdf.showPage()
    pdf.save()
    return {"path": str(path)}


class Confirmation:
    def __init__(self):
        self.calls = []

    def model(self, operation, refs):
        self.calls.append(operation)
        return {"text": json.dumps({
            "tablePresent": True, "rowCount": len(ROWS), "columnCount": len(ROWS[0]),
            "cells": [{"row": r, "column": c, "text": value}
                      for r, row in enumerate(ROWS, 1) for c, value in enumerate(row, 1)],
        })}


def extract(snapshot, output, context, **options):
    profile = default_profile()
    profile["options"]["tableRecovery"].update(options)
    result = PDFAdapter().extract(snapshot, profile, output, context)
    validate_table_evidence(output, result)
    table, = result["tables"]
    structure = json.loads((output / table["evidencePaths"]["structure"]).read_text())
    return table, structure


@pytest.mark.parametrize("page_rotation,turn_table,upside_down", [
    (180, False, True), (0, True, True), (180, True, False), (0, False, False),
])
def test_native_grid_preserves_values_and_physical_cells(tmp_path, page_rotation, turn_table, upside_down):
    output = tmp_path / "products"
    context = Confirmation()
    snapshot = source(tmp_path, page_rotation=page_rotation, turn_table=turn_table)
    table, structure = extract(snapshot, output, context, vision="on-demand")
    assert context.calls == []
    assert table["confirmation"]["state"] == "not_checked"
    with (output / table["csvPath"]).open(newline="") as stream:
        assert list(csv.reader(stream)) == ROWS
    assert structure["selectedRows"] == ROWS
    words = {w["id"]: w for w in json.loads((output / "text/page_0001.json").read_text())["words"]}
    assert len(structure["cells"]) == 12
    for cell in structure["cells"]:
        r, c = cell["row"] - 1, cell["column"] - 1
        assert cell["text"] == ROWS[r][c]
        box = [X[c], Y[r], X[c + 1], Y[r + 1]]
        assert cell["uprightBBox"] == box
        if upside_down:
            box = [WIDTH - X[c + 1], HEIGHT - Y[r + 1], WIDTH - X[c], HEIGHT - Y[r]]
        assert cell["bbox"] == box
        backing = [words[key] for key in cell["wordIds"]]
        assert sorted(w["text"] for w in backing) == sorted(ROWS[r][c].split())
        for word in backing:
            left, top, right, bottom = word["bbox"]
            assert box[0] <= left < right <= box[2] and box[1] <= top < bottom <= box[3]


def test_default_confirms_upright_grid_independently(tmp_path):
    context = Confirmation()
    table, structure = extract(source(tmp_path), tmp_path / "products", context)
    assert table["confirmation"] == {"state": "agreed", "basis": "native-vision"}
    call, = context.calls
    assert call["kind"] == "table-confirmation"
    assert call["sourceUnit"]["orientation"] == 180
    assert "AB-001" not in call["prompt"] and "-12.340" not in call["prompt"]
    assert structure["selectedRows"] == ROWS
    assert all(cell["bbox"] for cell in structure["cells"])


def test_scout_crop_does_not_undo_the_native_reading_direction(tmp_path):
    class Scout(Confirmation):
        def model(self, operation, refs):
            if operation["kind"] == "table-scout":
                box = [110 / WIDTH, 146 / HEIGHT, 390 / WIDTH, 260 / HEIGHT]
                return {"text": json.dumps({"tables": [{"bounds": [1000 * v for v in box], "orientation": 0}]})}
            return super().model(operation, refs)

    table, structure = extract(source(tmp_path), tmp_path / "products", Scout(), forcePages=[1])
    assert table["confirmation"] == {"state": "agreed", "basis": "native-vision"}
    assert structure["selectedRows"] == ROWS


def test_mixed_directions_do_not_rotate_the_grid(tmp_path):
    _, structure = extract(source(tmp_path, mixed=True), tmp_path / "products", Confirmation(), vision="off")
    assert structure["uprightGeometry"]["orientation"] == 0
    assert structure["selectedRows"][0][0] == "0"
    assert structure["selectedRows"][2][2] == "AB-001"
