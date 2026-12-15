# Benchmark geological reports

Use this regression check to compare local PDF extraction on twelve pages
from four US Geological Survey reports. A passing run preserves the baseline.
It can still misplace hundreds of values.

## Prepare the cache once

From the repository root, install the locked service and the separate
Tesseract wheel. The reference environment uses Linux x86-64 and Python 3.14.

```sh
uv sync --frozen
uv pip install --only-binary :all: tesserocr==2.13.0
.venv/bin/python -m scripts.geology fetch .venv/geology-cache
```

`fetch` downloads the four original reports and the English recognition
weights. [Source pins](../scripts/geology/sources.json) list the titles,
public URLs, filenames, and SHA-256 checksums. The repository contains
annotations only. Keep downloads and derived pages local. The reports can
include credited third-party material.

If a source moves, copy a byte-identical file into the cache under the
listed name. Both commands reject checksum mismatches. Check a replacement
against the annotated pages before changing any pin. If you run `uv sync`
again, reinstall the separate wheel.

## Run offline

```sh
.venv/bin/python -m scripts.geology run .venv/geology-cache .venv/geology-before
```

Use a **new** output directory each time. Exit status `0` means every case
met its [thresholds](../scripts/geology/gates.json). A regression returns
`1` and lists the affected cases. Missing inputs or an interrupted run
also fail. Only compare complete runs with `report.json`.

To try another local service revision, substitute its commit for `REV`.
Use matching dependencies. `-P` lets the archive take priority over the
working copy. Check `adapterVersion`, `packages`, `tesseract`, `truthSha256`,
and the input hashes in both reports.

```sh
git archive --format=zip --output=.venv/service.zip REV preprocessing
PYTHONPATH=.venv/service.zip:. .venv/bin/python -P -m scripts.geology run .venv/geology-cache .venv/geology-after
```

## Investigate a difference

1. Open `report.json`. Each entry in `cases` links a case name to the
   original filename and one-based PDF page. For example, `assays` uses
   `stibnite.pdf` page 22, printed page 19.
2. Compare `pages/assays.pdf` with the two panels in
   [truth.json](../scripts/geology/truth.json). PDFium copies each whole
   physical page with its existing text and images. The runner fixes the
   new document's creation time and file identifier for repeatable hashes.
3. Open `assays/manifest.json`. Follow `typedPath` for the exported cells
   and `evidencePaths.structure` for their positions. In `report.json`,
   `details[].errors` gives `[row, column, problem, expected, actual]`.
   `regions` gives `[row, column, actual box, overlap]`. `unmatched`
   lists extra table identifiers.
4. For a scan, compare `calls` with the page and figure products. Equal
   pixel hashes and dimensions within a page indicate repeated recognition
   input. `imageProducts` and `imageBytes` measure published PNG files
   separately. Sharing a file can still leave two recognition calls.

## What the scores mean

The runner calls `PDFAdapter`, builds indexes, and publishes a local
manifest for each page. Geometry uses the default automatic policy.
Tesseract reads text from actual page and figure images. It supplies no
structured tables. Visual scouting, independent confirmation, and figure
descriptions are off. The Stibnite scans have an existing text layer.
That layer can yield table cells even when new recognition misses them.
Missing cells count on **every** table page. Expect partial manifests
for unchecked tables. Failed page processing or missing scan transcription
fails the run.

- **Tables.** The nine reviewed grids cover all physical tables on these
  pages. The two assay panels count separately. Match the highest
  intersection over union above 0.5, once per disjoint region, in manifest
  order for ties. Unmatched grids count as missed or extra. The five
  pages without tables include prose, map legends, and sample labels.
- **Values.** `exact` requires the right table, row, column, and string.
  Count from one, including headers. Collapse whitespace, retain case,
  qualifiers, signs, punctuation, and trailing zeros. Join wrapped lines
  in one cell. Write subscripts, superscripts, and footnote letters inline.
  A merged heading counts once. `null` in the reference marks an unscored
  position, where an exported value counts as extra. Empty and unavailable
  readings miss expected text. `exact + missing + wrong = expected`.
  `extra` includes all nonempty cells in unmatched tables. `values` counts
  matching strings with multiplicity within matched tables regardless of
  position. Repeated readings can inflate this diagnostic.
- **Physical evidence.** `regions` in the reference are selected
  `[row, column, box]` checks. All boxes use `[left, top, right, bottom]`
  in PDF points from the displayed page's upper left. For unruled cells,
  the reviewed region approximates a column slot around the printed line.
  `aligned` requires overlap above 0.5 by intersection over union with the
  structure cell at that address. `located` also requires the exact value.
  The physical sample covers 44 cells.
- **Maps and text.** `covered` requires a figure image covering at least
  95 percent of the marked map or diagram. A page-sized image qualifies.
  Image pixels must match the corresponding crop from an independent
  render of the pinned original at two pixels per point.
  Other figure images count as extra, including scans of prose.
  `textHits` counts selected labels and phrases on word boundaries,
  ignoring case and whitespace differences. Use only native page text for
  digital pages and only new page recognition for scans. The runner checks
  the input pixel hash and output text hash of the page call. The map checks
  include scale bars, sample identifiers, and legend terms. They measure
  presence anywhere on that page, not georeferencing or symbol associations.
- **Cost and time.** `seconds` covers extraction through the manifest,
  including measurement overhead. `ocrSeconds` measures local recognizer
  calls inside that interval. `pixels` counts repeated inputs. There are
  zero paid requests. Job startup, network, fixture generation, scoring,
  and whole-document behavior are outside this check. The adapter exposes
  no earlier consumer publication, so `firstUsefulSeconds` is null.
  Use repeated paired runs for timing comparisons. Time is advisory.

## Reference run

At `9dccaf5` with Tesseract 5.5.4, the adapter found all nine grids and
exported nine extra tables. It matched 1,333 of 1,503 values ignoring
position, but only 778 at the correct address. There were 195 omissions,
530 wrong readings, and 356 extra cells. Physical checks passed for 29
of 44 cells. The pyroxene table lost a heading row and produced six extra
strips. The two-column article produced a false table.

All four marked figures had image coverage. Four additional images came
from a forward caption and three scanned pages without figures. The runner
found 45 of 56 text anchors. Only the scale matched on the sample map.
Thirteen recognition calls included five duplicate pixel inputs.

To extend the suite, render the original physical page and transcribe every
grid before scoring. Review the transcription and selected cell rectangles
against the image at high zoom. Preserve printed anomalies, such as
`Chromium (Cd)` in Stibnite Table 1. Record the reviewed values separately
from any changes to the thresholds. Run the scorer controls with
`.venv/bin/python -m pytest tests/preprocessing/test_geology_benchmark.py`.
