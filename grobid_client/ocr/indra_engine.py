"""Read the pages of a PDF with Indra (https://github.com/datalab-to/indra).

"""
from __future__ import annotations

import queue
import threading
from typing import Any, Callable, List, Optional

from . import OcrEngine, OcrError, OcrLine, OcrNotInstalledError, OcrPage, OcrWord

# Resolution the pages are read at
DPI = 300
# Longest side of a page image, in pixels: a poster at 300 dpi would take
# gigabytes. An A3 page at 300 dpi is under 5000.
MAX_SIDE = 10000

# pdfium is not thread-safe: one thread uses it at a time, in the whole process
_pdfium_lock = threading.Lock()


class IndraEngine(OcrEngine):
    """Indra, for up to ``workers`` pages at the same time.

    Can be shared between threads: with more threads than workers, they wait for
    their turn. An Indra reader keeps the state of the page it is on, so there is
    one per worker, each running on one core.

    The models are loaded, and downloaded if need be, here rather than on the
    first document. Raises OcrNotInstalledError without Indra, and OcrError when
    the models cannot be had.
    """

    def __init__(self, workers: int = 1) -> None:
        if workers < 1:
            raise ValueError(f"workers must be at least 1, not {workers}")
        try:
            import indra_ocr
            import pypdfium2  # noqa: F401
        except ImportError as e:
            raise OcrNotInstalledError(e.name or "indra-ocr") from e
        self._readers: queue.Queue = queue.Queue()
        try:
            for _ in range(workers):
                # math=False: with it, formulas are written as LaTeX in the text
                self._readers.put(
                    indra_ocr.load(threads=1, math=False, words=True, mode="ocr").ocr)
        except Exception as e:
            raise OcrError(f"Indra cannot be loaded: {e}") from e

    def read(self, pdf: bytes, cancelled: Optional[Callable[[], bool]] = None) -> List[OcrPage]:
        """Return the pages of the PDF. Raises OcrError when it cannot be read."""
        import pypdfium2

        try:
            with _pdfium_lock:
                document = pypdfium2.PdfDocument(pdf)
                count = len(document)
        except pypdfium2.PdfiumError as e:
            raise OcrError(f"the PDF cannot be opened: {e}") from e
        try:
            return [self._read_page(document, index, cancelled) for index in range(count)]
        finally:
            with _pdfium_lock:
                document.close()

    def _read_page(
            self, document: Any, index: int, cancelled: Optional[Callable[[], bool]]) -> OcrPage:
        # The reader is taken first: a page image is large, and must not wait
        # in memory for its turn
        reader = self._readers.get()
        try:
            if cancelled is not None and cancelled():
                raise OcrError("interrupted")
            image = _render(document, index)
            result = reader(image)
        except OcrError:
            raise
        except Exception as e:
            raise OcrError(f"page {index + 1} cannot be read: {e}") from e
        finally:
            self._readers.put(reader)
        height, width = image.shape[:2]
        if result.rotation in (90, 270):
            width, height = height, width
        return OcrPage(
            width=width,
            height=height,
            rotation=result.rotation,
            lines=[
                OcrLine(
                    box=_box(line.box),
                    words=[OcrWord(word.text, _box(word.box)) for word in line.words or ()])
                for line in result.lines
            ])


def _box(box: Any) -> Any:
    return tuple(float(value) for value in box)


def _render(document: Any, index: int) -> Any:
    """Return the image of a page, as displayed, in shades of grey."""
    with _pdfium_lock:
        page = document[index]
        try:
            scale = min(DPI / 72, MAX_SIDE / max(page.get_size()))
            bitmap = page.render(scale=scale, grayscale=True)
            try:
                # Copied: the pixels go away with the bitmap
                image = bitmap.to_numpy().copy()
            finally:
                bitmap.close()
        finally:
            page.close()
    return image[:, :, 0] if image.ndim == 3 else image
