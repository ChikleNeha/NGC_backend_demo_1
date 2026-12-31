"""Document parsers for pdf, docx, md, txt and html (spec 11.2 step 2).

Parsing normalizes content into ordered sections with heading paths and detected language.
No network access, no model calls and no raw text is logged.
"""

from __future__ import annotations

import html
import re
import zipfile
import zlib
from collections.abc import Iterable
from html.parser import HTMLParser
from io import BytesIO
from typing import ClassVar
from xml.etree import ElementTree  # nosec B405 - DOCX XML is parsed without DTD or entities

from app.domain.search.chunking import Section

PARSER_VERSION = "1"
SUPPORTED_EXTENSIONS = ("pdf", "docx", "md", "txt", "html")

_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_LATIN = re.compile(r"[A-Za-z]")
_MR_MARKERS = ("आहे", "आहेत", "आणि", "नाही", "माझे", "माझ्या", "तक्रार", "पाणी", "स्वच्छता")
_HI_MARKERS = ("है", "हैं", "और", "नहीं", "मेरा", "मेरी", "शिकायत", "पानी", "सफाई")


def detect_language(text: str, default: str = "en") -> str:
    """Detect en/mr/hi from script and common markers. Conservative on mixed text."""
    devanagari = len(_DEVANAGARI.findall(text))
    latin = len(_LATIN.findall(text))
    if devanagari > max(4, latin // 2):
        mr = sum(text.count(marker) for marker in _MR_MARKERS)
        hi = sum(text.count(marker) for marker in _HI_MARKERS)
        if mr > hi:
            return "mr"
        if hi > mr:
            return "hi"
        if default in ("mr", "hi"):
            return default
        # Devanagari without markers defaults to Hindi, the larger of the two.
        return "hi"
    return "en" if latin or not text.strip() else default


def _decode(data: bytes) -> str:
    return data.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _append_section(
    sections: list[Section],
    heading_path: tuple[str, ...],
    parts: list[str],
    default_language: str,
) -> None:
    text = "\n".join(part.strip() for part in parts if part.strip()).strip()
    if not text:
        return
    language = detect_language(text, default_language)
    sections.append(Section(heading_path=heading_path, text=text, language=language))


def parse_markdown(text: str, default_language: str = "en") -> list[Section]:
    sections: list[Section] = []
    stack: list[tuple[int, str]] = []
    current_path: tuple[str, ...] = ()
    body: list[str] = []
    for line in text.splitlines():
        match = _MD_HEADING.match(line)
        if match:
            _append_section(sections, current_path, body, default_language)
            body = []
            level = len(match.group(1))
            heading = match.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading))
            current_path = tuple(item[1] for item in stack)
        else:
            body.append(line)
    _append_section(sections, current_path, body, default_language)
    return sections


def parse_plain_text(text: str, default_language: str = "en") -> list[Section]:
    """Plain text keeps paragraphs; short standalone lines become headings."""
    sections: list[Section] = []
    path: tuple[str, ...] = ()
    body: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        is_heading = (
            bool(stripped)
            and len(stripped) <= 100
            and not stripped.endswith((".", "?", "!", ";"))
            and stripped == line.strip()
            and (stripped.isupper() or stripped.endswith(":"))
        )
        if is_heading and len(stripped.split()) <= 10:
            _append_section(sections, path, body, default_language)
            body = []
            path = (stripped.rstrip(":"),)
        else:
            body.append(line)
    _append_section(sections, path, body, default_language)
    return sections or [Section((), text.strip(), default_language)] if text.strip() else []


class _HTMLTextParser(HTMLParser):
    SKIP: ClassVar[set[str]] = {"script", "style", "nav", "footer", "header", "noscript"}
    HEADINGS: ClassVar[dict[str, int]] = {
        "h1": 1,
        "h2": 2,
        "h3": 3,
        "h4": 4,
        "h5": 5,
        "h6": 6,
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag in self.SKIP:
            self.skip_depth += 1
            return
        if tag in self.HEADINGS:
            self.parts.append(f"\n{'#' * self.HEADINGS[tag]} ")
        elif tag in {"p", "li", "tr", "div", "br", "section"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self.skip_depth:
            self.skip_depth -= 1
        elif tag in self.HEADINGS or tag in {"p", "li", "tr", "div", "section"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.parts.append(data)


def parse_html(text: str, default_language: str = "en") -> list[Section]:
    parser = _HTMLTextParser()
    parser.feed(text)
    normalized = html.unescape("".join(parser.parts))
    normalized = re.sub(r"[ \t]+", " ", normalized)
    return parse_markdown(normalized, default_language)


def _docx_heading_level(style: str | None) -> int:
    if not style:
        return 0
    lowered = style.lower()
    match = re.search(r"heading\s*(\d)", lowered)
    if match:
        return min(6, int(match.group(1)))
    if lowered in {"title", "subtitle"}:
        return 1
    return 0


def parse_docx(data: bytes, default_language: str = "en") -> list[Section]:
    with zipfile.ZipFile(BytesIO(data)) as archive:
        document = archive.read("word/document.xml")
    # stdlib parser does not resolve external entities; uploads are size capped
    root = ElementTree.fromstring(document)  # noqa: S314  # nosec B314
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    sections: list[Section] = []
    stack: list[tuple[int, str]] = []
    path: tuple[str, ...] = ()
    body: list[str] = []
    for paragraph in root.findall(".//w:p", ns):
        texts = [node.text or "" for node in paragraph.findall(".//w:t", ns)]
        line = "".join(texts).strip()
        if not line:
            body.append("")
            continue
        style_node = paragraph.find("./w:pPr/w:pStyle", ns)
        style = style_node.get(f"{{{ns['w']}}}val") if style_node is not None else None
        level = _docx_heading_level(style)
        if level:
            _append_section(sections, path, body, default_language)
            body = []
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, line))
            path = tuple(item[1] for item in stack)
        else:
            body.append(line)
    _append_section(sections, path, body, default_language)
    return sections


_PDF_STREAM = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_PDF_TJ = re.compile(rb"\((?:\\.|[^\\()])*\)\s*Tj")
_PDF_TJ_ARRAY = re.compile(rb"\[(.*?)\]\s*TJ", re.DOTALL)
_PDF_STRING = re.compile(rb"\((?:\\.|[^\\()])*\)")


def _pdf_strings(chunk: bytes) -> list[str]:
    values: list[str] = []

    def decode(raw: bytes) -> str:
        raw = raw[1:-1]
        raw = raw.replace(b"\\(", b"(").replace(b"\\)", b")").replace(b"\\\\", b"\\")
        return raw.decode("latin-1", errors="replace")

    for match in _PDF_TJ.finditer(chunk):
        values.append(decode(match.group(0)[: match.group(0).rfind(b")") + 1]))
    for array in _PDF_TJ_ARRAY.finditer(chunk):
        for match in _PDF_STRING.finditer(array.group(1)):
            values.append(decode(match.group(0)))
    return values


def parse_pdf(data: bytes, default_language: str = "en") -> list[Section]:
    """Best-effort text extraction for simple PDFs (Flate streams and literal strings)."""
    page_texts: list[str] = []
    for match in _PDF_STREAM.finditer(data):
        payload = match.group(1)
        if payload.startswith((b"x\x9c", b"\x78\x01")):
            try:
                payload = zlib.decompress(payload)
            except zlib.error:
                continue
        if b"Tj" not in payload and b"TJ" not in payload:
            continue
        pieces = _pdf_strings(payload)
        if pieces:
            page_texts.append(" ".join(pieces))
    text = "\n\n".join(page_texts)
    if not text.strip():
        return []
    return parse_plain_text(text, default_language)


def parse_document(data: bytes, filename: str, default_language: str = "en") -> list[Section]:
    extension = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if extension == "pdf":
        sections = parse_pdf(data, default_language)
    elif extension == "docx":
        sections = parse_docx(data, default_language)
    elif extension == "md":
        sections = parse_markdown(_decode(data), default_language)
    elif extension == "html":
        sections = parse_html(_decode(data), default_language)
    else:
        sections = parse_plain_text(_decode(data), default_language)
    return [section for section in sections if section.text.strip()]


def html_sections(sections: Iterable[Section]) -> str:
    """Debug helper: heading path and text only for tests, never logged."""
    return "\n".join(f"{' > '.join(s.heading_path)}: {s.text}" for s in sections)
