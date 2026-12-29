"""OCR of scanned PDFs, so that GROBID can read them.

GROBID reads the text of a PDF, not its images: it answers ``[NO_BLOCKS]`` to a
scan. ``make_searchable`` returns the same PDF with the words of its pages added
as invisible text:

    from grobid_client.ocr import make_searchable
    from grobid_client.ocr.indra_engine import IndraEngine

    engine = IndraEngine()
    searchable = make_searchable(scan_bytes, engine)

It runs in two steps, which know nothing of each other: an engine reads the
words of the pages (indra_engine.py) and text_layer.py writes them in the PDF.

"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, List, Optional, Protocol, Tuple

Box = Tuple[float, float, float, float]


class OcrError(Exception):
    """The OCR of a document failed."""


class NoTextFoundError(OcrError):
    """The pages were read, and there is no text on them."""


class OcrNotInstalledError(OcrError):
    """The packages of the ``ocr`` extra are missing."""

    def __init__(self, package: str) -> None:
        super().__init__(
            f"OCR needs the package {package}, which is not installed: "
            'pip install "grobid-client-python[ocr]"')


@dataclass
class OcrWord:
    """A word and its box: left, top, right, bottom, in pixels of the page image."""
    text: str
    box: Box


@dataclass
class OcrLine:
    """A line of text and its words, in reading order."""
    box: Box
    words: List[OcrWord]


@dataclass
class OcrPage:
    """What an engine read on a page.

    ``width`` and ``height`` are those of the page image once upright, and the
    boxes are on that image. ``rotation`` is by how many degrees clockwise (0, 90,
    180 or 270) the page as displayed had to be turned to be upright.
    """
    width: int
    height: int
    lines: List[OcrLine] = field(default_factory=list)
    rotation: int = 0


class OcrEngine(Protocol):
    """What reads the pages of a PDF. Has to be usable from several threads."""

    def read(self, pdf: bytes, cancelled: Optional[Callable[[], bool]] = None) -> List[OcrPage]:
        """Return the pages of the PDF, all of them, in order.

        ``cancelled`` is asked before each page; OcrError is raised once it is true.
        """


def make_searchable(
        pdf: bytes, engine: OcrEngine, cancelled: Optional[Callable[[], bool]] = None) -> bytes:
    """Return a scanned PDF with the text of its pages added, invisible.

    The pages look the same. Raises OcrError when the PDF cannot be read or when
    ``cancelled``, asked before each page, answers true, and NoTextFoundError when
    there is no text on the pages.
    """
    from .text_layer import add_text_layer

    pages = engine.read(pdf, cancelled)
    if not any(word.text.strip() for page in pages for line in page.lines for word in line.words):
        raise NoTextFoundError("no text found in the pages")
    return add_text_layer(pdf, pages)
