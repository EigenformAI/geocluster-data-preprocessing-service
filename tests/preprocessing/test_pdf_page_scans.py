import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from test_table_recovery_service import (
    PDF_ROWS,
    TableEngine,
    assert_self_contained,
    finished_job,
    resume_request,
    sealed_tree,
)

from preprocessing.contracts import default_profile
from preprocessing.errors import ServiceError
from preprocessing.formats.pdf import PDFAdapter, Renderer
from preprocessing.indexes import build_indexes
from preprocessing.results import make_manifest
from preprocessing.service import Service

TEXT = 'Station readings\nCode Value\n001 1.2300'
TABLE = {'bounds': [50, 200, 950, 600], 'rows': PDF_ROWS[1]}


def scan(path, *, inset=0, overlay=None, tiled=False, map_position=None):
    pdf = canvas.Canvas(str(path), pagesize=(200, 250))
    with Image.new('RGB', (200, 250), 'white') as image:
        draw = ImageDraw.Draw(image)
        draw.text((10, 20), 'Station readings', fill='black')
        for i, row in enumerate(PDF_ROWS[1]):
            for j, cell in enumerate(row):
                draw.text((15 + j * 85, 60 + i * 40), cell, fill='black')
        if map_position == 'shaded':
            draw.rectangle((104, 115, 170, 125), fill='black')
        if map_position == 'below':
            draw.polygon([(25, 150), (150, 180), (120, 220)], fill='#bca')
            draw.text((30, 152), 'Fault', fill='black')
        if map_position == 'beside':
            draw.text((191, 60), 'N', fill='black')
        if map_position == 'title':
            draw.text((191, 20), 'N', fill='black')
        if map_position == 'above':
            draw.rectangle((5, 1, 190, 50), fill='#bca')
            draw.text((20, 15), 'North fault', fill='black')
        if map_position == 'annotation':
            draw.text((160, 100), '01', fill='black')
        if tiled:
            for x in (0, 100):
                pdf.drawImage(ImageReader(image.crop((x, 0, x + 100, 250))), x, 0, 100, 250)
        else:
            pdf.drawImage(ImageReader(image), inset, 0, 200 - inset, 250)
    if overlay:
        pdf.drawString(10, 10, overlay)
    pdf.showPage()
    pdf.save()


class Reader:
    def __init__(self, page=None, figure='Legend 001'):
        self.calls = []
        self.page = page if page is not None else json.dumps({'text': TEXT, 'tables': [TABLE]})
        self.figure = figure

    def model(self, operation, refs):
        kind = operation['kind']
        self.calls.append(kind)
        assert Path(refs[0]['path']).is_file()
        if kind == 'page-ocr':
            response = self.page
        elif kind == 'table-confirmation':
            assert '1.2300' not in operation['prompt']
            response = json.dumps({'tablePresent': True, 'rowCount': 2, 'columnCount': 2, 'cells': [
                {'row': i, 'column': j, 'text': cell}
                for i, row in enumerate(PDF_ROWS[1], 1) for j, cell in enumerate(row, 1)]})
        elif kind == 'table-scout':
            response = '{"tables":[]}'
        elif kind == 'figure-ocr':
            response = 'invalid' if self.figure is None else json.dumps({'text': self.figure})
        else:
            assert kind == 'figure-description'
            response = 'Station record'
        return {'text': response, 'operationId': kind + '-operation'}


def publish(root, reader, *, profile=None, **layout):
    path = root / 'report.pdf'
    scan(path, **layout)
    profile = profile or default_profile()
    output = root / 'out'
    result = PDFAdapter().extract({'path': str(path)}, profile, output, reader)
    build_indexes(result, output, profile['limits'])
    return make_manifest({'id': 'job_scan', 'source': {}, 'profile': profile}, result, output)


def test_identical_scan_keeps_one_read_and_a_real_figure_description(tmp_path):
    reader = Reader()
    manifest = publish(tmp_path, reader)
    assert reader.calls == ['page-ocr', 'table-confirmation', 'figure-description']
    assert manifest['outcome'] == 'succeeded'
    assert manifest['tables'][0]['confirmation'] == {'state': 'agreed', 'basis': 'ocr-vision'}
    figure, = manifest['figures']
    assert figure['detection'] == 'embedded-image'
    products = {p['path']: p for p in manifest['products']}
    assert products[figure['imagePath']]['kind'] == 'page-image'
    assert products[figure['ocrPath']]['kind'] == 'page-ocr'
    assert not any(p['kind'] in {'figure-image', 'figure-ocr', 'figure-ocr-response'} for p in products.values())
    assert figure['ocrStatus'] == 'succeeded' and figure['ocrSource'] == 'page-ocr'
    assert products[figure['ocrPath']]['model']['operationId'] == 'page-ocr-operation'
    output = tmp_path / 'out'
    assert (output / figure['ocrPath']).read_text() == TEXT
    assert (output / figure['interpretationPath']).read_text() == 'Station record'
    assert not list((output / 'figures').glob('*.png'))
    index = (output / 'indexes/figure_000001.md').read_text()
    assert 'page OCR' in index and figure['imagePath'] in index and figure['ocrPath'] in index
    units = {u['kind']: u for u in json.loads((output / 'work-plan.json').read_text())['units']}
    assert units['page-ocr']['id'] in units['figure-ocr']['dependencies']
    assert units['figure-ocr']['state'] == 'completed'


@pytest.mark.parametrize('layout', [
    {'inset': 10}, {'inset': .1}, {'overlay': 'Figure 1. Survey area'}, {'overlay': 'Page 1'}, {'tiled': True},
    {'map_position': 'below'}, {'map_position': 'beside'},
    {'map_position': 'above'}, {'map_position': 'annotation'}, {'map_position': 'title'},
])
def test_distinct_figure_or_additional_ink_keeps_figure_read(tmp_path, layout):
    reader = Reader()
    figure, = publish(tmp_path, reader, **layout)['figures']
    assert reader.calls[-2:] == ['figure-ocr', 'figure-description']
    assert (tmp_path / 'out' / figure['ocrPath']).read_text() == reader.figure
    if 'inset' in layout:
        assert figure['imagePath'].startswith('figures/')


@pytest.mark.parametrize('page', [
    '{"text":"North","tables":[]}', '{"text":"","tables":[]}', 'bad response',
    json.dumps({'text': 'Station readings', 'tables': [TABLE]}),
])
def test_page_image_alone_does_not_replace_figure_read(tmp_path, page):
    reader = Reader(page)
    result = publish(tmp_path, reader)
    figure, = result['figures']
    assert reader.calls[-2:] == ['figure-ocr', 'figure-description']
    assert figure['imagePath'] == 'text/page_0001.png'
    assert (tmp_path / 'out' / figure['ocrPath']).read_text() == reader.figure
    assert result['outcome'] == ('partial' if page == 'bad response' else 'succeeded')


@pytest.mark.parametrize('right', [111, 123, 156])
def test_estimated_edge_in_value_keeps_last_digit_and_excludes_annotation(tmp_path, right):
    table = TABLE | {'bounds': [50, 200, right * 5, 600]}
    reader = Reader(json.dumps({'text': TEXT, 'tables': [table]}))
    result = publish(tmp_path, reader, map_position='annotation')
    crop, = [p for p in result['products'] if p['kind'] == 'table-image']
    # The last zero ends at x=131 points. A separate annotation starts at 160.
    left, _, end, _ = crop['render']['bbox']
    assert 132 < end < 160
    with Image.open(tmp_path / 'out' / crop['path']) as image:
        last = round((126 - left) * crop['render']['pixelsPerPoint'])
        assert image.crop((last, 0, image.width, image.height)).getextrema()[0][0] < 100
        assert image.crop((image.width - 3, 0, image.width, image.height)).getextrema()[0][0] == 255
    assert reader.calls.count('table-confirmation') == 1


def test_scan_does_not_expand_into_an_adjacent_table(tmp_path):
    tables = [TABLE | {'bounds': box} for box in ([50, 200, 795, 600], [800, 200, 975, 600])]
    reader = Reader(json.dumps({'text': TEXT, 'tables': tables}))
    result = publish(tmp_path, reader, map_position='annotation')
    assert [t['confirmation']['state'] for t in result['tables']] == ['unresolved', 'unresolved']
    assert 'table-confirmation' not in reader.calls


def test_no_clear_edge_keeps_page_read_unconfirmed(tmp_path):
    table = TABLE | {'bounds': [50, 200, 555, 600]}
    reader = Reader(json.dumps({'text': TEXT, 'tables': [table]}))
    result = publish(tmp_path, reader, map_position='shaded')
    assert result['tables'][0]['confirmation']['state'] == 'unresolved'
    assert 'table-confirmation' not in reader.calls


@pytest.mark.parametrize('scout', [None, {'bounds': [50, 200, 750, 600]},
                                    {'bounds': TABLE['bounds'], 'orientation': 90}])
def test_repeated_crop_cannot_replace_a_conflicting_page_value(tmp_path, scout):
    class Conflict(Reader):
        def model(self, operation, refs):
            if operation['kind'] == 'table-scout':
                self.calls.append(operation['kind'])
                return {'text': json.dumps({'tables': [scout]})}
            if operation['kind'] in ('table-extraction', 'table-confirmation', 'table-reread'):
                self.calls.append(operation['kind'])
                return {'text': json.dumps({'tablePresent': True, 'rows': [['Code', 'Value'], ['001', '1.230']]})}
            return super().model(operation, refs)

    reader = Conflict()
    profile = default_profile()
    if scout:
        profile['options']['tableRecovery']['forcePages'] = [1]
    result = publish(tmp_path, reader, profile=profile)
    table, = result['tables']
    assert table['confirmation'] == {'state': 'unresolved', 'basis': None}
    assert reader.calls.count('table-confirmation') == reader.calls.count('table-reread') == 1
    assert 'figure-ocr' in reader.calls and 'figure-description' in reader.calls
    assert result['outcome'] == 'partial'
    rows = (tmp_path / 'out' / table['typedPath']).read_text().splitlines()
    assert [[cell['value'] for cell in json.loads(row)['cells']] for row in rows] == PDF_ROWS[1]


def test_textless_page_still_publishes_the_detected_figure_without_descriptions(tmp_path):
    profile = default_profile()
    profile['options']['figureDescriptions'] = False
    reader = Reader('{"text":"","tables":[]}', figure='')
    result = publish(tmp_path, reader, profile=profile)
    assert result['outcome'] == 'succeeded'
    assert reader.calls == ['page-ocr', 'figure-ocr']
    figure, = result['figures']
    assert figure['imagePath'] == 'text/page_0001.png'
    assert figure['ocrPath'] is None and figure['interpretationStatus'] == 'not_applicable'


def test_rejected_reads_and_description_still_publish_only_the_detected_image(tmp_path):
    class Failed:
        def model(self, operation, refs):
            return {'text': ''}

    result = publish(tmp_path, Failed())
    assert result['outcome'] == 'partial'
    figure, = result['figures']
    assert figure['ocrStatus'] == figure['interpretationStatus'] == 'failed'
    assert figure['ocrPath'] is figure['interpretationPath'] is None
    assert [p['path'] for p in result['products'] if p['mediaType'] == 'image/png'] == [figure['imagePath']]


def test_lower_pixel_and_byte_limits_apply_to_shared_image(tmp_path):
    profile = default_profile()
    profile['limits']['pixels'] = 48_000
    result = publish(tmp_path, Reader(), profile=profile)
    image, = [p for p in result['products'] if p['kind'] == 'page-image']
    assert image['render']['width'] * image['render']['height'] <= 48_000
    assert result['figures'][0]['imagePath'] == image['path']
    profile['limits']['outputBytes'] = image['bytes'] - 1
    retry = tmp_path / 'smaller'
    retry.mkdir()
    with pytest.raises(ServiceError) as error:
        publish(retry, Reader(), profile=profile)
    assert error.value.code == 'RESOURCE_LIMIT'


class Engine(TableEngine):
    def __init__(self, reader):
        super().__init__()
        self.reader = reader
        self.fail_description = False

    async def start(self, oid, jid, generation, profile, refs, operation):
        answer = self.reader.model(operation, refs)
        if self.fail_description and operation['kind'] == 'figure-description':
            answer['text'] = ''
        await self.on_operation(oid, jid, {'state': 'completed', 'settlement': {'settled': True}})
        return dict(answer, operationId=oid)


async def test_figure_retry_preserves_successful_description(tmp_path):
    scan(tmp_path / 'scan.pdf')
    reader = Reader('{"text":"Traverse map","tables":[]}', figure=None)
    service = Service(tmp_path / 'state', tmp_path, engine=Engine(reader))
    await service.start()
    try:
        parent, first = await finished_job(service, {'source': {'kind': 'workspace-file', 'path': 'scan.pdf'}})
        assert parent['state'] == 'partial' and first['figures'][0]['ocrStatus'] == 'failed'
        reader.calls.clear()
        reader.figure = 'Traverse map\nN'
        child, second = await finished_job(service, resume_request(parent))
        assert child['state'] == 'succeeded' and reader.calls == ['figure-ocr']
        _, products, _ = assert_self_contained(service, child, second)
        figure, = second['figures']
        path = figure['interpretationPath']
        original = next(p for p in first['products'] if p['path'] == path)
        assert products[path]['model'] == original['model']
        assert products[path]['sha256'] == original['sha256']
    finally:
        await service.close()


async def test_resume_retries_only_description_using_published_page_and_force_reads_again(tmp_path):
    scan(tmp_path / 'scan.pdf')
    reader = Reader()
    engine = Engine(reader)
    engine.fail_description = True
    service = Service(tmp_path / 'state', tmp_path, engine=engine)
    await service.start()
    try:
        parent, first = await finished_job(service, {'source': {'kind': 'workspace-file', 'path': 'scan.pdf'}})
        assert parent['state'] == 'partial'
        _, before = sealed_tree(service, parent)
        _, old_products, _ = assert_self_contained(service, parent, first)
        reader.calls.clear()
        engine.fail_description = False
        child, second = await finished_job(service, resume_request(parent))
        assert child['state'] == 'succeeded' and reader.calls == ['figure-description']
        _, products, units = assert_self_contained(service, child, second)
        figure, = second['figures']
        assert units[figure['id'] + ':figure-ocr']['reusedFromJob'] == parent['id']
        assert child['documents']['state'] == 'ready'
        for key in ('imagePath', 'ocrPath', 'interpretationPath'):
            path = figure[key]
            sealed, item = service.product(child['id'], products[path]['id'])
            assert sealed.read_bytes() == (tmp_path / 'state' / child['documents']['path'] / path).read_bytes()
            if key != 'interpretationPath':
                assert item['id'] != old_products[path]['id']
                assert sealed.read_bytes() == before[path]
        reader.calls.clear()
        reader.page = 'rejected'
        forced, third = await finished_job(service, resume_request(child, forcePages=[1]))
        assert forced['state'] == 'partial'
        assert reader.calls == ['page-ocr', 'table-scout', 'figure-ocr', 'figure-description']
        _, products, _ = assert_self_contained(service, forced, third)
        assert figure['ocrPath'] not in products
        assert products[third['figures'][0]['ocrPath']]['kind'] == 'figure-ocr'
        assert sealed_tree(service, parent)[1] == before
    finally:
        await service.close()


@pytest.mark.parametrize('rotated', [False, True])
def test_photographed_pages_are_sent_within_the_model_image_limit(tmp_path, rotated):
    """A camera photo saved as a PDF renders to far more bytes than a model call accepts."""
    import os
    budget = 300_000
    photo = Image.frombytes('RGB', (600, 800), os.urandom(600 * 800 * 3))
    pdf = canvas.Canvas(str(tmp_path / 'source.pdf'), pagesize=(600, 800))
    pdf.drawImage(ImageReader(photo), 0, 0, 600, 800)
    pdf.showPage()
    pdf.save()
    renderer = Renderer(str(tmp_path / 'source.pdf'), 16_000_000, budget)
    try:
        whole = renderer.render(0, tmp_path / 'page.png')
        region = renderer.render_region(0, tmp_path / 'region.png', [60, 80, 360, 480], orientation=90 if rotated else 0)
    finally:
        renderer.close()
    for name, render in (('page.png', whole), ('region.png', region)):
        assert (tmp_path / name).stat().st_size <= budget
        with Image.open(tmp_path / name) as image:
            assert image.size == (render['width'], render['height'])
    assert renderer.whole_page({'bounds': {'bbox': [0, 0, 600, 800]}},
                               {'source': {'bounds': {'bbox': [0, 0, 600, 800]}}, 'render': whole})
    # Positions in the smaller image still map to the same place on the page.
    a, b, c, d, e, f = region['imageToPage']
    corners = [(a * x + c * y + e, b * x + d * y + f) for x, y in ((0, 0), (region['width'], region['height']))]
    assert sorted(v[0] for v in corners) == pytest.approx([60, 360], abs=2)
    assert sorted(v[1] for v in corners) == pytest.approx([80, 480], abs=2)
