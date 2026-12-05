"""
Typed areas: the layout of a PDF (figures, tables, areas to ignore) is sent
to GROBID with it, as the JSON array of the ``typedAreas`` form field.

The areas of ``paper.pdf`` come from ``paper.typed_areas.json`` - next to the
PDF or in ``typed_areas_dir`` - or from a layout server the PDF is posted to.
A document they were asked for and cannot be had for is not sent to GROBID:
it gets an error marker, so that a later run processes it again.
"""
import http.server
import io
import json
import os
import re
import subprocess
import sys
import threading
import zipfile
from unittest.mock import Mock, patch

import pytest
import requests

from grobid_client.grobid_client import GrobidClient, main
from tests.resources import TEST_DATA_PATH

AREAS = [
    {"page": 1, "x": 100.0, "y": 200.0, "width": 300.0, "height": 150.0, "type": "figure"},
    {"page": 2, "x": 50.0, "y": 60.0, "width": 400.0, "height": 90.0, "type": "table"},
]
# What a layout server answers: the areas, among other things
LAYOUT = {"elements": AREAS, "pages": 2}
LAYOUT_URL = "http://layout:8000/process"
TEI = open(os.path.join(TEST_DATA_PATH, '0046d83a-edd6-4631-b57c-755cdcce8b7f.tei.xml'), encoding='utf8').read()
SERVICE = 'processFulltextDocument'


def _client():
    with patch.object(GrobidClient, '_configure_logging'):
        client = GrobidClient(check_server=False)
    client.logger = Mock()
    client.config['sleep_time'] = 0
    return client


def _grobid(client, text='<TEI/>'):
    """Stand in for GROBID: every post is answered 200."""
    return patch.object(client, 'post', return_value=(Mock(text=text), 200))


def _layout_server(answer=LAYOUT, status=200, **kwargs):
    """Stand in for the layout server, which the client posts to with requests.post."""
    response = Mock(status_code=status)
    response.json.return_value = answer
    return patch('grobid_client.grobid_client.requests.post', return_value=response, **kwargs)


def _sent(post):
    """The typed areas of the last request to GROBID, or None when it had none."""
    data = post.call_args.kwargs['data']
    return json.loads(data['typedAreas']) if 'typedAreas' in data else None


def _pdf(directory, name='paper.pdf', areas=None):
    directory.mkdir(parents=True, exist_ok=True)
    pdf = directory / name
    pdf.write_bytes(b'%PDF')
    if areas is not None:
        (directory / f'{pdf.stem}.typed_areas.json').write_text(json.dumps(areas))
    return pdf


# ---------------------------------------------------------------------------
# Areas read from a file
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('content', [AREAS, LAYOUT, []])
def test_areas_next_to_the_pdf_are_sent(tmp_path, content):
    pdf = _pdf(tmp_path, areas=content)
    client = _client()
    with _grobid(client) as post:
        _, status, _ = client.process_pdf(SERVICE, str(pdf), typed_area=True)
    assert status == 200
    assert _sent(post) == (content['elements'] if isinstance(content, dict) else content)


def test_a_directory_of_areas_is_enough_to_ask_for_them(tmp_path):
    pdf = _pdf(tmp_path / 'pdfs')
    areas = tmp_path / 'areas'
    areas.mkdir()
    (areas / 'paper.typed_areas.json').write_text(json.dumps(AREAS))
    client = _client()
    with _grobid(client) as post:
        client.process_pdf(SERVICE, str(pdf), typed_areas_dir=str(areas))
    assert _sent(post) == AREAS


def test_nothing_is_read_or_sent_unless_asked(tmp_path):
    pdf = _pdf(tmp_path, areas=AREAS)
    client = _client()
    with _grobid(client) as post:
        client.process_pdf(SERVICE, str(pdf))
    assert _sent(post) is None


def test_a_document_without_areas_is_not_sent(tmp_path):
    pdf = _pdf(tmp_path)
    client = _client()
    with _grobid(client) as post:
        name, status, text = client.process_pdf(SERVICE, str(pdf), typed_area=True)
    assert (name, status) == (str(pdf), GrobidClient.TYPED_AREAS_FAILED)
    assert 'paper.typed_areas.json not found' in text
    post.assert_not_called()


def test_the_json_output_of_the_client_is_not_taken_for_areas(tmp_path):
    """paper.json is what --json writes: it must be neither read nor needed."""
    pdf = _pdf(tmp_path)
    (tmp_path / 'paper.json').write_text(json.dumps(AREAS))
    client = _client()
    with _grobid(client) as post:
        _, status, _ = client.process_pdf(SERVICE, str(pdf), typed_area=True)
    assert status == GrobidClient.TYPED_AREAS_FAILED
    post.assert_not_called()


@pytest.mark.parametrize('content', ['{"biblio": {}, "body_text": []}', '{"elements": {"a": 1}}',
                                     '"figure"', '[{"page": 1,'])
def test_a_file_that_is_not_an_array_of_areas_is_refused(tmp_path, content):
    """GROBID drops such a field without a word, so the client must not send it."""
    pdf = _pdf(tmp_path)
    (tmp_path / 'paper.typed_areas.json').write_text(content)
    client = _client()
    with _grobid(client) as post:
        _, status, _ = client.process_pdf(SERVICE, str(pdf), typed_area=True)
    assert status == GrobidClient.TYPED_AREAS_FAILED
    post.assert_not_called()


# ---------------------------------------------------------------------------
# Areas asked to a layout server
# ---------------------------------------------------------------------------

def test_the_answer_of_the_layout_server_is_sent_and_kept(tmp_path):
    pdf = _pdf(tmp_path)
    client = _client()
    with _grobid(client) as post, _layout_server() as layout:
        _, status, _ = client.process_pdf(SERVICE, str(pdf), typed_area_server=LAYOUT_URL)
    assert status == 200
    assert _sent(post) == AREAS
    # the URL is used as given, and the PDF posted under its own name
    (url,), kwargs = layout.call_args
    assert url == LAYOUT_URL
    assert kwargs['files']['file'][0] == 'paper.pdf'
    assert kwargs['timeout'] == client.config['timeout']
    # the whole answer is kept, for the runs that will do without the server
    assert json.loads((tmp_path / 'paper.typed_areas.json').read_text()) == LAYOUT


def test_the_answer_is_kept_in_the_directory_of_areas(tmp_path):
    pdf = _pdf(tmp_path / 'pdfs')
    areas = tmp_path / 'areas'
    client = _client()
    with _grobid(client), _layout_server():
        client.process_pdf(SERVICE, str(pdf), typed_areas_dir=str(areas), typed_area_server=LAYOUT_URL)
    assert os.listdir(areas) == ['paper.typed_areas.json']
    assert os.listdir(tmp_path / 'pdfs') == ['paper.pdf']

    # and is what a run without the server then reads
    with _grobid(client) as post:
        client.process_pdf(SERVICE, str(pdf), typed_areas_dir=str(areas))
    assert _sent(post) == AREAS


@pytest.mark.parametrize('server', [
    dict(status=500),
    dict(answer={"error": "no layout"}),
    dict(side_effect=requests.exceptions.ConnectionError('refused')),
    dict(side_effect=requests.exceptions.ReadTimeout('too slow')),
])
def test_a_failing_layout_server_fails_the_document(tmp_path, server):
    pdf = _pdf(tmp_path)
    client = _client()
    with _grobid(client) as post, _layout_server(**server):
        _, status, text = client.process_pdf(SERVICE, str(pdf), typed_area_server=LAYOUT_URL)
    assert status == GrobidClient.TYPED_AREAS_FAILED
    assert LAYOUT_URL in text
    post.assert_not_called()


def test_an_answer_that_is_not_json_fails_the_document(tmp_path):
    pdf = _pdf(tmp_path)
    client = _client()
    with _grobid(client) as post, _layout_server() as layout:
        layout.return_value.json.side_effect = ValueError('Expecting value')
        _, status, _ = client.process_pdf(SERVICE, str(pdf), typed_area_server=LAYOUT_URL)
    assert status == GrobidClient.TYPED_AREAS_FAILED
    post.assert_not_called()
    assert os.listdir(tmp_path) == ['paper.pdf']


def test_a_busy_grobid_does_not_ask_the_layout_server_again(tmp_path):
    pdf = _pdf(tmp_path)
    client = _client()
    answers = [(Mock(text='busy'), 503), (Mock(text='busy'), 503), (Mock(text='<TEI/>'), 200)]
    with patch.object(client, 'post', side_effect=answers) as post, _layout_server() as layout:
        _, status, _ = client.process_pdf(SERVICE, str(pdf), typed_area_server=LAYOUT_URL)
    assert status == 200
    assert post.call_count == 3
    assert layout.call_count == 1
    assert all(json.loads(call.kwargs['data']['typedAreas']) == AREAS for call in post.call_args_list)


# ---------------------------------------------------------------------------
# Documents that are not local files
# ---------------------------------------------------------------------------

def test_a_document_in_memory_finds_its_areas_by_name(tmp_path):
    (tmp_path / 'paper.typed_areas.json').write_text(json.dumps(AREAS))
    document = io.BytesIO(b'%PDF')
    document.name = 'sub/paper.pdf'
    client = _client()
    with _grobid(client) as post:
        client.process_pdf(SERVICE, document, typed_areas_dir=str(tmp_path))
    assert _sent(post) == AREAS


def test_a_document_in_memory_has_no_directory_of_its_own():
    client = _client()
    with _grobid(client) as post:
        _, status, text = client.process_pdf(SERVICE, b'%PDF', typed_area=True)
    assert status == GrobidClient.TYPED_AREAS_FAILED
    assert 'typed_areas_dir' in text
    post.assert_not_called()


def test_a_document_in_memory_is_posted_to_the_layout_server(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = _client()
    with _grobid(client) as post, _layout_server() as layout:
        client.process_pdf(SERVICE, b'%PDF', typed_area_server=LAYOUT_URL)
    assert _sent(post) == AREAS
    assert layout.call_args.kwargs['files']['file'][0] == GrobidClient.DEFAULT_IN_MEMORY_NAME
    # nowhere to keep the answer, and the working directory is not a place for it
    assert os.listdir(tmp_path) == []


def test_process_documents_sends_the_areas_of_each_document(tmp_path):
    documents = []
    for page, name in enumerate(('one', 'two'), start=1):
        (tmp_path / f'{name}.typed_areas.json').write_text(json.dumps([dict(AREAS[0], page=page)]))
        document = io.BytesIO(b'%PDF')
        document.name = f'{name}.pdf'
        documents.append(document)
    client = _client()
    sent = {}

    def post(url, files=None, data=None, **kwargs):
        sent[files['input'][0]] = json.loads(data['typedAreas'])
        return Mock(text='<TEI/>'), 200

    with patch.object(client, 'post', side_effect=post), patch.object(client, '_warn_on_engine_concurrency'):
        results = client.process_documents(SERVICE, documents, n=2, typed_areas_dir=str(tmp_path))
    assert [status for _, status, _ in results] == [200, 200]
    assert sent == {'one.pdf': [dict(AREAS[0], page=1)], 'two.pdf': [dict(AREAS[0], page=2)]}


def test_the_entries_of_an_archive_find_their_areas_in_the_directory(tmp_path):
    archive = tmp_path / 'batch.zip'
    with zipfile.ZipFile(archive, 'w') as zf:
        zf.writestr('a/with.pdf', b'%PDF')
        zf.writestr('a/without.pdf', b'%PDF')
    areas = tmp_path / 'areas'
    areas.mkdir()
    (areas / 'with.typed_areas.json').write_text(json.dumps(AREAS))
    out = tmp_path / 'out'
    client = _client()
    with _grobid(client) as post, patch.object(client, '_warn_on_engine_concurrency'):
        client.process_paths(SERVICE, [str(archive)], output=str(out), typed_areas_dir=str(areas))
    assert post.call_count == 1
    assert _sent(post) == AREAS
    assert sorted(os.listdir(out / 'a')) == ['with.grobid.tei.xml', 'without_424.txt']


# ---------------------------------------------------------------------------
# A whole run
# ---------------------------------------------------------------------------

def test_a_document_without_areas_leaves_a_marker_and_is_retried(tmp_path):
    src = tmp_path / 'in'
    _pdf(src, 'done.pdf', areas=AREAS)
    _pdf(src, 'late.pdf')
    out = tmp_path / 'out'
    client = _client()
    with _grobid(client) as post:
        client.process_paths(SERVICE, [str(src)], output=str(out), force=False, typed_area=True)
        assert sorted(os.listdir(out)) == ['done.grobid.tei.xml', 'late_424.txt']
        assert 'late.typed_areas.json not found' in (out / 'late_424.txt').read_text()
        assert post.call_count == 1

        # the areas arrive: the next run processes that document, and only it
        (src / 'late.typed_areas.json').write_text(json.dumps(AREAS))
        client.process_paths(SERVICE, [str(src)], output=str(out), force=False, typed_area=True)
    assert sorted(os.listdir(out)) == ['done.grobid.tei.xml', 'late.grobid.tei.xml']
    assert post.call_count == 2


def test_areas_and_the_json_output_sit_side_by_side(tmp_path):
    """Without --output both land next to the PDF, and must not be the same file."""
    _pdf(tmp_path)
    client = _client()
    with _grobid(client, text=TEI), _layout_server():
        client.process_paths(SERVICE, [str(tmp_path)], json_output=True, typed_area_server=LAYOUT_URL)
    assert sorted(os.listdir(tmp_path)) == [
        'paper.grobid.tei.xml', 'paper.json', 'paper.pdf', 'paper.typed_areas.json']
    assert json.loads((tmp_path / 'paper.typed_areas.json').read_text()) == LAYOUT
    assert 'body_text' in json.loads((tmp_path / 'paper.json').read_text())

    # a second run reads the areas back, and they are still the areas
    with _grobid(client, text=TEI) as post:
        client.process_paths(SERVICE, [str(tmp_path)], json_output=True, typed_area=True)
    assert _sent(post) == AREAS


def test_citation_lists_are_processed_as_before(tmp_path):
    """They go through process_txt, which knows nothing of typed areas."""
    (tmp_path / 'refs.txt').write_text('Smith J. A paper. 2020.\n')
    client = _client()
    with _grobid(client) as post:
        client.process_paths('processCitationList', [str(tmp_path)], typed_area=True,
                             typed_areas_dir=str(tmp_path), typed_area_server=LAYOUT_URL)
    assert post.call_count == 1
    assert 'typedAreas' not in post.call_args.kwargs['data']
    assert 'refs.grobid.tei.xml' in os.listdir(tmp_path)


def test_a_service_that_does_not_take_areas_gets_none(tmp_path):
    for name in ('one.pdf', 'two.pdf'):
        _pdf(tmp_path, name)
    client = _client()
    with _grobid(client) as post, _layout_server() as layout:
        for name in ('one.pdf', 'two.pdf'):
            _, status, _ = client.process_pdf('processCitationPatentPDF', str(tmp_path / name),
                                              typed_area_server=LAYOUT_URL)
            assert status == 200
            assert _sent(post) is None
    layout.assert_not_called()
    # said once, not once per document
    assert client.logger.warning.call_count == 1


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('flags', [
    ['--typed_area', '--typed_areas_dir', 'areas', '--typed_area_server', LAYOUT_URL],
    ['--typed-area', '--typed-areas-dir', 'areas', '--typed-area-server', LAYOUT_URL],
])
def test_both_spellings_of_the_options(tmp_path, flags):
    def fake_init(self, **kwargs):
        self.logger = Mock()

    with patch.object(GrobidClient, '__init__', fake_init), \
            patch.object(GrobidClient, 'process_paths') as process_paths, \
            patch.object(sys, 'argv', ['grobid_client', '--input', str(tmp_path)] + flags + [SERVICE]):
        main()
    kwargs = process_paths.call_args.kwargs
    assert (kwargs['typed_area'], kwargs['typed_areas_dir'], kwargs['typed_area_server']) == \
        (True, 'areas', LAYOUT_URL)


class _Recorder(http.server.BaseHTTPRequestHandler):
    """GROBID and the layout server in one: /process is the latter."""
    typed_areas = {}
    layout_requests = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'true')

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        filename = re.search(rb'filename="([^"]*)"', body).group(1).decode()
        if self.path == '/process':
            type(self).layout_requests.append(filename)
            if b'NOLAYOUT' in body:
                self._answer(500, b'no layout')
            else:
                self._answer(200, json.dumps(LAYOUT).encode())
            return
        field = re.search(rb'name="typedAreas"\r\n\r\n(.*?)\r\n--', body, re.S)
        type(self).typed_areas[filename] = json.loads(field.group(1)) if field else None
        self._answer(200, TEI.encode('utf8'))

    def _answer(self, status, content):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(content)


@pytest.fixture
def recorder():
    _Recorder.typed_areas = {}
    _Recorder.layout_requests = []
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Recorder)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{httpd.server_address[1]}'
    httpd.shutdown()
    httpd.server_close()


def test_the_command_line_end_to_end(recorder, tmp_path):
    """The real command, over HTTP: what GROBID receives, and what is left on disk."""
    src = tmp_path / 'in'
    _pdf(src / 'a', 'good.pdf')
    (src / 'a' / 'bad.pdf').write_bytes(b'%PDF NOLAYOUT')
    out = tmp_path / 'out'
    areas = tmp_path / 'areas'

    def run(*args):
        return subprocess.run(
            [sys.executable, '-c', 'from grobid_client.grobid_client import main; main()',
             '--server', recorder, '--input', str(src), '--output', str(out), *args, SERVICE],
            capture_output=True, text=True, cwd=tmp_path, timeout=120)

    result = run('--typed-areas-dir', str(areas), '--typed-area-server', f'{recorder}/process')
    assert result.returncode == 0, result.stderr
    assert sorted(_Recorder.layout_requests) == ['bad.pdf', 'good.pdf']
    # GROBID got the areas of the one, and never saw the other
    assert _Recorder.typed_areas == {str(src / 'a' / 'good.pdf'): AREAS}
    assert sorted(os.listdir(out / 'a')) == ['bad_424.txt', 'good.grobid.tei.xml']
    assert os.listdir(areas) == ['good.typed_areas.json']
    assert 'Errors: 1 out of 2' in result.stdout

    # offline, from the areas the first run kept
    _Recorder.typed_areas, _Recorder.layout_requests = {}, []
    result = run('--typed-areas-dir', str(areas), '--force')
    assert result.returncode == 0, result.stderr
    assert _Recorder.layout_requests == []
    assert _Recorder.typed_areas == {str(src / 'a' / 'good.pdf'): AREAS}
