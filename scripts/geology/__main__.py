"""Fetch pinned public reports or run the local geological page benchmark."""

import argparse
import hashlib
import io
import json
import math
import platform
import re
import time
import urllib.request
from collections import Counter
from importlib.metadata import version
from pathlib import Path

import pypdfium2 as pdf
from PIL import Image

from preprocessing.contracts import default_profile
from preprocessing.formats.pdf import PDFAdapter
from preprocessing.indexes import build_indexes
from preprocessing.results import make_manifest

from .score import labels, read_table, score_tables

HERE = Path(__file__).parent


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load(name):
    return json.loads((HERE / name).read_text(encoding="utf-8"))


def prepare(cache, fetch):
    cache.mkdir(parents=True, exist_ok=True)
    for name, source in load("sources.json").items():
        path = cache / name
        if path.exists():
            data = path.read_bytes()
        elif fetch:
            req = urllib.request.Request(source["url"], headers={"User-Agent": "GeologyReportBenchmark/1.0"})
            with urllib.request.urlopen(req, timeout=60) as response:
                data = response.read(16 * 1024 * 1024)
        else:
            raise FileNotFoundError(f"Missing {path}; run fetch first")
        if digest(data) != source["sha256"]:
            raise ValueError(f"Bad checksum: {path}. Check source before replacing the file.")
        if not path.exists():
            with path.open("xb") as target:
                target.write(data)


def single_page(path, number):
    with pdf.PdfDocument(path) as doc, pdf.PdfDocument.new() as one:
        one.import_pages(doc, [number - 1])
        stream = io.BytesIO()
        one.save(stream)
    # PDFium adds a clock and a random file ID. Keep replacements fixed-width
    # so that offsets in the cross-reference table remain valid.
    data = re.sub(
        rb"/CreationDate\(D:\d{14}\)", b"/CreationDate(D:20000101000000)", stream.getvalue(), count=1
    )
    identifier = digest(data[: data.rfind(b"trailer")])[:32].encode()
    return re.sub(
        rb"/ID\[<[0-9A-F]{32}><[0-9A-F]{32}>\](?=>>\s*startxref)",
        b"/ID[<" + identifier + b"><" + identifier + b">]",
        data,
    )


class LocalOCR:
    """The adapter gets only a local text recognizer. No answer-key access."""

    def __init__(self, cache):
        self.cache = cache
        self.calls = []

    def model(self, operation, refs):
        import tesserocr

        kind = operation["kind"]
        if kind not in {"page-ocr", "figure-ocr"}:
            raise RuntimeError(f"Unsupported operation {kind}")
        path = refs[0]["path"]
        with Image.open(path) as image:
            call = {
                "kind": kind,
                "size": image.size,
                "pixels": image.width * image.height,
                "sha256": digest(image.tobytes()),
                "seconds": None,
            }
        self.calls.append(call)
        start = time.perf_counter()
        text = tesserocr.file_to_text(path, path=str(self.cache), lang="eng")
        call["seconds"] = time.perf_counter() - start
        call["textSha256"] = digest(text.encode())
        response = {"text": text}
        if kind == "page-ocr":
            response["tables"] = []  # No structured OCR; missing tables still count.
        return {
            "text": json.dumps(response),
            "requestedModel": "tesseract-eng",
            "returnedModel": "tesseract-eng",
        }


def extract(path, root, cache):
    raw = path.read_bytes()
    source = {"filename": path.name, "sha256": digest(raw), "bytes": len(raw)}
    profile = default_profile()
    profile["options"]["tableRecovery"]["vision"] = "off"
    profile["options"]["figureDescriptions"] = False
    ocr = LocalOCR(cache)
    start = time.perf_counter()
    result = PDFAdapter().extract(dict(source, path=str(path)), profile, root, ocr)
    build_indexes(result, root, profile["limits"])
    job = {"id": "job_" + path.stem, "source": source, "profile": profile}
    manifest = make_manifest(job, result, root)
    seconds = time.perf_counter() - start
    return manifest, ocr.calls, seconds


def reference_image(path, number):
    # Render from the pinned original, independently of the adapter's input
    # and products. All selected pages fit the default scale of 2 px/pt.
    with pdf.PdfDocument(path) as document:
        page = document[number - 1]
        page.set_cropbox(*page.get_mediabox())
        bitmap = page.render(scale=2)
        try:
            return bitmap.to_pil().convert("RGB")
        finally:
            bitmap.close()
            page.close()


def evaluate(case, root, manifest, calls, seconds, original):
    tables = [read_table(root, t) for t in manifest["tables"]]
    score = score_tables(case["tables"], tables)
    page = json.loads((root / "text/pages.jsonl").read_text())
    scan = case["kind"] == "scan"
    key = "ocrPath" if scan else "nativeTextPath"
    text = (root / page[key]).read_text() if page.get(key) else ""
    verified = not scan or any(
        call["kind"] == "page-ocr"
        and call["sha256"] == digest(original.tobytes())
        and tuple(call["size"]) == original.size
        and call.get("textSha256") == digest(text.encode())
        for call in calls
    )
    hits = labels(case["text"], text) if verified else []
    images = [f for f in manifest["figures"] if f.get("imagePath")]
    expected = case.get("figure")
    coverage = []
    if expected:
        l, t, r, b = expected
        for figure in images:
            x, y, right, bottom = figure["source"]["bounds"]["bbox"]
            crop = math.floor(2 * x), math.floor(2 * y), math.ceil(2 * right), math.ceil(2 * bottom)
            with Image.open(root / figure["imagePath"]) as image:
                if original.crop(crop) != image.convert("RGB"):
                    coverage.append(0)
                    continue
            area = max(0, min(r, right) - max(l, x)) * max(0, min(b, bottom) - max(t, y))
            coverage.append(area / ((r - l) * (b - t)))
    covered = int(max(coverage, default=0) >= 0.95)
    rasters = [p for p in manifest["products"] if p["mediaType"] == "image/png"]
    score.update(
        imageProducts=len(rasters),
        imageBytes=sum(p["bytes"] for p in rasters),
        expectedFigures=int(bool(expected)),
        covered=covered,
        extraFigures=len(images) - covered,
        textHits=len(hits),
        textExpected=len(case["text"]),
        ocrCalls=len(calls),
        duplicateReads=len(calls) - len({(tuple(c["size"]), c["sha256"]) for c in calls}),
        pixels=sum(c["pixels"] for c in calls),
        ocrSeconds=sum(c["seconds"] or 0 for c in calls),
        seconds=seconds,
    )
    issues = [f["code"] for f in manifest["findings"] if f["code"].endswith("_FAILED")]
    if (
        manifest["outcome"] not in {"succeeded", "partial"}
        or page["outcome"] != "succeeded"
        or any(c["seconds"] is None for c in calls)
    ):
        issues.append("incomplete page or OCR")
    if scan and (not verified or page.get("ocrStatus") != "succeeded" or not text.strip()):
        issues.append("missing or mismatched scan transcription")
    return {
        "metrics": score,
        "calls": calls,
        "outcome": manifest["outcome"],
        "issues": issues,
        "textProduct": key,
        "hits": hits,
        "figureCoverage": coverage,
    }


def violations(scores, limits):
    return [f"{k}={scores[k]} below {v}" for k, v in limits["min"].items() if scores[k] < v] + [
        f"{k}={scores[k]} above {v}" for k, v in limits["max"].items() if scores[k] > v
    ]


def run(cache, output):
    import tesserocr

    cases = load("truth.json")
    gates = load("gates.json")
    if gates.keys() != cases.keys() or not cases:
        raise ValueError("Every case needs a gate")
    output.mkdir(parents=True)
    pages = output / "pages"
    pages.mkdir()
    report = {
        "sources": load("sources.json"),
        "truthSha256": digest((HERE / "truth.json").read_bytes()),
        "python": platform.python_version(),
        "tesseract": tesserocr.tesseract_version(),
        "packages": {
            k: version(k) for k in ("tesserocr", "pypdfium2", "pdfplumber", "pdfminer.six", "Pillow")
        },
        "adapterVersion": PDFAdapter.version,
        "tableVision": False,
        "structuredOCR": False,
        "figureDescriptions": False,
        "paidCalls": 0,
        "firstUsefulSeconds": None,
        "cases": {},
    }
    totals = Counter()
    failed = False
    for name, case in cases.items():
        path = pages / f"{name}.pdf"
        path.write_bytes(single_page(cache / case["source"], case["page"]))
        root = output / name
        with reference_image(cache / case["source"], case["page"]) as original:
            entry = evaluate(case, root, *extract(path, root, cache), original)
        scores = entry["metrics"]
        for field in ("details", "unmatched"):
            entry[field] = scores.pop(field)
        entry.update(
            source=case["source"], page=case["page"], kind=case["kind"], sha256=digest(path.read_bytes())
        )
        entry["issues"].extend(violations(scores, gates[name]))
        report["cases"][name] = entry
        totals.update(scores)
        failed |= bool(entry["issues"])
        print(
            f"{name:16} exact {scores['exact']}/{scores['expected']}  "
            f"located {scores['located']}/{scores['regions']}  text {scores['textHits']}/{scores['textExpected']}  "
            f"OCR {scores['ocrCalls']}  {scores['seconds']:.3f}s",
            *entry["issues"],
            flush=True,
        )
    report.update(totals=totals, passed=not failed)
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(dict(totals))
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["fetch", "run"])
    parser.add_argument("cache", type=Path)
    parser.add_argument("output", type=Path, nargs="?", help="New output directory (run only)")
    args = parser.parse_args()
    if (args.action == "run") != bool(args.output):
        parser.error("Use fetch CACHE or run CACHE OUTPUT")
    try:
        prepare(args.cache, fetch=args.action == "fetch")
        if args.output:
            return run(args.cache, args.output)
    except (OSError, ValueError, ImportError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
