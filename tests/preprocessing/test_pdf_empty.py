import csv
import json

import pytest
from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from test_formats import Model, extract
from test_pdf_recovery import ROWS, Context, resume_context, seal_pdf, visual

from preprocessing.contracts import default_profile
from preprocessing.errors import ServiceError
from preprocessing.formats.pdf import PDFAdapter
from preprocessing.indexes import build_indexes
from preprocessing.results import make_manifest
from preprocessing.resume_evidence import validate_resume_output


def document(tmp_path, *, grid=True, image=None, value=None, bleed=False):
    path = tmp_path / "report.pdf"
    pdf = canvas.Canvas(str(path), pagesize=(300, 400))
    pdf.drawString(20, 370, "Field observations")
    pdf.line(20, 350, 280, 350)
    if grid:
        pdf.grid([-1 if bleed else 20, 120, 220], (250, 290, 330))
    if value:
        pdf.drawString(125, 265, value)
    if image in {"blank", "tiles", "scan"}:
        raster = Image.new("RGB", (160, 60), "white")
        if image == "scan":
            ImageDraw.Draw(raster).text((4, 5), "Code       Value\n001         1.2300", fill="black")
        pdf.drawImage(ImageReader(raster), 30, 260, 160, 60)
        if image == "tiles":
            pdf.drawImage(ImageReader(raster), 190, 260, 80, 60)
    if image == "tally":
        pdf.line(45, 265, 45, 278)
    if image == "background":
        pdf.drawImage(ImageReader(Image.new("RGB", (200, 300), "white")), 20, 40, 200, 300)
    pdf.showPage()
    pdf.save()
    return path


def publish(path, tmp_path, model, **policy):
    profile = default_profile()
    profile["options"]["tableRecovery"].update(policy)
    result, output = extract(path, tmp_path, model, profile)
    build_indexes(result, output, profile["limits"])
    return make_manifest({"id": "job_test", "source": {"filename": path.name}, "profile": profile}, result, output), output


def assert_no_tables(result):
    assert result["tables"] == []
    assert result["coverage"]["tableConfirmation"]["discoveredTables"] == 0
    assert result["coverage"]["tableDiscovery"]["acceptedOccurrences"] == 0
    assert not any(p["kind"] in {"table-export", "typed-table", "table-structure"} for p in result["products"])


@pytest.mark.parametrize("grid,image", [(False, None), (True, None), (False, "blank"), (False, "tiles"),
                                        (False, "background")])
def test_decoration_only_needs_no_model_or_empty_product(tmp_path, grid, image):
    model = Model()
    result, output = publish(document(tmp_path, grid=grid, image=image), tmp_path, model)
    assert not model.calls
    assert_no_tables(result)
    assert result["figures"] == []
    assert result["outcome"] == "succeeded"
    assert all(p["bytes"] for p in result["products"])
    assert json.loads((output / "tables/evidence/page_0001.discovery.json").read_text())["exclusions"]


def test_one_value_and_all_original_blanks_survive_off_policy(tmp_path):
    model = Model()
    result, output = publish(document(tmp_path, value="0"), tmp_path, model, vision="off")
    assert not model.calls
    assert list(csv.reader((output / result["tables"][0]["csvPath"]).open())) == [["", ""], ["", "0"]]


@pytest.mark.parametrize("image", ["scan", "tally"])
def test_ink_inside_native_empty_grid_survives_one_read_budget(tmp_path, image):
    model = Model()
    result, output = publish(document(tmp_path, image=image), tmp_path, model, maxAdditionalPasses=0)
    assert len(result["tables"]) == 1
    table = result["tables"][0]
    assert list(csv.reader((output / table["csvPath"]).open())) == ROWS
    assert table["confirmation"]["state"] == "unresolved"
    assert result["outcome"] == "partial"


@pytest.mark.parametrize("blank", ["", " \n\u00a0", "\u200b\ufeff", None])
def test_forced_empty_reads_are_evidence_not_agreed_exports(tmp_path, blank):
    class Blank(Model):
        def model(self, operation, refs):
            response = super().model(operation, refs)
            if operation["kind"] != "table-scout":
                response["text"] = visual([[blank, blank], [blank, blank]])
            return response

    model = Blank()
    result, output = publish(document(tmp_path), tmp_path, model, forcePages=[1])
    assert [op["kind"] for op, _ in model.calls][:2] == ["table-scout", "table-confirmation"]
    assert_no_tables(result)
    assert result["coverage"]["tableConfirmation"]["agreed"] == 0
    assert (output / "tables/evidence/page_0001.candidates.jsonl").stat().st_size
    assert result["outcome"] == ("partial" if blank is None else "succeeded")


def test_print_bleed_does_not_fail_the_alternate_crop(tmp_path):
    model = Model()
    result, _ = publish(document(tmp_path, value="0", bleed=True), tmp_path, model, geometry="force", vision="off")
    assert result["tables"]
    assert "TABLE_GEOMETRY_FAILED" not in {f["code"] for f in result["findings"]}


def test_publication_rejects_blank_typed_table_even_on_reuse(tmp_path):
    path = document(tmp_path, value="0")
    profile = default_profile()
    profile["options"]["tableRecovery"]["vision"] = "off"
    result, output = extract(path, tmp_path, Model(), profile)
    build_indexes(result, output, profile["limits"])
    typed = output / result["tables"][0]["typedPath"]
    typed.write_text(typed.read_text().replace('"0"', '" "'))
    with pytest.raises(ServiceError, match="no readable values"):
        make_manifest({"id": "job_test", "source": {"filename": path.name}, "profile": profile}, result, output)


def test_one_header_rule_and_two_aligned_rows_still_trigger_scout(tmp_path):
    path = tmp_path / "mini.pdf"
    pdf = canvas.Canvas(str(path), pagesize=(300, 400))
    for i, row in enumerate(ROWS):
        for j, value in enumerate(row):
            pdf.drawString(30 + 100 * j, 310 - 25 * i, value)
    pdf.line(20, 300, 220, 300)
    pdf.showPage()
    pdf.save()
    model = Model()
    publish(path, tmp_path, model)
    assert [op["kind"] for op, _ in model.calls] == ["table-scout"]


def test_white_image_only_page_skips_ocr_but_keeps_inventory(tmp_path):
    path = tmp_path / "empty.pdf"
    pdf = canvas.Canvas(str(path), pagesize=(300, 400))
    pdf.drawImage(ImageReader(Image.new("RGB", (300, 400), "white")), 0, 0, 300, 400)
    pdf.showPage()
    pdf.save()
    model = Model()
    result, output = extract(path, tmp_path, model)
    assert not model.calls
    assert json.loads((output / "text/pages.jsonl").read_text())["outcome"] == "succeeded"
    assert not result["figures"]


def test_unreadable_occurrence_without_export_can_resume(tmp_path):
    snapshot = {"path": str(document(tmp_path, image="tally"))}
    profile = default_profile()
    policy = profile["options"]["tableRecovery"]
    policy["maxAdditionalPasses"] = 0
    first_dir, second_dir = tmp_path / "first", tmp_path / "second"
    first = PDFAdapter().extract(snapshot, profile, first_dir, Context([visual([[None, None]])]))
    assert_no_tables(first)
    assert seal_pdf(first, first_dir, profile, "job_first")["outcome"] == "partial"
    plan = json.loads((first_dir / "work-plan.json").read_text())
    context = resume_context(first, plan, second_dir, first_dir)
    context.resume["maxAdditionalPasses"] = policy["maxAdditionalPasses"] = 2
    second = PDFAdapter().extract(snapshot, profile, second_dir, context)
    assert [op["kind"] for op in context.calls] == ["table-reread", "table-reread"]
    assert second["tables"][0]["confirmation"]["state"] == "agreed"
    validate_resume_output(second, second_dir, context.resume)
