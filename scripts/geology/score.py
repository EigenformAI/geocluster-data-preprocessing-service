"""Score published products, never proposals, prompts or raw responses."""

import json
import re
from collections import Counter


def read_table(root, table):
    source = table["source"]
    bounds = source["bounds"]
    box = bounds["bbox"] if isinstance(bounds, dict) else bounds
    values = {}
    for i, line in enumerate((root / table["typedPath"]).read_text().splitlines(), 1):
        row = json.loads(line)
        if row["index"] != i:
            raise ValueError("Invalid typed row order")
        for j, cell in enumerate(row["cells"], 1):
            if cell["source"] != {"page": 1, "row": i, "column": j}:
                raise ValueError("Invalid typed cell locator")
            values[i, j] = cell.get("value") if cell["type"] == "text" else None
    structure = json.loads((root / table["evidencePaths"]["structure"]).read_text())
    boxes = {}
    for cell in structure["cells"]:
        key = cell["row"], cell["column"]
        if key in boxes:
            raise ValueError("Duplicate cell locator")
        same = (cell["text"] or "").split() == (values.get(key) or "").split()
        boxes[key] = cell["bbox"] if same else None
    if source["page"] != 1 or structure["tableId"] != table["id"] or structure["source"]["page"] != 1:
        raise ValueError("Invalid table provenance")
    return {"id": table["id"], "box": box, "values": values, "boxes": boxes}


def overlap(a, b):
    """Intersection over union in top-left PDF points."""
    if not a or not b:
        return 0
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0
    area = sum((r - l) * (d - t) for l, t, r, d in (a, b))
    return w * h / (area - w * h)


def labels(expected, text):
    folded = " ".join(text.split()).casefold()
    return [s for s in expected if re.search(r"(?<!\w)" + re.escape(s.casefold()) + r"(?!\w)", folded)]


def score_tables(expected, tables):
    # Gold regions are disjoint. No candidate can match two at this threshold.
    unmatched = list(tables)
    counts = {
        "expected": 0,
        "exact": 0,
        "values": 0,
        "missing": 0,
        "wrong": 0,
        "extra": 0,
        "regions": 0,
        "aligned": 0,
        "located": 0,
        "expectedTables": len(expected),
        "missedTables": 0,
    }
    details = []
    for gold in expected:
        best = max(unmatched, key=lambda t: overlap(t["box"], gold["box"]), default=None)
        iou = overlap(best["box"], gold["box"]) if best else 0
        if iou > 0.5:
            unmatched.remove(best)
        else:
            best = {"id": None, "values": {}, "boxes": {}}
            counts["missedTables"] += 1
        want = {
            (r, c): s for r, row in enumerate(gold["rows"], 1) for c, s in enumerate(row, 1) if s is not None
        }
        got = {k: " ".join(v.split()) for k, v in best["values"].items() if v and v.strip()}
        counts["expected"] += len(want)
        counts["values"] += (Counter(want.values()) & Counter(got.values())).total()
        errors = []
        for key in sorted(want.keys() | got.keys()):
            kind = (
                "extra"
                if key not in want
                else "missing"
                if key not in got
                else "wrong"
                if want[key] != got[key]
                else "exact"
            )
            counts[kind] += 1
            if kind != "exact":
                errors.append([*key, kind, want.get(key), got.get(key)])
        checks = []
        for r, c, box in gold["regions"]:
            actual = best["boxes"].get((r, c))
            score = overlap(box, actual)
            counts["regions"] += 1
            counts["aligned"] += score > 0.5
            counts["located"] += score > 0.5 and want[r, c] == got.get((r, c))
            checks.append([r, c, actual, score])
        details.append(
            {"name": gold["name"], "matched": best["id"], "bestIoU": iou, "errors": errors, "regions": checks}
        )
    counts["extraTables"] = len(unmatched)
    counts["extra"] += sum(1 for t in unmatched for v in t["values"].values() if v and v.strip())
    return dict(counts, details=details, unmatched=[t["id"] for t in unmatched])
