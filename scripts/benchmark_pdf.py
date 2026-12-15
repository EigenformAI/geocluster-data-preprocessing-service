"""Generate deterministic PDFs and publish real manifests with an offline model."""

import argparse
import hashlib
import json
import statistics
import time
from collections import Counter
from pathlib import Path

from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from preprocessing.contracts import default_profile
from preprocessing.formats.pdf import PDFAdapter
from preprocessing.indexes import build_indexes
from preprocessing.results import make_manifest

ROWS = [["Station", "Depth (m)", "Grade"], ["A-001", "0", "1.2300"],
        ["A-002", "25", "<0.01"], ["A-003", "50", "-"]]
LOG = [["Sample", "Interval (m)", "Cu (ppm)"]] + [
    [f"RC-{i:03d}", f"{i - 1}.00-{i}.00", "<0.05" if i % 4 == 0 else f"{7 * i}.20"] for i in range(1, 15)]
MAP_TEXT = "Traverse map\nN\nFault\nScale 1:25000"
CASES = ("survey", "form", "mixed", "prose", "scan", "log", "map", "map-table", "inset", "textless")


def fixture(path):
    case = path.stem
    pdf = canvas.Canvas(str(path), pagesize=(600, 800), invariant=True)
    if case in {"scan", "log", "map", "map-table", "inset", "textless"}:
        image = Image.new("RGB", (600, 800), "white")
        draw = ImageDraw.Draw(image)
        if case in {"scan", "log", "map-table"}:
            draw.text((30, 40), "Drill log" if case == "log" else "Station readings", fill="black", font_size=24)
            for i, row in enumerate(LOG if case == "log" else ROWS):
                for j, text in enumerate(row):
                    draw.text((45 + 160 * j, 110 + 40 * i), text, fill="black", font_size=18)
        if case in {"map", "map-table", "inset", "textless"}:
            draw.polygon([(60, 380), (510, 330), (440, 690), (100, 725)], fill="#d4edcc", outline="black")
            draw.line([(80, 430), (180, 500), (350, 580), (480, 620)], fill="#982a00", width=5)
            draw.line([(520, 380), (520, 335), (515, 342)], fill="black", width=3)
            if case != "textless":
                for at, label in zip([(60, 290), (510, 310), (270, 520), (300, 740)], MAP_TEXT.splitlines()):
                    draw.text(at, label, fill="black", font_size=20)
        inset = 30 if case == "inset" else 0
        pdf.drawImage(ImageReader(image), inset, inset, 600 - 2 * inset, 800 - 2 * inset)
        image.close()
    else:
        pdf.setFont("Helvetica-Bold", 18)
        pdf.drawString(40, 750, "North Ridge | Field survey")
        pdf.setFont("Helvetica", 12)
        pdf.drawString(40, 720, "Station readings from the April traverse. Depth is measured from the surface.")
        if case in {"survey", "mixed"}:
            pdf.grid([40, 200, 360, 520], range(540, 701, 40))
            for i, row in enumerate(ROWS):
                for j, text in enumerate(row):
                    pdf.drawString(48 + j * 160, 675 - i * 40, text)
        if case in {"form", "mixed"}:
            pdf.drawString(40, 490, "Additional observations")
            for i in range(4):
                pdf.grid(range(40, 521, 80), [420 - i * 80, 450 - i * 80, 480 - i * 80])
            for x in (40, 440):
                pdf.drawImage(ImageReader(Image.new("RGB", (80, 40), "white")), x, 45, 80, 40)
        if case == "prose":
            pdf.line(40, 740, 520, 740)
            for i in range(32):
                pdf.drawString(40, 690 - i * 18, "The traverse followed the ridge to the southern limit of the survey area.")
    pdf.showPage()
    pdf.save()


class OfflineModel:
    """Scripted reference answers, independent of the parser's proposed rows."""

    def __init__(self, latency, case):
        self.calls = Counter()
        self.latency = latency
        self.case = case

    def model(self, operation, refs):
        kind = operation["kind"]
        self.calls[kind] += 1
        if self.latency:
            time.sleep(self.latency)
        rows = LOG if self.case == "log" else ROWS
        heading = "Drill log" if self.case == "log" else "Station readings"
        sheet = heading + "\n" + "\n".join(" ".join(row) for row in rows)
        if kind == "page-ocr":
            if self.case in {"map", "inset", "textless"}:
                response = {"text": "" if self.case == "textless" else "Traverse map", "tables": []}
            else:
                # Deliberately miss the lower map on the composite page.
                bottom = 875 if self.case == "log" else 325
                response = {"text": sheet, "tables": [{"bounds": [67, 125, 867, bottom], "rows": rows}]}
        elif kind == "table-scout":
            response = {"tables": []}
        elif kind == "figure-ocr":
            response = {"text": {"scan": "Station readings", "log": sheet, "map": MAP_TEXT,
                                 "map-table": sheet + "\n" + MAP_TEXT, "inset": MAP_TEXT}.get(self.case, "")}
        elif kind == "figure-description":
            return {"text": "Offline figure description"}
        else:
            if operation["sourceUnit"]["requestedBounds"][1] >= 200:
                rows = [[""] * 6] * 2
            response = {"tablePresent": True, "rowCount": len(rows), "columnCount": len(rows[0]),
                        "cells": [{"row": i, "column": j, "text": text}
                                  for i, row in enumerate(rows, 1) for j, text in enumerate(row, 1)]}
        return {"text": json.dumps(response), "requestedModel": "offline", "returnedModel": "offline"}


def run(path, output, latency):
    source = {"filename": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
              "bytes": path.stat().st_size}
    profile = default_profile()
    model = OfflineModel(latency, path.stem)
    start = time.perf_counter()
    result = PDFAdapter().extract(dict(source, path=str(path)), profile, output, model)
    build_indexes(result, output, profile["limits"])
    manifest = make_manifest({"id": "job_" + path.stem, "source": source, "profile": profile}, result, output)
    elapsed = time.perf_counter() - start
    products = manifest["products"]
    images = [p for p in products if p["mediaType"] == "image/png"]
    return elapsed, {"calls": dict(model.calls), "totalCalls": model.calls.total(),
                     "productBytes": sum(p["bytes"] for p in products),
                     "imageBytes": sum(p["bytes"] for p in images),
                     "duplicateImageBytes": sum(p["bytes"] for p in images) - sum({p["sha256"]: p["bytes"] for p in images}.values()),
                     "tableRows": [t["rows"] for t in manifest["tables"]],
                     "confirmations": [t["confirmation"]["state"] for t in manifest["tables"]],
                     "products": len(manifest["products"]), "tables": len(manifest["tables"]),
                     "figures": len(manifest["figures"]), "outcome": manifest["outcome"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New directory for the PDFs, products and measurements")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--latency-ms", type=float, default=0)
    args = parser.parse_args()
    if args.repeat < 1 or args.latency_ms < 0:
        parser.error("Use a positive repeat count and nonnegative latency.")
    args.directory.mkdir(parents=True)
    report = {"fakeLatencyMs": args.latency_ms, "cases": {}}
    for case in CASES:
        path = args.directory / f"{case}.pdf"
        fixture(path)
        run(path, args.directory / case / "warmup", 0)
        timings = []
        for i in range(args.repeat):
            elapsed, counts = run(path, args.directory / case / str(i), args.latency_ms / 1000)
            timings.append(round(elapsed, 5))
        report["cases"][case] = dict(counts, medianSeconds=statistics.median(timings), seconds=timings)
        print(case, report["cases"][case])
    (args.directory / "benchmark.json").write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
