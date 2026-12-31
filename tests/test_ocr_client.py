"""
The ``ocr`` option of the client: a PDF GROBID finds no text in - it answers
500 [NO_BLOCKS] - is read by the OCR and sent again, once, with its text.

GROBID and the OCR are both replaced, so that nothing here needs the ``ocr``
extra. The OCR itself is tested in test_ocr.py.
"""
import io
import json
import sys
import threading
import zipfile
from unittest.mock import Mock, patch

import pytest

from grobid_client.grobid_client import GrobidClient, main
from grobid_client.ocr import NoTextFoundError, OcrError

SERVICE = 'processFulltextDocument'
NO_BLOCKS = '[NO_BLOCKS] PDF parsing resulted in empty content'
ENGINE = 'grobid_client.ocr.indra_engine.IndraEngine'


class Grobid:
    """Answers NO_BLOCKS to a PDF that starts with "scan"."""

    def __init__(self, after_ocr=(200, '<TEI/>')):
        self.after_ocr = after_ocr
        self.received = []
        self.data = []
        self.lock = threading.Lock()

    def __call__(self, url=None, files=None, data=None, **kwargs):
        content = files['input'][1].read()
        with self.lock:
            self.received.append(content)
            self.data.append(data)
        status, text = (500, NO_BLOCKS) if content.startswith(b'scan') else (
            self.after_ocr if content.startswith(b'text of') else (200, '<TEI/>'))
        return Mock(text=text), status


def _client(grobid, **options):
    with patch.object(GrobidClient, '_configure_logging'), patch(ENGINE):
        GrobidClient.logger = Mock()
        try:
            client = GrobidClient(check_server=False, **options)
        finally:
            del GrobidClient.logger
    client.logger = Mock()
    client.config['sleep_time'] = 0
    client.post = grobid
    return client


@pytest.fixture
def ocr():
    """Stands for make_searchable."""
    with patch('grobid_client.grobid_client.make_searchable',
               side_effect=lambda pdf, engine, cancelled: b'text of ' + pdf) as fake:
        yield fake


def _files(directory):
    return sorted(p.name for p in directory.rglob('*') if p.is_file())


def test_a_scan_is_sent_again_with_its_text(ocr):
    grobid = Grobid()
    name, status, text = _client(grobid, ocr=True).process_pdf(SERVICE, b'scan 1')
    assert (status, text) == (200, '<TEI/>')
    assert grobid.received == [b'scan 1', b'text of scan 1']


def test_a_pdf_with_text_never_meets_the_ocr(ocr):
    grobid = Grobid()
    assert _client(grobid, ocr=True).process_pdf(SERVICE, b'normal')[1] == 200
    assert len(grobid.received) == 1
    ocr.assert_not_called()


def test_off_by_default(ocr):
    client = _client(Grobid())
    assert client.process_pdf(SERVICE, b'scan 1')[1:] == (500, NO_BLOCKS)
    assert client._ocr_engine is None
    ocr.assert_not_called()


def test_other_errors_are_left_alone(ocr):
    client = _client(lambda **kwargs: (Mock(text='[GENERAL] boom'), 500), ocr=True)
    assert client.process_pdf(SERVICE, b'scan 1')[1:] == (500, '[GENERAL] boom')
    ocr.assert_not_called()


def test_sent_again_only_once(ocr):
    grobid = Grobid(after_ocr=(500, NO_BLOCKS))
    assert _client(grobid, ocr=True).process_pdf(SERVICE, b'scan 1')[1:] == (500, NO_BLOCKS)
    assert len(grobid.received) == 2
    assert ocr.call_count == 1


def test_no_text_on_the_pages_keeps_the_answer_of_grobid(ocr):
    ocr.side_effect = NoTextFoundError("no text")
    assert _client(Grobid(), ocr=True).process_pdf(SERVICE, b'scan 1')[1:] == (500, NO_BLOCKS)


def test_a_failed_ocr_is_an_error_of_the_document(ocr):
    ocr.side_effect = OcrError("page 2 cannot be read")
    _, status, text = _client(Grobid(), ocr=True).process_pdf(SERVICE, b'scan 1')
    assert status == 424
    assert text == "OCR failed: page 2 cannot be read"


def test_parameters_and_typed_areas_are_sent_again(ocr, tmp_path):
    (tmp_path / 'paper.pdf').write_bytes(b'scan 1')
    (tmp_path / 'paper.typed_areas.json').write_text('[{"page": 1}]')
    grobid = Grobid()
    _client(grobid, ocr=True).process_pdf(
        SERVICE, str(tmp_path / 'paper.pdf'), segment_sentences=True, typed_area=True)
    assert grobid.data[0] == grobid.data[1]
    assert json.loads(grobid.data[1]['typedAreas']) == [{"page": 1}]
    assert grobid.data[1]['segmentSentences'] == '1'


def test_directory(ocr, tmp_path, capsys):
    """One failure does not stop the others, and the summary counts the scans."""
    pdfs = tmp_path / 'in'
    pdfs.mkdir()
    for name, content in (('a', b'scan a'), ('b', b'normal'), ('c', b'scan c')):
        (pdfs / f'{name}.pdf').write_bytes(content)

    def read(pdf, engine, cancelled):
        if pdf == b'scan c':
            raise OcrError("boom")
        return b'text of ' + pdf
    ocr.side_effect = read
    _client(Grobid(), ocr=True).process(SERVICE, str(pdfs), output=str(tmp_path / 'out'))
    assert _files(tmp_path / 'out') == ['a.grobid.tei.xml', 'b.grobid.tei.xml', 'c_424.txt']
    assert 'OCR: 1 scanned file(s)' in capsys.readouterr().out


def test_archive(ocr, tmp_path):
    with zipfile.ZipFile(tmp_path / 'in.zip', 'w') as archive:
        archive.writestr('a.pdf', b'scan a')
    _client(Grobid(), ocr=True).process(SERVICE, str(tmp_path / 'in.zip'), output=str(tmp_path / 'out'))
    assert _files(tmp_path / 'out') == ['a.grobid.tei.xml']


def test_process_documents(ocr):
    results = _client(Grobid(), ocr=True).process_documents(SERVICE, [b'scan 1', b'normal'])
    assert [status for _, status, _ in results] == [200, 200]


class TestOcrDir:
    def test_kept_and_reused(self, ocr, tmp_path):
        for _ in range(2):
            grobid = Grobid()
            client = _client(grobid, ocr_dir=str(tmp_path / 'kept'))  # implies ocr
            assert client.process_pdf(SERVICE, b'scan 1')[1] == 200
            assert grobid.received[1] == b'text of scan 1'
        assert ocr.call_count == 1
        assert len(_files(tmp_path / 'kept')) == 1

    def test_same_name_other_document(self, ocr, tmp_path):
        client = _client(Grobid(), ocr_dir=str(tmp_path / 'kept'))
        for content in (b'scan 1', b'scan 2'):
            pdf = io.BytesIO(content)
            pdf.name = 'paper.pdf'
            client.process_pdf(SERVICE, pdf)
        assert client.post.received[1::2] == [b'text of scan 1', b'text of scan 2']
        assert len(_files(tmp_path / 'kept')) == 2

    def test_cannot_be_written(self, ocr, tmp_path):
        (tmp_path / 'file').write_text('')
        client = _client(Grobid(), ocr_dir=str(tmp_path / 'file' / 'kept'))
        assert client.process_pdf(SERVICE, b'scan 1')[1] == 200
        client.logger.warning.assert_called_once()


def test_an_interrupted_run_cancels_the_ocr(ocr):
    client = _client(Grobid(), ocr=True)
    client.process_pdf(SERVICE, b'scan 1')
    cancelled = ocr.call_args.args[2]
    assert not cancelled()
    client._stop_workers([])
    assert cancelled()


@pytest.mark.parametrize("cores, asked, workers", [(8, None, 4), (4, None, 2), (1, None, 1), (None, None, 1), (8, 7, 7)])
def test_workers(cores, asked, workers):
    with patch('grobid_client.grobid_client.os.cpu_count', return_value=cores), patch(ENGINE) as engine:
        GrobidClient(check_server=False, ocr=True, ocr_workers=asked)
    engine.assert_called_once_with(workers=workers)


def test_config_file(tmp_path):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'ocr': True, 'ocr_workers': 3}))
    with patch(ENGINE) as engine:
        GrobidClient(check_server=False, config_path=str(config))
    engine.assert_called_once_with(workers=3)


class TestCommandLine:
    def _run(self, *options):
        with patch.object(sys, 'argv', ['grobid_client', *options, '--input', '.', SERVICE]), \
                patch('grobid_client.grobid_client.GrobidClient') as client:
            main()
        return client.call_args.kwargs

    def test_options(self):
        options = self._run('--ocr', '--ocr_workers', '2', '--ocr_dir', 'kept')
        assert (options['ocr'], options['ocr_workers'], options['ocr_dir']) == (True, 2, 'kept')

    def test_absent_the_config_file_decides(self):
        options = self._run()
        assert not {'ocr', 'ocr_workers', 'ocr_dir'} & set(options)

    def test_not_installed_stops_before_the_run(self, capfd):
        with patch.object(sys, 'argv', ['grobid_client', '--ocr', '--input', '.', SERVICE]), \
                patch.dict(sys.modules, {'indra_ocr': None}), \
                patch.object(GrobidClient, '_test_server_connection', return_value=(True, 200)), \
                patch.object(GrobidClient, 'process_paths') as process, \
                pytest.raises(SystemExit) as stopped:
            main()
        assert stopped.value.code == 1
        process.assert_not_called()
        assert 'grobid-client-python[ocr]' in capfd.readouterr().err
