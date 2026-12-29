"""
OCR of scanned PDFs: the words read on the pages are written in the PDF as
invisible text, for GROBID to read.

The engine is replaced by one that returns known words, so that these tests need
neither Indra nor its models. The text is read back with pdfium. The last tests
run Indra itself, and are skipped when it is not installed.
"""
import io
import re
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pikepdf = pytest.importorskip("pikepdf")
pdfium = pytest.importorskip("pypdfium2")

from grobid_client.ocr import (  # noqa: E402
    OcrError, OcrLine, OcrNotInstalledError, OcrPage, OcrWord, make_searchable)
from grobid_client.ocr import indra_engine, text_layer  # noqa: E402

# A page of 300 x 400 points, read at 2 pixels per point
WIDTH, HEIGHT = 300, 400
SCALE = 2


def _pdf(pages=1, rotate=0, box=(0, 0, WIDTH, HEIGHT), content=b""):
    """A PDF without text."""
    document = pikepdf.new()
    for _ in range(pages):
        page = document.add_blank_page(page_size=(WIDTH, HEIGHT))
        page.obj.MediaBox = pikepdf.Array(box)
        page.obj.Contents = pikepdf.Stream(document, content)
        if rotate:
            page.obj.Rotate = rotate
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def _line(*words, top=100, height=20):
    """A line of (text, left, right), in pixels."""
    return OcrLine(
        box=(words[0][1], top, words[-1][2], top + height),
        words=[OcrWord(text, (left, top, right, top + height)) for text, left, right in words])


def _page(*lines, width=WIDTH * SCALE, height=HEIGHT * SCALE, rotation=0):
    return OcrPage(width=width, height=height, lines=list(lines), rotation=rotation)


class Engine:
    def __init__(self, *pages):
        self.pages = list(pages)

    def read(self, pdf, cancelled=None):
        return self.pages


def _text(pdf, page=0):
    return pdfium.PdfDocument(pdf)[page].get_textpage().get_text_range()


def _place(pdf, word, page=0):
    """Box of a word in the PDF: left, bottom, right, top, in points."""
    textpage = pdfium.PdfDocument(pdf)[page].get_textpage()
    start, count = textpage.search(word).get_next()
    boxes = [textpage.get_charbox(i, loose=True) for i in range(start, start + count)]
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _operators(pdf, page=0):
    with pikepdf.open(io.BytesIO(pdf)) as document:
        contents = document.pages[page].obj.Contents
        streams = contents if isinstance(contents, pikepdf.Array) else [contents]
        return b"\n".join(stream.read_bytes() for stream in streams).decode("latin-1")


class TestTextLayer:
    def test_words_are_read_back_in_order(self):
        page = _page(_line(("Hello", 20, 100), ("world", 120, 200)),
                     _line(("Second", 20, 120), top=140))
        assert _text(make_searchable(_pdf(), Engine(page))).split() == ["Hello", "world", "Second"]

    def test_words_are_at_the_place_of_their_box(self):
        page = _page(_line(("Hello", 20, 100), ("world", 120, 200)))
        pdf = make_searchable(_pdf(), Engine(page))
        left, bottom, right, top = _place(pdf, "world")
        assert (left, right) == pytest.approx((60, 100), abs=0.5)
        # 100 to 120 pixels from the top are 350 to 340 points from the bottom
        assert 337 < bottom < 345 < top < 353

    def test_the_text_is_invisible(self):
        before = _pdf(content=b"0.5 g 10 10 100 100 re f")
        after = make_searchable(before, Engine(_page(_line(("Hello", 20, 100)))))

        def pixels(pdf):
            return bytes(pdfium.PdfDocument(pdf)[0].render(scale=1).buffer)
        assert pixels(before) == pixels(after)
        assert len(set(pixels(after))) > 1

    @pytest.mark.parametrize("text", ["é", "α-helix", "中文", "ﬁ", "(a\\b)", "𝛼x"])
    def test_any_character(self, text):
        pdf = make_searchable(_pdf(), Engine(_page(_line((text, 20, 100)))))
        assert text in _text(pdf).replace("fi", "ﬁ")

    def test_text_size_is_the_line_height_in_whole_points(self):
        page = _page(_line(("Hello", 20, 100), height=17))
        assert re.search(r"/\S+ (\S+) Tf", _operators(make_searchable(_pdf(), Engine(page)))).group(1) == "9"

    def test_blank_words_and_pages_are_left_out(self):
        pages = [_page(), _page(_line((" ", 0, 10)), _line(("Hello", 20, 100), (" ", 100, 110)))]
        pdf = make_searchable(_pdf(pages=2), Engine(*pages))
        assert _text(pdf, 0) == ""
        assert _text(pdf, 1).strip() == "Hello"

    def test_every_page_gets_its_own_text(self):
        pages = [_page(_line((f"page{i}", 20, 100))) for i in range(3)]
        pdf = make_searchable(_pdf(pages=3), Engine(*pages))
        assert [_text(pdf, i).strip() for i in range(3)] == ["page0", "page1", "page2"]

    def test_coordinates_changed_by_the_page_do_not_move_the_text(self):
        page = _page(_line(("Hello", 20, 100)))
        plain = make_searchable(_pdf(), Engine(page))
        scaled = make_searchable(_pdf(content=b"0.1 0 0 0.1 50 50 cm"), Engine(page))
        assert _place(scaled, "Hello") == pytest.approx(_place(plain, "Hello"), abs=0.1)

    def test_page_not_at_the_origin(self):
        page = _page(_line(("Hello", 20, 100)))
        plain = _place(make_searchable(_pdf(), Engine(page)), "Hello")
        moved = _place(make_searchable(_pdf(box=(30, 50, 330, 450)), Engine(page)), "Hello")
        assert moved == pytest.approx((plain[0] + 30, plain[1] + 50, plain[2] + 30, plain[3] + 50), abs=0.1)

    @pytest.mark.parametrize("in_file, by_engine, displayed", [
        (90, 0, 90), (180, 0, 180), (270, 0, 270), (0, 90, 90), (0, 270, 270), (90, 270, 0), (270, 180, 90)])
    def test_turned_pages(self, in_file, by_engine, displayed):
        """The word is where the engine saw it, once the page is displayed upright."""
        width, height = (WIDTH, HEIGHT) if displayed in (0, 180) else (HEIGHT, WIDTH)
        page = _page(_line(("Hello", 20, 100)), width=width * SCALE, height=height * SCALE,
                     rotation=by_engine)
        pdf = make_searchable(_pdf(rotate=in_file), Engine(page))
        document = pdfium.PdfDocument(pdf)
        assert document[0].get_rotation() == displayed
        left, bottom, right, top = _place(pdf, "Hello")
        # The box in the file -> the box as displayed, from its top left corner
        x0, y0, x1, y1 = {
            0: (left, HEIGHT - top, right, HEIGHT - bottom),
            90: (bottom, left, top, right),
            180: (WIDTH - right, bottom, WIDTH - left, top),
            270: (HEIGHT - top, WIDTH - right, HEIGHT - bottom, WIDTH - left),
        }[displayed]
        assert (x0, x1) == pytest.approx((10, 50), abs=0.5)
        assert 47 < y0 < 55 < y1 < 63

    def test_attributes_of_the_parent_node(self):
        """Resources and rotation shared by the pages, and set once for all of them."""
        document = pikepdf.open(io.BytesIO(_pdf(pages=2, content=b"/Pic Do")))
        picture = pikepdf.Stream(document, b"0.5 g 0 0 200 200 re f")
        picture.Type, picture.Subtype = pikepdf.Name.XObject, pikepdf.Name.Form
        picture.BBox = pikepdf.Array([0, 0, WIDTH, HEIGHT])
        document.Root.Pages.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Pic=picture))
        document.Root.Pages.Rotate = 180
        for page in document.pages:
            if "/Resources" in page.obj:
                del page.obj["/Resources"]
        output = io.BytesIO()
        document.save(output)
        before = output.getvalue()
        after = make_searchable(before, Engine(*[_page(_line((w, 20, 100))) for w in ("one", "two")]))
        assert [_text(after, i).strip() for i in range(2)] == ["one", "two"]
        assert _place(after, "one")[2] == pytest.approx(WIDTH - 10, abs=0.5)
        images = [bytes(pdfium.PdfDocument(pdf)[0].render(scale=1).buffer) for pdf in (before, after)]
        assert images[0] == images[1] and len(set(images[0])) > 1

    def test_no_text_found(self):
        with pytest.raises(OcrError, match="no text"):
            make_searchable(_pdf(), Engine(_page(_line((" ", 0, 10)))))

    def test_pages_missing(self):
        with pytest.raises(OcrError, match="1 pages were read, the PDF has 2"):
            make_searchable(_pdf(pages=2), Engine(_page(_line(("Hello", 20, 100)))))

    def test_not_a_pdf(self):
        with pytest.raises(OcrError):
            make_searchable(b"not a PDF", Engine(_page(_line(("Hello", 20, 100)))))

    def test_the_font_is_there(self):
        assert text_layer.FONT_FILE.stat().st_size == 572


class FakeReader:
    """Stands for a reader of Indra, and fails when two threads use it at once."""

    def __init__(self, rotation=0):
        self.busy = threading.Lock()
        self.rotation = rotation
        self.shapes = []

    def __call__(self, image):
        assert self.busy.acquire(blocking=False), "reader used by two threads"
        try:
            time.sleep(0.01)
            self.shapes.append(image.shape)
            word = SimpleNamespace(text="Hello", box=[1, 2, 3, 4])
            return SimpleNamespace(rotation=self.rotation, lines=[
                SimpleNamespace(box=[1, 2, 3, 4], words=[word]), SimpleNamespace(box=[1, 5, 3, 9], words=None)])
        finally:
            self.busy.release()


def _indra(readers):
    """An IndraEngine over fake readers."""
    pytest.importorskip("numpy")
    fake = SimpleNamespace(load=lambda **options: SimpleNamespace(ocr=readers.pop()))
    count = len(readers)
    with patch.dict(sys.modules, {"indra_ocr": fake}):
        return indra_engine.IndraEngine(workers=count)


class TestIndraEngine:
    def test_pages(self):
        reader = FakeReader()
        pages = _indra([reader]).read(_pdf(pages=2))
        assert len(pages) == 2
        assert reader.shapes == [(1667, 1250)] * 2  # 300 dpi, one channel
        assert (pages[0].width, pages[0].height, pages[0].rotation) == (1250, 1667, 0)
        assert pages[0].lines[0].words == [OcrWord("Hello", (1, 2, 3, 4))]
        assert pages[0].lines[1].words == []

    def test_size_of_a_turned_page(self):
        page = _indra([FakeReader(rotation=90)]).read(_pdf())[0]
        assert (page.width, page.height, page.rotation) == (1667, 1250, 90)

    def test_huge_page(self):
        reader = FakeReader()
        _indra([reader]).read(_pdf(box=(0, 0, 14400, 7200)))
        assert max(reader.shapes[0]) == indra_engine.MAX_SIDE

    def test_shared_between_threads(self):
        import concurrent.futures
        engine = _indra([FakeReader(), FakeReader()])
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            assert [len(p) for p in pool.map(engine.read, [_pdf(pages=3)] * 8)] == [3] * 8

    def test_a_failure_gives_the_reader_back(self):
        def broken(image):
            raise RuntimeError("boom")
        engine = _indra([broken])
        for _ in range(2):
            with pytest.raises(OcrError, match="page 1 cannot be read: boom"):
                engine.read(_pdf())

    def test_cancelled_between_two_pages(self):
        reader = FakeReader()
        engine = _indra([reader])
        with pytest.raises(OcrError, match="interrupted"):
            engine.read(_pdf(pages=5), lambda: len(reader.shapes) == 2)
        assert len(reader.shapes) == 2
        assert len(engine.read(_pdf())) == 1  # the reader was given back

    def test_not_a_pdf(self):
        with pytest.raises(OcrError, match="cannot be opened"):
            _indra([FakeReader()]).read(b"not a PDF")

    def test_models_not_available(self):
        def load(**options):
            raise OSError("no network")
        with patch.dict(sys.modules, {"indra_ocr": SimpleNamespace(load=load)}):
            with pytest.raises(OcrError, match="no network"):
                indra_engine.IndraEngine()

    def test_not_installed(self):
        with patch.dict(sys.modules, {"indra_ocr": None}):
            with pytest.raises(OcrNotInstalledError, match=r"grobid-client-python\[ocr\]"):
                indra_engine.IndraEngine()

    def test_no_workers(self):
        with pytest.raises(ValueError):
            indra_engine.IndraEngine(workers=0)


def test_importing_does_not_need_the_extra():
    code = ("import sys\n"
            "for name in ('indra_ocr', 'pikepdf', 'pypdfium2', 'numpy'): sys.modules[name] = None\n"
            "import grobid_client.ocr, grobid_client.ocr.indra_engine, grobid_client.ocr.text_layer\n")
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.slow
@pytest.mark.integration
class TestWithIndra:
    """Indra itself, on pages of the test PDF turned into images."""

    @pytest.fixture(scope="class")
    def engine(self):
        pytest.importorskip("indra_ocr")
        try:
            return indra_engine.IndraEngine()
        except OcrError as e:
            pytest.skip(str(e))

    @pytest.mark.parametrize("turned", [0, 90, 180, 270])
    def test_scan(self, engine, turned):
        image_module = pytest.importorskip("PIL.Image")
        source = pdfium.PdfDocument("resources/test_pdf/0046d83a-edd6-4631-b57c-755cdcce8b7f.pdf")
        image = source[1].render(scale=300 / 72).to_pil().convert("L")
        if turned:
            image = image.transpose(getattr(image_module.Transpose, f"ROTATE_{turned}"))
        scan = io.BytesIO()
        image.save(scan, "PDF", resolution=300)
        assert _text(scan.getvalue()) == ""
        pdf = make_searchable(scan.getvalue(), engine)
        assert pdfium.PdfDocument(pdf)[0].get_rotation() == turned
        expected = set(re.findall(r"[a-z]{5,}", source[1].get_textpage().get_text_range().lower()))
        found = set(re.findall(r"[a-z]{5,}", _text(pdf).lower()))
        assert len(expected & found) / len(expected) > 0.85
