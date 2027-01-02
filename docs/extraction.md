# Transcription response acceptance

Page OCR accepts one complete JSON object with exactly `text` and `tables`.
`text` is a string. Each table contains `rows` and optional normalized `bounds`.
Rows contain strings or nulls. Numeric spellings remain strings. The row matrix
defines one-based indices and unit spans. Explicit indices, spans, and unknown
fields are rejected rather than ignored. Supplied bounds must be finite positive
rectangles within 0..1000. Row, column, and dense-grid memory limits apply before
candidate allocation. Empty pages use `{"text":"","tables":[]}`.

Figure OCR accepts exactly `{"text":"..."}`. An empty string means that no text
is visible. Figure interpretation remains a separate product and operation.
Successful reads without visible text retain the raw response and use
`ocrStatus: "succeeded"` with `ocrPath: null`. Pages without native text use
`nativeTextPath: null`. Neither case creates a blank text file.

Invalid responses remain raw evidence. They do not become transcription
products, including empty failed placeholders. Findings identify rejected
responses as `INVALID_EXTRACTION_RESPONSE`. JSON fences, commentary prefixes,
duplicate keys, unsupported fields, and non-finite constants are invalid. There
is no embedded-JSON salvage or wording blacklist.

The engine retains assistant message boundaries, finish reasons, and operation
identity. Multiple assistant answers are not concatenated. Completed truncated,
refused, empty, and ambiguous answers fail extraction promptly. Supplier cleanup
still determines settlement independently of extraction acceptance.

## Native baseline applicability

After the existing occurrence and bounds filtering, an empty native-word list
produces `baselineCheck: {"state":"not-applicable","reason":"no-native-word-evidence"}`.
It does not produce `incompatible-baseline-row-count`. Nonempty lists still run
the existing baseline checks. Other geometry findings remain independent.

No-native-word evidence does not confirm a table. Confirmation still requires
independent agreeing reads under the existing comparison rules. Source headers
remain rows. A source header plus three data rows has four logical rows and
`header: "not-inferred"`.

## Table confirmation

A table is `agreed` when two independent reads have the same rows, columns, spans,
and cell text. A table without agreement is `unresolved`, and makes the document
`partial`. These differences in cell text are layout, and do not prevent agreement:

| Difference | Same reading |
| --- | --- |
| Space or line break before a unit, or around a "per" slash | `$45 /mo`, `$45/mo`; `2 mg`, `2mg` |
| Space after a currency symbol | `$ 45`, `$45` |
| Line wrapping, and the kind or number of spaces | `Up to 5⏎users`, `Up to 5 users` |
| Dash and quote glyphs | `−2.5`, `-2.5`; `5–10`, `5-10` |

Everything else is a disagreement, including spaces that can change a value, an
identifier, or a word: `12 5` and `125`, `1 / 2` and `1/2`, `7 H001` and `7H001`,
`MW-12 A` and `MW-12A`, `North Pit` and `NorthPit`. A line break between two numbers
differs from a space, because it can separate two stacked values.

Comparison never rewrites a value. The exported table keeps the selected read's
spelling. In the file at `evidencePaths.decisions`, each comparison lists accepted
spelling differences under `normalizations` and the others under `differences`.

## Partial documents

One page or table that cannot be read does not discard the rest of the document.
The result is `partial`, and a finding names the page:

- `PAGE_EXTRACTION_FAILED`: the page's own text could not be read. Page images and
  model reads are still used.
- `TABLE_TOO_LARGE`: a table row is too tall, or the table too wide, to read at
  `renderDpi` within the pixel limit. The table keeps any native rows with
  `confirmation.state: "failed"`. It is not read at a lower resolution.

Page and table images are sized to fit one model request. Photographed pages can
therefore be sent at fewer pixels per point than other pages. Each image's
`render` record gives its actual scale.

## Full-page figure evidence

A detected figure can cover the entire page. If the native detector reports
the exact page bounds and the crop covers every rendered pixel, `imagePath`
points to the existing `page-image` product. The figure keeps its own source,
detection method, status, and optional interpretation. A table scout can also
read that image. A partial crop keeps its own image, even if rounding would
give it the same pixels.

The page and figure can share a transcription on a clean scanned table sheet.
The page prompt explicitly requests legends, axes, annotations, numbers, and
units. The following conditions limit reuse:

- A single embedded image exactly fills the page. There are no native text,
  drawing, or annotation overlays.
- The accepted page response includes one located table with at least two
  rows and two populated cells per row. The text repeats the complete rows
  in order, with at most one title line. Whitespace can vary. Missing cells
  and marked uncertainty require a separate figure read.
- The render has one band of ink per line and a clear gap between columns.
  Extra bands, a band more than twice as tall as another, and marks beside
  or below the table prevent reuse.
- A separate table confirmation agrees with the page reading. Missing,
  disabled, pending, or disputed confirmation requires a separate figure read.

These checks cannot prove a model read every label. For example, marks can
overlap a line of text. `forcePages` or `geometry: "force"` requests separate
reads. Empty, rejected, and failed page responses never replace figure OCR.
The table confirmation still uses its own prompt and image.

For shared text, the figure and its work unit report `ocrSource: "page-ocr"`.
The unit depends on the page read. `ocrPath` points to the page transcription,
whose product carries the model metadata. There is no second raw response,
operation, or charge implied by completed figure coverage. Follow manifest
paths rather than constructing filenames. Retries can reuse a completed
description or transcription independently.

## PDF discovery and empty results

Automatic discovery skips empty ruled cells when their interiors contain no
other marks. A single isolated rule does not trigger a page scout. The native
figure detector excludes pure white images at display resolution when the
render samples the source pixels. A grouped image must also have an entirely
white bounding rectangle. Page discovery and figure detection evidence record
the exclusions. `forcePages` and `geometry: "force"` still request table
discovery. The default `vision: "confirm-all"` still checks real tables.

A table needs at least one value other than whitespace or control characters.
`0`, `-`, qualifiers, leading zeros and empty rows in sparse tables survive.
A complete visual read can reject an empty grid. Missing or unreadable cells
alone do not establish a blank. Unresolved reads stay in the evidence even
when they supply no values to export. The table counts describe exported
occurrences. The work plan records outstanding checks.

## Offline PDF benchmark

For real tables, maps, and scans with reviewed answers, see
[Benchmark geological reports](geology-benchmark.md).

`uv run --frozen python scripts/benchmark_pdf.py .venv/measurements --repeat 5`
creates ten PDFs, parses them with the default profile, and writes each run's
products and manifest under a new directory. `mixed.pdf` contains field data
and unused form fields. Its first measured result is `mixed/0/manifest.json`.
`scan.pdf` and `log.pdf` contain table sheets. `map-table.pdf` contains
a map and a table in the same raster. Its scripted page response misses
the map labels. `map.pdf`, `inset.pdf`, and `textless.pdf` cover a full-page
map, a partial crop, and a drawing without labels.

`benchmark.json` reports elapsed times after a warm-up, calls by kind, product
counts and bytes, and table rows and confirmations. `duplicateImageBytes`
counts every PNG after the first with the same digest within a result.
`productBytes` excludes `manifest.json`.
The timer covers the adapter, indexes, validation, and manifest
publication. It excludes fixture generation, job startup, and network traffic.
The model returns scripted answers. `--latency-ms` adds an optional delay
per call. These measurements do not predict live model speed or accuracy.

The same script runs against the previous service code without switching
branches. From the repository root, use a fresh output directory for each run:

```sh
uv sync --frozen
git archive --format=zip --output=.venv/baseline.zip 9dccaf5 preprocessing
PYTHONPATH=.venv/baseline.zip .venv/bin/python scripts/benchmark_pdf.py .venv/before
PYTHONPATH=. .venv/bin/python scripts/benchmark_pdf.py .venv/after
```

For paired measurements, alternate the order of the last two commands and
use `--repeat 1` for both. The manifests report PDF adapter versions `6`
and `7`, respectively.
