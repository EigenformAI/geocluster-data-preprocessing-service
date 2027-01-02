"""Detection is evidence, not complete recall."""

import io
import json
import math
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path
from typing import Protocol

from preprocessing.contracts import MODEL_IMAGE_BYTES, Extraction, ExtractionContext
from preprocessing.errors import ServiceError

from .common import (
    TableWriter,
    empty_extraction,
    finding,
    limits_for,
    product,
    write_json,
    write_text,
)
from .pdf_common import bounds, has_content, raise_if_fatal
from .pdf_recovery import PDFRecovery
from .transcription import envelope

FIGURE_TEXT = (
    "Include legends, axes, annotations, numbers and units. Copy only characters you can actually read; "
    "do not infer names or numbers from context or prior knowledge. Preserve original spelling, punctuation, "
    "and numeric precision. Mark uncertain spans [uncertain: ...] and illegible spans [unreadable]; do not guess. "
)


def _single_raster(page):
    if len(page.images) != 1 or page.chars or page.edges or page.curves or page.page_obj.annots:
        return False
    image = page.images[0]
    return (image["x0"], image["top"], image["x1"], image["bottom"]) == tuple(page.bbox)


def _covers_table_sheet(image, transcript):
    """Veto joint OCR for missing rows or unexplained ink, including maps with inset tables."""
    from PIL import ImageChops

    text, tables = transcript["text"], transcript["tables"]
    if len(tables) != 1 or "bounds" not in tables[0] or "[unreadable]" in text or "[uncertain:" in text:
        return False
    rows = tables[0]["rows"]
    columns = len(rows[0])
    if len(rows) < 2 or columns < 2 or any(len(row) != columns or not all(map(has_content, row)) for row in rows):
        return False
    lines = [line.split() for line in text.splitlines() if line.strip()]
    # One table, optionally headed by a title. Do not normalize numbers or punctuation.
    if len(lines) - len(rows) not in (0, 1) or lines[-len(rows):] != [" ".join(row).split() for row in rows]:
        return False
    left, top, right, bottom = tables[0]["bounds"]
    start, end = math.floor(top * image.height / 1000), math.ceil(bottom * image.height / 1000)
    x0, x1 = math.floor(left * image.width / 1000), math.ceil(right * image.width / 1000)
    with ImageChops.invert(image) as ink:
        _, y = ink.getprojection()
        bands = []
        for match in re.finditer(rb"\x01+", bytes(y)):
            if len(bands) == len(lines):
                return False
            bands.append(match.span())
        if len(bands) != len(lines):
            return False
        heights = [b - a for a, b in bands]
        line_height = min(heights)
        if max(heights) > 2 * line_height:
            return False
        # Check each line separately: a detached annotation on one row can
        # disappear in a projection across the whole table. Include the title.
        for i, (a, b) in enumerate(bands):
            title = i == 0 and len(lines) > len(rows)
            if (title and b > start) or (not title and (a < start or b > end)):
                return False
            with ink.crop((0, a, image.width, b)) as line:
                x, _ = line.getprojection()
            if not title and (any(x[:x0]) or any(x[x1:])):
                return False
            gaps = re.finditer(rb"\x00+", bytes(x).strip(b"\0"))
            if sum(g.end() - g.start() >= line_height for g in gaps) != (0 if title else columns - 1):
                return False
    return True


class FigureDetector(Protocol):
    version: str
    limitations: str

    def detect(self, page, text: str) -> list[dict]:
        """Return {bbox: [x0, top, x1, bottom], method, caption?} in page coordinates."""
        ...


class NativeFigureDetector:
    version = "native-images-caption-page-3"
    limitations = ("Embedded image rectangles and pages with Figure/Fig. captions only; "
                   "uncaptioned vector figures may be missed, images can include logos or scanned pages, "
                   "and caption-page bounds are whole-page evidence, not precise figure segmentation. "
                   "Overlapping images are grouped before a configurable minimum displayed dimension filter; "
                    "small standalone images may contain meaningful content. Pure white crops at display resolution "
                    "are excluded. Every image disposition is recorded.")

    def __init__(self, *, min_dimension_points: float = 16, group_overlaps: bool = True, caption_page: bool = True):
        if isinstance(min_dimension_points, bool) or not isinstance(min_dimension_points, (int, float)) or not math.isfinite(min_dimension_points) or min_dimension_points < 0:
            raise ServiceError("INVALID_PROFILE", "Figure minimum dimension must be a nonnegative finite number of PDF points.")
        if not isinstance(group_overlaps, bool) or not isinstance(caption_page, bool):
            raise ServiceError("INVALID_PROFILE", "Figure grouping and caption-page options must be booleans.")
        self.options = {"minDimensionPoints": min_dimension_points, "groupOverlaps": group_overlaps, "captionPage": caption_page}

    @classmethod
    def from_options(cls, options: dict):
        if not isinstance(options, dict) or set(options) - {"minDimensionPoints", "groupOverlaps", "captionPage"}:
            raise ServiceError("INVALID_PROFILE", "Unknown figure detector option.")
        return cls(min_dimension_points=options.get("minDimensionPoints", 16),
                   group_overlaps=options.get("groupOverlaps", True), caption_page=options.get("captionPage", True))

    def detect(self, page, text: str) -> list[dict]:
        return self.inspect(page, text)["candidates"]

    def inspect(self, page, text: str) -> dict:
        captions = re.findall(r"^\s*(?:figure|fig\.)\s+\S+[^\n]*", text, flags=re.IGNORECASE | re.MULTILINE)
        audit = {"options": dict(self.options), "images": [], "candidates": [], "excludedCount": 0}
        groups = []
        for index, image in enumerate(page.images, 1):
            raw = [image["x0"], image["top"], image["x1"], image["bottom"]]
            bbox = [max(page.bbox[0], raw[0]), max(page.bbox[1], raw[1]),
                    min(page.bbox[2], raw[2]), min(page.bbox[3], raw[3])]
            record = {"index": index, "rawBBox": raw, "bbox": bbox, "disposition": "included"}
            audit["images"].append(record)
            if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
                record["disposition"] = "excluded-outside-page"
                audit["excludedCount"] += 1
                continue
            if captions and self.options["captionPage"]:
                record["disposition"] = "subsumed-caption-page"
                continue
            group = {"bbox": bbox, "imageIndices": [index]}
            if self.options["groupOverlaps"]:
                # Grow coherent rectangles to a fixed point, including contained
                # and touching image tiles before deciding whether a group is tiny.
                changed = True
                while changed:
                    changed = False
                    for other in list(groups):
                        a, b = group["bbox"], other["bbox"]
                        if a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]:
                            group["bbox"] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                            group["imageIndices"].extend(other["imageIndices"])
                            groups.remove(other)
                            changed = True
            groups.append(group)
        if captions and self.options["captionPage"]:
            audit["candidates"] = [{"bbox": list(page.bbox), "method": "caption-page", "caption": "\n".join(captions),
                                     "imageIndices": [r["index"] for r in audit["images"] if r["disposition"] == "subsumed-caption-page"]}]
        else:
            for group in sorted(groups, key=lambda g: min(g["imageIndices"])):
                box = group["bbox"]
                excluded = min(box[2] - box[0], box[3] - box[1]) < self.options["minDimensionPoints"]
                disposition = "excluded-tiny" if excluded else "grouped" if len(group["imageIndices"]) > 1 else "included"
                for index in group["imageIndices"]:
                    audit["images"][index - 1]["disposition"] = disposition
                if excluded:
                    audit["excludedCount"] += len(group["imageIndices"])
                else:
                    audit["candidates"].append(group | {"method": "embedded-image-group" if len(group["imageIndices"]) > 1 else "embedded-image", "caption": None})
        return audit


class Renderer:
    def __init__(self, source, pixel_limit, byte_limit=MODEL_IMAGE_BYTES):
        self.source, self.pixel_limit, self.byte_limit, self.document = source, pixel_limit, byte_limit, None
        self.cached = None

    def _page_image(self, page_index, media_box):
        import pypdfium2
        if self.cached is not None:
            if self.cached[0] == page_index:
                return self.cached[1:]
            self.cached[1].close()
            self.cached = None
        if self.document is None:
            self.document = pypdfium2.PdfDocument(self.source)
        page = self.document[page_index]
        try:
            # Native evidence uses MediaBox. PDFium defaults to CropBox, which
            # would otherwise shift crops and silently change image scale.
            page.set_cropbox(*(media_box if media_box is not None else page.get_mediabox()))
            width, height = page.get_size()
            if self.pixel_limit < 1 or width <= 0 or height <= 0:
                raise ServiceError("RESOURCE_LIMIT", "Page cannot be rendered within the configured pixel limit.")
            scale = min(2.0, math.sqrt(self.pixel_limit / ((width + 1) * (height + 1))))
            while math.ceil(width * scale) * math.ceil(height * scale) > self.pixel_limit:
                scale *= 0.95
            bitmap = page.render(scale=scale)
            try:
                # Own the pixels independently of PDFium's bitmap lifetime.
                with bitmap.to_pil() as image:
                    self.cached = (page_index, image.convert("RGB"), scale)
                    return self.cached[1:]
            finally:
                bitmap.close()
        finally:
            page.close()

    @staticmethod
    def _rectangle(bbox, width, height, scale):
        return (max(0, math.floor(bbox[0] * scale)), max(0, math.floor(bbox[1] * scale)),
                min(width, math.ceil(bbox[2] * scale)), min(height, math.ceil(bbox[3] * scale)))

    def table_frame(self, page_index, box, page_size, margin, media_box):
        """Move estimated edges into nearby whitespace before rotation or tiling."""
        image, scale = self._page_image(page_index, media_box)
        edges = self._rectangle(box, *image.size, scale)
        # Look at most half an inch beyond the estimate. A single white
        # column can be a gap between digits, so require a clear strip.
        reach = math.ceil(36 * scale)
        gap = bytes(math.ceil(3 * scale))
        padding = math.ceil(margin * scale)
        frame = list(edges)
        while True:
            previous = frame.copy()
            for side, edge in enumerate(edges):
                axis = side % 2
                limit = image.size[axis] if side >= 2 else 0
                direction = 1 if side >= 2 else -1
                distance = min(reach, abs(limit - edge))
                if not distance:
                    continue
                strip = frame.copy()
                strip[side] = edge + direction * distance
                strip[(side + 2) % 4] = edge
                with image.crop(strip) as area, area.convert("L") as gray, gray.point(
                        lambda shade: 255 if shade < 190 else 0) as ink:
                    projection = bytes(ink.getprojection()[axis])
                outward = projection[::direction]
                start = outward.find(gap)
                if start < 0:
                    if distance < abs(limit - edge):
                        return None
                    frame[side] = limit
                else:
                    # Leave space on both sides of a narrow gutter.
                    end = outward.find(b"\x01", start)
                    inset = min(padding, (end - start) // 2) if end >= 0 else padding
                    extent = min(distance, start + inset)
                    # A corner that would force an edge back in has no
                    # stable clearance at this padding.
                    if extent < abs(frame[side] - edge):
                        return None
                    frame[side] = edge + direction * extent
            # Widening one side may expose ink across another at a corner.
            if frame == previous:
                return [min(page_size[i % 2], pixel / scale) for i, pixel in enumerate(frame)]

    def whole_page(self, source, page_image):
        if not page_image or page_image.get("source") != source:
            return False
        render = page_image["render"]
        width, height = render["width"], render["height"]
        return self._rectangle(source["bounds"]["bbox"], width, height, render["pixelsPerPoint"]) == (0, 0, width, height)

    def covers_table_sheet(self, page_index, transcript):
        return self.cached is not None and self.cached[0] == page_index and _covers_table_sheet(self.cached[1], transcript)

    def render(self, page_index: int, target: Path, bbox=None, media_box=None):
        image, scale = self._page_image(page_index, media_box)
        if bbox is not None:
            rectangle = self._rectangle(bbox, image.width, image.height, scale)
            if rectangle[0] >= rectangle[2] or rectangle[1] >= rectangle[3]:
                raise ServiceError("INVALID_INPUT", "Figure bounds do not intersect the rendered page.")
            image = image.crop(rectangle)
        owned = bbox is not None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            image.save(target, "PNG", compress_level=1)
            while self._too_heavy(target):
                # Photographs compress poorly. Send a smaller image, not an unusable one.
                width = math.floor(image.width * self._lighter(target))
                height = math.ceil(image.height * width / image.width)
                scale *= width / image.width
                smaller = image.resize((width, height))
                if owned:
                    image.close()
                image, owned = smaller, True
                image.save(target, "PNG", compress_level=1)
            return {"width": image.width, "height": image.height, "pixelsPerPoint": scale}
        finally:
            if owned:
                image.close()

    def _too_heavy(self, path):
        return path.stat().st_size > self.byte_limit

    def _lighter(self, path):
        return .95 * math.sqrt(self.byte_limit / path.stat().st_size)

    def white_images(self, page_index, page):
        """Exclude only wholly white, fully sampled embedded images. Fail open."""
        for index, item in enumerate(page.images, 1):
            box = bounds(page, [item["x0"], item["top"], item["x1"], item["bottom"]])["bbox"]
            if min(box[2] - box[0], box[3] - box[1]) < 1:
                continue
            image, scale = self._page_image(page_index, page.page_obj.mediabox)
            x, y, right, bottom = (value * scale for value in box)
            if (x < 0 or y < 0 or right > image.width or bottom > image.height
                    or max(item["srcsize"]) > max(right - x, bottom - y)
                    or min(item["srcsize"]) > min(right - x, bottom - y)):
                continue
            if self.white_crop(page_index, page, box):
                yield index

    def white_crop(self, page_index, page, box):
        image, scale = self._page_image(page_index, page.page_obj.mediabox)
        x, y, right, bottom = (value * scale for value in box)
        rect = math.floor(x), math.floor(y), math.ceil(right), math.ceil(bottom)
        if rect == (0, 0, image.width, image.height):
            return all(low == 255 for low, _ in image.getextrema())
        with image.crop(rect) as crop:
            return all(low == 255 for low, _ in crop.getextrema())

    def close(self):
        if self.cached is not None:
            self.cached[1].close()
            self.cached = None
        if self.document is not None:
            self.document.close()
            self.document = None

    def render_region(self, page_index, target, bbox, *, dpi=300, orientation=0, media_box=None):
        """Render a MediaBox-relative region directly; affine arrays use [a,b,c,d,e,f]."""
        import pypdfium2
        from PIL import Image
        if self.document is None:
            self.document = pypdfium2.PdfDocument(self.source)
        page = self.document[page_index]
        try:
            media = list(media_box if media_box is not None else page.get_mediabox())
            page.set_cropbox(*media)
            width, height = page.get_size()
            x0, y0, x1, y1 = bbox
            if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
                raise ServiceError("INVALID_INPUT", "Table crop lies outside the MediaBox.")
            scale = dpi / 72
            if math.ceil((x1 - x0) * scale) * math.ceil((y1 - y0) * scale) > self.pixel_limit:
                raise ServiceError("RESOURCE_LIMIT", "Table crop requires tiling at the requested DPI.")
            bitmap = page.render(scale=scale, crop=(x0, height - y1, width - x1, y0))
            try:
                image = bitmap.to_pil()
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    original = None
                    w, h = image.size
                    converter = bitmap.get_posconv(page)
                    rotation = page.get_rotation()
                    def source_point(px, py):
                        x, y = converter.to_page(px, py)
                        return {0: (x - media[0], media[3] - y),
                                90: (y - media[1], x - media[0]),
                                180: (media[2] - x, y - media[1]),
                                270: (media[3] - y, media[2] - x)}[rotation]

                    def invert(matrix):
                        a, b, c, d, e, f = matrix
                        determinant = a * d - b * c
                        return [d / determinant, -b / determinant, -c / determinant, a / determinant,
                                (c * f - d * e) / determinant, (b * e - a * f) / determinant]

                    origin, right, bottom = source_point(0, 0), source_point(w, 0), source_point(0, h)
                    base_inverse = [(right[0] - origin[0]) / w, (right[1] - origin[1]) / w,
                                    (bottom[0] - origin[0]) / h, (bottom[1] - origin[1]) / h, *origin]
                    forward = invert(base_inverse)
                    actual_box = [origin[0], origin[1], right[0], bottom[1]]
                    source_render = {"width": w, "height": h, "pixelsPerPoint": scale, "dpi": dpi,
                                     "orientation": 0, "cropMargin": 0, "pageToImage": list(forward),
                                     "imageToPage": base_inverse, "bbox": actual_box, "requestedBBox": list(bbox)}
                    if orientation:
                        original = target.with_name(target.stem + ".source.png")
                        image.save(original, "PNG", compress_level=1)
                        rotated = image.transpose({90: Image.Transpose.ROTATE_270,
                                                   180: Image.Transpose.ROTATE_180,
                                                   270: Image.Transpose.ROTATE_90}[orientation])
                        image.close()
                        image = rotated
                        a, b, c, d, e, f = forward
                        forward = {90: [-b, a, -d, c, h - f, e],
                                   180: [-a, -b, -c, -d, w - e, h - f],
                                   270: [b, -a, d, -c, f, w - e]}[orientation]
                    inverse = invert(forward)
                    image.save(target, "PNG", compress_level=1)
                    if self._too_heavy(target):
                        return self.render_region(page_index, target, bbox, dpi=dpi * self._lighter(target),
                                                  orientation=orientation, media_box=media_box)
                    return {"width": image.width, "height": image.height, "pixelsPerPoint": scale,
                            "dpi": dpi, "orientation": orientation, "cropMargin": 0,
                            "pageToImage": forward, "imageToPage": inverse,
                            "sourceImage": original.name if original else None,
                            "sourceRender": source_render if original else None,
                            "bbox": actual_box, "requestedBBox": list(bbox)}
                finally:
                    image.close()
            finally:
                bitmap.close()
        finally:
            page.close()


class _Gated:
    """The extraction context seen by pages read on parallel threads.

    Every page step runs under the document lock, so parser, renderer and result
    state stay single-threaded. Only waiting for a model answer releases it.
    """

    def __init__(self, context, gate):
        self._context, self._gate = context, gate

    def model(self, operation, input_refs):
        self._gate.release()
        try:
            return self._context.model(operation, input_refs)
        finally:
            self._gate.acquire()

    def __getattr__(self, name):
        return getattr(self._context, name)


class PDFAdapter:
    extensions = (".pdf",)
    version = "7"

    def __init__(self, figure_detector: FigureDetector | None = None):
        self.figure_detector = figure_detector

    def extract(self, snapshot: dict, profile: dict, output_dir: Path, context: ExtractionContext) -> Extraction:
        import pdfplumber
        from pdfminer.pdfdocument import PDFPasswordIncorrect
        from pdfminer.pdfparser import PDFSyntaxError

        result = empty_extraction("pdf", self.version)
        limits = limits_for(profile)
        detector = self.figure_detector or NativeFigureDetector.from_options(profile.get("options", {}).get("figureDetector", {}))
        result["provenance"].update({"parsers": {name: version(name) for name in ("pdfplumber", "pypdfium2")},
                                     "figureDetector": detector.version,
                                     "figureDetectionLimitations": detector.limitations,
                                     "promptVersion": profile.get("promptVersion", "1")})
        if isinstance(detector, NativeFigureDetector):
            result["provenance"]["figureDetectorOptions"] = dict(detector.options)
        renderer = Renderer(snapshot["path"], limits["pixels"], limits.get("modelImageBytes", MODEL_IMAGE_BYTES))
        # As in the worker and engine: a profile without the limit stays serial.
        concurrency = profile.get("limits", {}).get("modelConcurrency", 1)
        if type(concurrency) is not int or not 1 <= concurrency <= 8:
            raise ServiceError("INVALID_PROFILE", "modelConcurrency must be an integer from 1 to 8.")
        gate = threading.Lock()
        if concurrency > 1:
            context = _Gated(context, gate)

        def for_pages(pages, work):
            """Run work(page) for each page, up to `concurrency` pages at a time."""
            if concurrency == 1:
                for page in pages:
                    work(page)
                return
            failures = []

            def run(page):
                with gate:
                    if failures:
                        return  # like the serial loop, no page starts after a failure
                    try:
                        work(page)
                    except BaseException as error:  # noqa: BLE001 - re-raised once every page thread stops
                        failures.append(error)
            with ThreadPoolExecutor(concurrency, thread_name_prefix="pdf-page") as pool:
                list(pool.map(run, pages))
            if failures:
                raise failures[0]

        recovery = PDFRecovery(snapshot, profile, output_dir, context, result, renderer, limits,
                               adapter_version=self.version)
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "text").mkdir(exist_ok=True)
        table_rows = 0
        inspected = 0
        # Lightweight adapter fixtures can omit optional observation callbacks.
        progress = getattr(context, 'progress', None)

        def report(stage_id, completed, total):
            if progress is not None:
                progress(stage_id, completed, total)

        def call_model(kind, source, image_path, prompt, raw_path=None):
            recovery.check_work()
            response = context.model({"kind": kind, "sourceUnit": source, "prompt": prompt},
                                     [{"path": str((output_dir / image_path).resolve()), "mediaType": "image/png"}])
            text = response.get("text")
            metadata = {key: response[key] for key in ("requestedModel", "returnedModel", "sessionId", "usage", "operationId") if key in response}
            if not isinstance(text, str):
                raise ServiceError("INVALID_EXTRACTION_RESPONSE", "Model returned no transcription or interpretation.")
            if len(text.encode("utf-8")) > limits["responseBytes"]:
                raise ServiceError("RESOURCE_LIMIT", "Model output exceeded the configured response-byte limit.")
            if raw_path is not None:
                recovery.replace_product(raw_path)
                write_text(result, output_dir, raw_path, text, kind + '-response', source=source, model=metadata)
            if not text.strip():
                raise ServiceError("INVALID_EXTRACTION_RESPONSE", "Model returned an empty response.")
            return text, metadata

        def interrupted(exc, page_number, code, message):
            raise_if_fatal(exc)
            state = recovery.interruption_state(exc)
            if state == "failed":
                if getattr(exc, 'code', None) in {'INVALID_EXTRACTION_RESPONSE', 'OUTPUT_INVALID'}:
                    finding(result, 'INVALID_EXTRACTION_RESPONSE', 'A completed model response was rejected; inspect retained raw evidence.', sourcePages=[page_number])
                finding(result, code, message, sourcePages=[page_number])
            return state

        def pdf_table(rows, locator, method, model=None, *, table_id=None):
            nonlocal table_rows
            table_rows = sum(t["rows"] for t in result["tables"])
            if table_rows + len(rows) > limits["rows"]:
                raise ServiceError("RESOURCE_LIMIT", "PDF tables exceed the configured document row limit.")
            with TableWriter(result, output_dir, table_id or f"table_{len(result['tables']) + 1:04d}", locator, limits) as writer:
                writer.table.update({"sourcePages": [locator["page"]], "evidenceBasis": method})
                if model is not None:
                    writer.table["model"] = model
                for row_index, values in enumerate(rows, 1):
                    table_rows += 1
                    if table_rows > limits["rows"]:
                        raise ServiceError("RESOURCE_LIMIT", "PDF tables exceed the configured document row limit.")
                    if not isinstance(values, list) or any(v is not None and not isinstance(v, str) for v in values):
                        raise ServiceError("MODEL_OUTPUT_INVALID", "PDF table cells must be strings or null.")
                    writer.add([({"type": "null"} if value is None else {"type": "text", "value": value}) |
                                {"source": {"page": locator["page"], "row": row_index, "column": col}, "method": method}
                                for col, value in enumerate(values, 1)], locator | {"row": row_index})
            return writer.table

        try:
            with pdfplumber.open(snapshot["path"]) as document, (output_dir / "text/pages.jsonl").open("w", encoding="utf-8") as inventory_file:
                total = len(document.pages)
                report('extract', 0, total)
                recovery.enumerate_pages(total, figure_detection_limitations=detector.limitations)
                if total > limits["pages"]:
                    raise ServiceError("RESOURCE_LIMIT", "PDF exceeds the configured physical-page limit.")
                pages = document.pages
                page_lines = {}

                def read_page(page_number):
                    page = pages[page_number - 1]
                    inventory = io.StringIO()
                    try:
                        read_page_steps(page_number, page, inventory)
                    finally:
                        page_lines[page_number] = inventory.getvalue()

                def read_page_steps(page_number, page, inventory):
                    nonlocal inspected
                    if recovery.reuse_page(page_number, inventory):
                        inspected += 1
                        report('extract', inspected, total)
                        page.close()
                        return
                    if not recovery.available():
                        inventory.write(json.dumps({"id": f"page_{page_number:04d}", "source": {"page": page_number}, "outcome": "not_processed"}) + "\n")
                        page.close()
                        return
                    recovery.begin_page(page_number)
                    source = {"page": page_number, "bounds": bounds(page, page.bbox)}
                    page_record = {"id": f"page_{page_number:04d}", "source": source, "outcome": "succeeded"}
                    page_ok = True
                    text = ""
                    try:
                        text_path = f"text/page_{page_number:04d}.native.txt"
                        if recovery.reused_native():
                            if (output_dir / text_path).is_file():
                                text = (output_dir / text_path).read_text(encoding="utf-8")
                        else:
                            text = page.extract_text() or ""
                            recovery.replace_product(text_path)
                            if has_content(text):
                                write_text(result, output_dir, text_path, text, "page-text", source=source, method="native")
                        words = recovery.words(page, page_number)
                        if not recovery.reused_native():
                            recovery.replace_product(f"text/page_{page_number:04d}.json")
                            write_json(result, output_dir, f"text/page_{page_number:04d}.json", {"source": source, "words": words}, "page-evidence", source=source)
                        page_record["nativeTextPath"] = text_path if has_content(text) else None
                        recovery.native(page, words)
                        recovery.complete_native()
                        page_record["nativeStatus"] = "succeeded"
                    except Exception as exc:  # noqa: BLE001 — isolate malformed native pages, retaining earlier evidence
                        page_ok = False
                        page_record["nativeStatus"] = interrupted(exc, page_number, "PAGE_EXTRACTION_FAILED", f"Native evidence on page {page_number} could not be extracted.")
                        recovery.record_native_failure(page_record["nativeStatus"], getattr(exc, "code", type(exc).__name__))

                    # An image-heavy page can contain only a native footer/caption;
                    # text presence alone is insufficient evidence of complete text.
                    if type(detector) is NativeFigureDetector and recovery.available() and page.images:
                        try:
                            recovery.blank_images = set(renderer.white_images(page_number - 1, page))
                        except Exception as exc:  # noqa: BLE001 — fall back to regular per-stage rendering
                            raise_if_fatal(exc)
                    try:
                        image_area = sum(max(0, i["x1"] - i["x0"]) * max(0, i["bottom"] - i["top"])
                                         for n, i in enumerate(page.images, 1) if n not in recovery.blank_images)
                        needs_ocr = not has_content(text) or image_area >= page.width * page.height * 0.5
                        if (recovery.blank_images and len(recovery.blank_images) == len(page.images)
                                and not page.chars and not page.edges
                                and renderer.white_crop(page_number - 1, page, source["bounds"]["bbox"])):
                            needs_ocr = False
                    except Exception as exc:  # noqa: BLE001 — unknown image coverage requires OCR
                        raise_if_fatal(exc)
                        needs_ocr = True
                    if needs_ocr and not recovery.reused_ocr(page_record):
                        image_path = f"text/page_{page_number:04d}.png"
                        ocr_path = f"text/page_{page_number:04d}.ocr.txt"
                        raw_path = f"text/page_{page_number:04d}.ocr.response.txt"
                        # An explicit re-read invalidates copied accepted text.
                        # A failed new answer must not republish a parent's text.
                        recovery.discard_products(ocr_path, raw_path)
                        try:
                            recovery.check_work()
                            rendered = renderer.render(page_number - 1, output_dir / image_path, media_box=page.page_obj.mediabox)
                            recovery.page_image = recovery.adopt_product(image_path, "page-image", source=source, render=rendered)
                            joint = (type(detector) is NativeFigureDetector and page_record["nativeStatus"] == "succeeded"
                                     and not recovery.forced and _single_raster(page))
                            transcription, model = call_model("page-ocr", source, image_path,
                                'Transcribe all visible text, preserving numbers and uncertain/unreadable spans. '
                                + (FIGURE_TEXT if joint else "")
                                + 'Return only a JSON object, without Markdown fences or commentary: '
                                 '{"text":"...","tables":[{"bounds":[0,0,1000,1000],"rows":[["cell",null]]}]}. '
                                 'Bounds are normalized 0..1000 coordinates in this input image, top-left origin. '
                                'Use text "" if no text is visible and tables [] if no table is visible. '
                                'Include every visible table, retaining headers as rows. All non-null cells must be JSON strings, '
                                'including numbers with their original spelling; use "" for an empty cell, null for an unavailable cell, '
                                'and [unreadable] within strings for unreadable spans. Mark doubtful readings [uncertain: ...]. '
                                 'Do not infer names or numbers from context or prior knowledge. Do not interpret or correct values.',
                                 raw_path=raw_path)
                            structured = envelope(transcription, page=True, limits=limits,
                                                  remaining_rows=limits['rows'] - sum(t['rows'] for t in result['tables']))
                            for table in structured["tables"]:
                                recovery.ocr_candidate(page, table, model)
                            text_ocr = structured["text"]
                            page_record["ocrStatus"] = "succeeded"
                            recovery.replace_product(ocr_path)
                            if has_content(text_ocr):
                                write_text(result, output_dir, ocr_path, text_ocr, "page-ocr", source=source, method="model-transcription", model=model)
                                if joint and renderer.covers_table_sheet(page_number - 1, structured):
                                    page_record["canShareFigureText"] = True
                        except Exception as exc:  # noqa: BLE001 — model/render failure is a per-page outcome
                            page_ok = False
                            page_record["ocrStatus"] = interrupted(exc, page_number, "PAGE_OCR_FAILED", f"OCR on page {page_number} failed; native evidence is retained.")
                        page_record["ocrPath"] = ocr_path if (output_dir / ocr_path).is_file() else None

                    recovery.resolve_page(page, needs_ocr and page_record.get("ocrStatus") == "succeeded")

                    try:
                        recovery.check_work()
                        excluded = 0
                        if type(detector) is NativeFigureDetector:
                            audit = detector.inspect(page, text)
                            detected = audit["candidates"]
                            for candidate in detected:
                                indices = candidate["imageIndices"]
                                if (candidate["method"] != "caption-page" and set(indices) <= recovery.blank_images
                                        and (len(indices) == 1 or renderer.white_crop(
                                            page_number - 1, page, bounds(page, candidate["bbox"])["bbox"]))):
                                    for index in indices:
                                        audit["images"][index - 1]["disposition"] = "excluded-white"
                                    candidate["excluded"] = True
                                    audit["excludedCount"] += len(indices)
                            audit_path = f"text/page_{page_number:04d}.figure-detection.json"
                            recovery.replace_product(audit_path)
                            write_json(result, output_dir, audit_path, {"source": source, **audit}, "figure-detection", source=source)
                            page_record["figureDetectionPath"] = audit_path
                            excluded = audit["excludedCount"]
                            if audit["excludedCount"]:
                                finding(result, "FIGURE_DETECTOR_EXCLUSIONS",
                                        f"Page {page_number}: {audit['excludedCount']} embedded images excluded by geometry or white-crop checks; inspect the detector evidence for details.",
                                        sourcePages=[page_number], evidencePath=audit_path)
                        else:
                            detected = detector.detect(page, text)
                        recovery.record_figure_discovery(excluded)
                        page_record["figureDetectionStatus"] = "succeeded"
                    except Exception as exc:  # noqa: BLE001 — detector plugins can fail independently
                        detected = []
                        page_ok = False
                        page_record["figureDetectionStatus"] = interrupted(exc, page_number, "FIGURE_DETECTION_FAILED", f"Figure discovery on page {page_number} failed.")
                    for figure_index, candidate in enumerate(detected, 1):
                        if candidate.get("excluded"):
                            continue
                        figure_id = f"figure_p{page_number:04d}_{figure_index:04d}"
                        figure_source = {"page": page_number, "bounds": bounds(page, candidate["bbox"])}
                        figure = {"id": figure_id, "source": figure_source, "caption": candidate.get("caption"),
                                  "detection": candidate["method"], "outcome": "succeeded", "ocrStatus": "failed",
                                  "imagePath": None, "ocrPath": None, "interpretationPath": None}
                        reuse_ocr, reuse_description = recovery.restore_figure(figure)
                        result["figures"].append(figure)
                        try:
                            if not reuse_ocr:
                                recovery.check_work()
                                if type(detector) is NativeFigureDetector and renderer.whole_page(figure_source, recovery.page_image):
                                    figure["imagePath"] = recovery.page_image["path"]
                                    if (page_record.get("canShareFigureText") and candidate["method"] == "embedded-image"
                                            and recovery.agreed_ocr_table()):
                                        figure.update(ocrStatus="succeeded", ocrPath=page_record["ocrPath"], ocrSource="page-ocr")
                                elif not figure["imagePath"]:
                                    image_path = f"figures/{figure_id}.png"
                                    rendered = renderer.render(page_number - 1, output_dir / image_path, figure_source["bounds"]["bbox"], page.page_obj.mediabox)
                                    recovery.adopt_product(image_path, "figure-image", source=figure_source, figureId=figure_id, render=rendered)
                                    figure["imagePath"] = image_path
                            if figure["ocrStatus"] != "succeeded":
                                ocr, model = call_model("figure-ocr", figure_source | {"figureId": figure_id}, figure["imagePath"],
                                    "Transcribe visible figure text. " + FIGURE_TEXT +
                                    'Return only a JSON object {"text":"..."}, '
                                    'without Markdown fences, extra fields or commentary. Use text "" if no text is visible. '
                                    "Do not describe, interpret, normalize or invent content.",
                                    raw_path=f"figures/{figure_id}.ocr.response.txt")
                                transcription = envelope(ocr)['text']
                                ocr_path = f"figures/{figure_id}.ocr.txt"
                                recovery.replace_product(ocr_path)
                                if has_content(transcription):
                                    write_text(result, output_dir, ocr_path, transcription, "figure-ocr", source=figure_source,
                                               figureId=figure_id, status='succeeded', method='model-transcription', model=model)
                                    figure["ocrPath"] = ocr_path
                                figure.update({"ocrStatus": "succeeded", "ocrModel": model})
                        except Exception as exc:  # noqa: BLE001 — retain figure identity even if rendering/OCR fails
                            figure["outcome"] = "partial"
                            page_ok = False
                            figure["ocrStatus"] = interrupted(exc, page_number, "FIGURE_OCR_FAILED", f"OCR for {figure_id} failed; the detected figure record is retained.")
                        if not recovery.figure_descriptions:
                            figure["interpretationStatus"] = "not_applicable"
                        elif not reuse_description:
                            if figure["imagePath"]:
                                try:
                                    interpretation, model = call_model("figure-description", figure_source | {"figureId": figure_id}, figure["imagePath"],
                                        "Provide a concise factual interpretation of this figure. Distinguish observation from uncertainty. "
                                        "Return plain text in at most 120 words. This is an interpretation, not a transcription of its visible text.")
                                    path = f"figures/{figure_id}.interpretation.txt"
                                    recovery.replace_product(path)
                                    write_text(result, output_dir, path, interpretation, "figure-interpretation", source=figure_source, figureId=figure_id, model=model)
                                    figure.update({"interpretationPath": path, "interpretationStatus": "succeeded"})
                                except Exception as exc:  # noqa: BLE001 — interpretation cannot discard transcription
                                    page_ok = False
                                    figure.update(outcome="partial", interpretationStatus=interrupted(exc, page_number, "FIGURE_DESCRIPTION_FAILED", f"Interpretation for {figure_id} failed; its OCR is separate."))
                            else:
                                if recovery.work_exhausted:
                                    figure["interpretationStatus"] = "pending"
                                else:
                                    figure["interpretationStatus"] = "not_processed"
                                    finding(result, "FIGURE_IMAGE_UNAVAILABLE", f"Interpretation for {figure_id} could not run because its image is unavailable.", sourcePages=[page_number])
                        recovery.figure_units(figure)
                    if not page_ok:
                        page_record["outcome"] = "partial"
                    inventory.write(json.dumps(page_record, ensure_ascii=False) + "\n")
                    recovery.end_page(page_record)
                    inspected += 1
                    report('extract', inspected, total)
                    page.close()
                for_pages(range(1, total + 1), read_page)
                # Parallel pages finish in any order; the inventory and figures keep page order.
                for page_number in sorted(page_lines):
                    inventory_file.write(page_lines[page_number])
                result["figures"].sort(key=lambda figure: figure["id"])
        except (PDFPasswordIncorrect, PDFSyntaxError) as exc:
            raise ServiceError("INVALID_INPUT", "PDF is encrypted or malformed; provide an unencrypted readable PDF.") from exc
        finally:
            renderer.close()
        product(result, "text/pages.jsonl", "page-inventory", "application/x-ndjson")
        report('resolve-tables', 0, 1)
        try:
            recovery.finish(pdf_table, for_pages)
            report('resolve-tables', 1, 1)
        finally:
            renderer.close()
        return result
