"""Write the words read by an OCR engine in a PDF, as invisible text.

The text is written the way Tesseract writes it in its own searchable PDFs
- same font, GlyphLessFont, whose characters have a width but no shape;
- the size of the text is the height of its line in points, a whole number;
- each word starts at its box and is stretched or squeezed to the width of it;
- there is a space after every word but the last one of a line.

pdf.ttf is the font file of Tesseract (https://github.com/tesseract-ocr/tesseract,
tessdata/pdf.ttf, Apache License 2.0), unchanged.
"""
from __future__ import annotations

import io
import pathlib
from typing import Any, List, Tuple

from . import OcrError, OcrNotInstalledError, OcrPage

# Height of the baseline above the bottom of the line, as a share of the
# height of the line: what Tesseract does, on average
BASELINE_SHARE = 0.238
# The lines of Indra are 1.4% less high than those of Tesseract. Without this,
# text of 9 points is often written as text of 8.
HEIGHT_SCALE = 1.014
# Width of every character of the font, as a share of its size
CHARACTER_WIDTH = 0.5

FONT_FILE = pathlib.Path(__file__).with_name("pdf.ttf")

# Any two-byte code is the UTF-16 character of the same value
TO_UNICODE = b"""/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CIDSystemInfo
<<
  /Registry (Adobe)
  /Ordering (UCS)
  /Supplement 0
>> def
/CMapName /Adobe-Identify-UCS def
/CMapType 2 def
1 begincodespacerange
<0000> <FFFF>
endcodespacerange
1 beginbfrange
<0000> <FFFF> <0000>
endbfrange
endcmap
CMapName currentdict /CMap defineresource pop
end
end
"""


def add_text_layer(pdf: bytes, pages: List[OcrPage]) -> bytes:
    """Return the PDF with the words of ``pages`` written on its pages.

    A page that was read sideways or upside down is also set to be displayed
    upright, for GROBID to read its lines as lines.
    """
    try:
        import pikepdf
    except ImportError as e:
        raise OcrNotInstalledError("pikepdf") from e

    try:
        with pikepdf.open(io.BytesIO(pdf)) as document:
            if len(pages) != len(document.pages):
                raise OcrError(f"{len(pages)} pages were read, the PDF has {len(document.pages)}")
            font = _make_font(document)
            for page, read in zip(document.pages, pages):
                _write_page(document, page, read, font)
            output = io.BytesIO()
            document.save(output)
            return output.getvalue()
    except pikepdf.PdfError as e:
        raise OcrError(f"the text cannot be written in the PDF: {e}") from e


def _write_page(document: Any, page: Any, read: OcrPage, font: Any) -> None:
    import pikepdf

    left, bottom, right, top = (float(value) for value in page.cropbox)
    rotation = (_displayed_rotation(page) + read.rotation) % 360
    width, height = right - left, top - bottom
    if rotation in (90, 270):
        width, height = height, width

    # The resources can be those of a parent node, shared by other pages: they
    # are copied to the page before the font is added
    resources = _inherited(page, "/Resources")
    page.obj.Resources = pikepdf.Dictionary(resources if resources is not None else {})
    if "/Font" in page.obj.Resources:
        page.obj.Resources.Font = pikepdf.Dictionary(page.obj.Resources.Font)
    font_name = str(page.add_resource(font, pikepdf.Name.Font, prefix="ocr"))

    text = page_text(read, width, height, font_name)
    if not text:
        return
    if read.rotation:
        page.obj.Rotate = rotation
    # From the page as displayed, its origin at the bottom left, to the page as
    # it is in the file
    matrix = {
        0: (1, 0, 0, 1, left, bottom),
        90: (0, 1, -1, 0, right, bottom),
        180: (-1, 0, 0, -1, right, top),
        270: (0, -1, 1, 0, left, top),
    }[rotation]
    # q and Q: whatever the page does to the coordinates must not move the text
    page.contents_add(b"q", prepend=True)
    page.contents_add(
        f"Q\nq\n{' '.join(_number(value) for value in matrix)} cm\n{text}\nQ".encode("ascii"))


def page_text(page: OcrPage, width: float, height: float, font_name: str) -> str:
    """Return the PDF operators that write the text of a page of that size, in points."""
    scale_x, scale_y = width / page.width, height / page.height
    operators = []
    for line in page.lines:
        words = [(word.text.strip(), word.box) for word in line.words if word.text.strip()]
        if not words:
            continue
        _, top, _, bottom = line.box
        size = max(1, round((bottom - top) * HEIGHT_SCALE * scale_y))
        baseline = height - (bottom - BASELINE_SHARE * (bottom - top)) * scale_y
        operators.append("BT\n3 Tr")  # 3: neither filled nor stroked, invisible
        previous_x = 0.0
        for position, (text, (word_left, _, word_right, _)) in enumerate(words):
            x = word_left * scale_x
            if position == 0:
                operators.append(f"1 0 0 1 {_number(x)} {_number(baseline)} Tm {font_name} {size} Tf")
            else:
                operators.append(f"{_number(x - previous_x)} 0 Td")
            previous_x = x
            codes, count = _encode(text)
            stretch = 100 * max(word_right - word_left, 1) * scale_x / (size * CHARACTER_WIDTH * count)
            space = "0020" if position < len(words) - 1 else ""
            operators.append(f"{stretch:.3f} Tz [ <{codes}{space}> ] TJ")
        operators.append("ET")
    return "\n".join(operators)


def _encode(text: str) -> Tuple[str, int]:
    """Return a text as the codes of the font, in hexadecimal, and their number."""
    codes = text.encode("utf-16-be", "replace")
    return codes.hex().upper(), len(codes) // 2


def _number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _inherited(page: Any, key: str) -> Any:
    """Return an attribute of a page, which can be set on a parent node instead."""
    node = page.obj
    while node is not None:
        if key in node:
            return node[key]
        node = node.get("/Parent")
    return None


def _displayed_rotation(page: Any) -> int:
    """Return by how many degrees clockwise a page is turned when displayed."""
    rotation = _inherited(page, "/Rotate")
    return int(rotation) % 360 if rotation is not None else 0


def _make_font(document: Any) -> Any:
    """Add the font to a document: the same objects as in a PDF of Tesseract."""
    from pikepdf import Array, Dictionary, Name, Stream, String

    font_data = FONT_FILE.read_bytes()
    font_file = Stream(document, font_data)
    font_file.Length1 = len(font_data)
    descriptor = document.make_indirect(Dictionary(
        Type=Name.FontDescriptor, FontName=Name.GlyphLessFont, Flags=5,
        FontBBox=[0, 0, 500, 1000], Ascent=1000, CapHeight=1000, Descent=-1,
        ItalicAngle=0, StemV=80, FontFile2=font_file))
    descendant = document.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.CIDFontType2, BaseFont=Name.GlyphLessFont,
        CIDSystemInfo=Dictionary(
            Registry=String("Adobe"), Ordering=String("Identity"), Supplement=0),
        # Every character is glyph 1, the empty one
        CIDToGIDMap=Stream(document, b"\x00\x01" * 65536),
        DW=int(1000 * CHARACTER_WIDTH), FontDescriptor=descriptor))
    return document.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.Type0, BaseFont=Name.GlyphLessFont,
        Encoding=Name("/Identity-H"), DescendantFonts=Array([descendant]),
        ToUnicode=Stream(document, TO_UNICODE)))
