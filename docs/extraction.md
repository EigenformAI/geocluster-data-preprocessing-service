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
creates five PDFs, parses them with the default profile, and writes each run's
products and manifest under a new directory. `mixed.pdf` contains field data
and unused form fields. Its first measured result is `mixed/0/manifest.json`.
`benchmark.json` reports elapsed times after a warm-up, model calls, and
product counts. The timer covers the adapter, indexes, validation, and manifest
publication. It excludes fixture generation, job startup, and network traffic.
The model returns scripted answers. `--latency-ms` adds an optional delay
per call. These measurements do not predict live model speed or accuracy.

The same script runs against the previous service code without switching
branches. From the repository root, use a fresh output directory for each run:

```sh
uv sync --frozen
git archive --format=zip --output=.venv/baseline.zip c212742 preprocessing
PYTHONPATH=.venv/baseline.zip .venv/bin/python scripts/benchmark_pdf.py .venv/before
PYTHONPATH=. .venv/bin/python scripts/benchmark_pdf.py .venv/after
```

For paired measurements, alternate the order of the last two commands and
use `--repeat 1` for both. The manifests report PDF adapter versions `5`
and `6`, respectively.
