import pytest

from scripts.geology.score import labels, score_tables

BOX = [0, 0, 40, 10]
LEFT = [0, 0, 20, 10]
RIGHT = [20, 0, 40, 10]
GOLD = {"name": "limits", "box": BOX, "rows": [["0.10", "0.10"]], "regions": [[1, 1, LEFT], [1, 2, RIGHT]]}


def table(a="0.10", b="0.10", box=BOX):
    return {"box": box, "id": "t", "values": {(1, 1): a, (1, 2): b}, "boxes": {(1, 1): LEFT, (1, 2): RIGHT}}


def test_identical_values_do_not_mask_displaced_or_missing_evidence():
    good = table()
    assert score_tables([GOLD], [good])["located"] == 2
    good["boxes"] = {(1, 1): RIGHT, (1, 2): LEFT}
    swapped = score_tables([GOLD], [good])
    assert swapped["exact"] == 2 and swapped["located"] == 0
    good["boxes"] = {(1, 1): BOX}
    assert score_tables([GOLD], [good])["located"] == 0


@pytest.mark.parametrize("bad", ["0.1", "0.100", "<0.10", "1.0", "0,10"])
def test_same_number_or_qualifier_change_is_not_exact(bad):
    result = score_tables([GOLD], [table(bad, None)])
    assert result["exact"] == 0 and result["missing"] == result["wrong"] == 1
    assert result["aligned"] == 2 and result["located"] == 0


def test_one_to_one_geometry_matching_charges_omissions_duplicates_and_negatives():
    missing = score_tables([GOLD], [])
    assert missing["missing"] == 2 and missing["missedTables"] == 1
    wrong_place = score_tables([GOLD], [table(box=[0, 20, 40, 30])])
    assert wrong_place["missing"] == wrong_place["extra"] == 2
    double = score_tables([GOLD], [table(), dict(table(), id="other")])
    assert double["exact"] == 2 and double["extraTables"] == 1 and double["extra"] == 2
    negative = score_tables([], [table()])
    assert negative["expected"] == 0 and negative["extraTables"] == 1


def test_multiset_value_credit_is_bounded_and_separate_from_grid_position():
    expected = dict(GOLD, rows=[["1", "2"]])
    displaced = score_tables([expected], [table("2", "1")])
    assert displaced["values"] == 2 and displaced["exact"] == 0
    assert score_tables([expected], [table("1", "1")])["values"] == 1


def test_label_boundaries_and_whitespace():
    assert labels(["SMT1", "SMT10", "0.5", "Geologic map units"], "SMT10 10.5 geologic map\nunits") == [
        "SMT10",
        "Geologic map units",
    ]


def test_cache_is_offline_and_fail_closed(tmp_path, monkeypatch):
    from scripts.geology.__main__ import prepare

    def unexpected_network(*args, **kwargs):
        pytest.fail("replay must be offline")

    monkeypatch.setattr("urllib.request.urlopen", unexpected_network)
    with pytest.raises(FileNotFoundError):
        prepare(tmp_path, fetch=False)
    (tmp_path / "riverton.pdf").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum"):
        prepare(tmp_path, fetch=True)


def test_regressions_including_disappearing_scans_fail_the_gate():
    from scripts.geology.__main__ import violations

    limits = {"min": {"located": 1, "textHits": 2}, "max": {"extraTables": 0, "ocrCalls": 2}}
    scores = {"located": 1, "textHits": 2, "extraTables": 0, "ocrCalls": 1}
    assert not violations(scores, limits)
    for key, value in {"located": 0, "textHits": 0, "extraTables": 1, "ocrCalls": 3}.items():
        assert violations(scores | {key: value}, limits)


def test_distinguish_stored_images_from_reads_and_check_map_render(tmp_path):
    from PIL import Image

    from scripts.geology.__main__ import digest, evaluate

    original = Image.new("RGB", (80, 20), "blue")
    original.save(tmp_path / "map.png")
    (tmp_path / "text").mkdir()
    (tmp_path / "text/pages.jsonl").write_text(
        '{"outcome":"succeeded","ocrStatus":"succeeded","ocrPath":"text/map.txt"}\n'
    )
    (tmp_path / "text/map.txt").write_text("Map 3")
    case = {"kind": "scan", "text": ["Map 3"], "tables": [], "figure": BOX}
    call = {
        "kind": "page-ocr",
        "size": original.size,
        "pixels": 1600,
        "sha256": digest(original.tobytes()),
        "textSha256": digest(b"Map 3"),
        "seconds": 0.1,
    }
    calls = [call, dict(call, kind="figure-ocr")]
    manifest = {
        "outcome": "succeeded",
        "tables": [],
        "findings": [],
        "products": [{"mediaType": "image/png", "bytes": 42}],
        "figures": [{"imagePath": "map.png", "source": {"bounds": {"bbox": LEFT}}}],
    }
    metrics = evaluate(case, tmp_path, manifest, calls, 1, original)["metrics"]
    assert metrics["covered"] == 0 and metrics["extraFigures"] == 1
    assert metrics["ocrCalls"] == 2 and metrics["duplicateReads"] == 1
    assert metrics["imageProducts"] == 1 and metrics["imageBytes"] == 42
    manifest["figures"][0]["source"]["bounds"]["bbox"] = BOX
    result = evaluate(case, tmp_path, manifest, calls, 1, original)
    assert result["metrics"]["covered"] == 1 and not result["issues"]
    assert evaluate(case, tmp_path, manifest, calls[1:], 1, original)["issues"]
    assert evaluate(case, tmp_path, manifest, [dict(call, sha256="other")], 1, original)["issues"]
    assert evaluate(case, tmp_path, manifest, [dict(call, textSha256="other")], 1, original)["issues"]
    Image.new("RGB", (80, 20), "white").save(tmp_path / "map.png")
    assert evaluate(case, tmp_path, manifest, calls, 1, original)["metrics"]["covered"] == 0


def test_typed_line_wrapping_does_not_invalidate_cell_location(tmp_path):
    import json

    from scripts.geology.score import read_table

    cell = {"type": "text", "value": "50\nmg/kg", "source": {"page": 1, "row": 1, "column": 1}}
    (tmp_path / "typed").write_text(json.dumps({"index": 1, "cells": [cell]}))
    (tmp_path / "structure").write_text(
        json.dumps(
            {
                "source": {"page": 1},
                "tableId": "t",
                "cells": [{"row": 1, "column": 1, "text": "50 mg/kg", "bbox": BOX}],
            }
        )
    )
    table = {
        "source": {"bounds": BOX, "page": 1},
        "typedPath": "typed",
        "evidencePaths": {"structure": "structure"},
        "id": "t",
    }
    expected = dict(GOLD, rows=[["50 mg/kg"]], regions=[[1, 1, BOX]])
    assert score_tables([expected], [read_table(tmp_path, table)])["located"] == 1
