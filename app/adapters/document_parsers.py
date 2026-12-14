"""Bounded local text extraction for PDF, DOCX and TXT uploads (PRD section 8).

Extraction runs in the ingestion worker. Every parser checks its bounds
*before* and *during* parsing: file size is enforced by the caller, PDF page
count and cumulative character count are enforced here, and DOCX archives are
inspected as ZIP structures before python-docx ever opens them. Nothing is
fetched over the network and no embedded object is executed.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import (
    DOCUMENT_LIMIT_EXCEEDED,
    EXTRACTION_FAILED,
    UNSUPPORTED_FILE,
    ApiError,
)

MAX_PDF_PAGES = 100
MAX_EXTRACTED_CHARS = 100_000
MAX_DOCX_ENTRIES = 1_000
MAX_DOCX_EXPANDED_BYTES = 50 * 1024 * 1024
MAX_DOCX_EXPANSION_RATIO = 100

EXTENSION_MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
}


@dataclass(frozen=True)
class Segment:
    """One locatable piece of extracted text (a page, section or paragraph group)."""

    text: str
    location_kind: str  # "page" | "section" | "paragraph"
    location_label: str


@dataclass
class ExtractionResult:
    segments: list[Segment] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    character_count: int = 0


def _extraction_failed(message: str) -> ApiError:
    return ApiError(422, EXTRACTION_FAILED, message)


def _limit_exceeded(message: str) -> ApiError:
    return ApiError(422, DOCUMENT_LIMIT_EXCEEDED, message)


def extract(path: Path, extension: str) -> ExtractionResult:
    """Extract bounded text from a privately stored upload."""
    extension = extension.lower()
    if extension == ".txt":
        return _extract_txt(path)
    if extension == ".pdf":
        return _extract_pdf(path)
    if extension == ".docx":
        return _extract_docx(path)
    raise ApiError(415, UNSUPPORTED_FILE, "Supported files are PDF with readable text, DOCX and UTF-8 TXT.")


# ------------------------------------------------------------------------- TXT
def _extract_txt(path: Path) -> ExtractionResult:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise _extraction_failed("The uploaded file could not be read.") from exc
    try:
        # utf-8-sig accepts an optional BOM and rejects undecodable content.
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ApiError(
            415,
            UNSUPPORTED_FILE,
            "This text file is not UTF-8. Save it as UTF-8 text and upload it again.",
        ) from exc
    if len(text) > MAX_EXTRACTED_CHARS:
        raise _limit_exceeded(
            f"This file extracts to more than {MAX_EXTRACTED_CHARS:,} characters, the per-document limit. "
            "Upload a shorter document."
        )
    result = ExtractionResult(character_count=len(text))
    paragraphs = [chunk.strip() for chunk in text.replace("\r\n", "\n").split("\n\n")]
    number = 0
    for paragraph in paragraphs:
        if not paragraph:
            continue
        number += 1
        result.segments.append(
            Segment(text=paragraph, location_kind="paragraph", location_label=f"Paragraph {number}")
        )
    # A file with no blank-line paragraphs still yields its whole text.
    if not result.segments and text.strip():
        result.segments.append(
            Segment(text=text.strip(), location_kind="paragraph", location_label="Paragraph 1")
        )
    if not result.segments:
        raise _extraction_failed("This text file contains no readable text.")
    return result


# ------------------------------------------------------------------------- PDF
def _extract_pdf(path: Path) -> ExtractionResult:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(str(path))
    except (PdfReadError, ValueError, OSError) as exc:
        raise _extraction_failed("This PDF could not be read. It may be corrupt.") from exc
    if reader.is_encrypted:
        raise _extraction_failed("This PDF is encrypted. Upload an unencrypted copy with readable text.")
    pages = reader.pages
    if len(pages) > MAX_PDF_PAGES:
        raise _limit_exceeded(
            f"This PDF has {len(pages)} pages; the limit is {MAX_PDF_PAGES}. Upload a shorter document."
        )
    result = ExtractionResult()
    for index, page in enumerate(pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception as exc:  # a single damaged page must not hang the worker
            raise _extraction_failed(f"Page {index} of this PDF could not be read.") from exc
        cleaned = text.strip()
        if cleaned:
            result.character_count += len(cleaned)
            if result.character_count > MAX_EXTRACTED_CHARS:
                raise _limit_exceeded(
                    f"This PDF extracts to more than {MAX_EXTRACTED_CHARS:,} characters, "
                    "the per-document limit. Upload a shorter document."
                )
            result.segments.append(
                Segment(text=cleaned, location_kind="page", location_label=f"Page {index}")
            )
        else:
            result.warnings.append(
                f"Page {index} has no extractable text; it may be image-only. StudioGuide does not use OCR."
            )
    if not result.segments:
        raise _extraction_failed(
            "This PDF contains no readable text. Scanned or image-only PDFs need a text-based copy."
        )
    return result


# ------------------------------------------------------------------------ DOCX
def _check_docx_archive(path: Path, byte_size: int) -> None:
    """Inspect the ZIP structure before any XML parsing happens."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_DOCX_ENTRIES:
                raise _limit_exceeded(
                    f"This DOCX contains more than {MAX_DOCX_ENTRIES} archive entries. "
                    "Upload a simpler document."
                )
            expanded = sum(info.file_size for info in infos)
            if expanded > MAX_DOCX_EXPANDED_BYTES:
                raise _limit_exceeded(
                    "This DOCX expands beyond the 50 MiB limit. Upload a smaller document."
                )
            if byte_size > 0 and expanded > MAX_DOCX_EXPANSION_RATIO * byte_size:
                raise _limit_exceeded(
                    "This DOCX looks like a compressed archive bomb and was rejected. "
                    "Upload the original Word document instead of a repacked copy."
                )
            if "word/document.xml" not in archive.namelist():
                raise ApiError(
                    415,
                    UNSUPPORTED_FILE,
                    "This file is not a Word DOCX document. Upload a .docx file saved by Word or LibreOffice.",
                )
    except zipfile.BadZipFile as exc:
        raise ApiError(
            415,
            UNSUPPORTED_FILE,
            "This file is not a readable DOCX document. Upload a .docx file saved by Word or LibreOffice.",
        ) from exc


def _extract_docx(path: Path) -> ExtractionResult:
    import docx

    try:
        byte_size = path.stat().st_size
    except OSError as exc:
        raise _extraction_failed("The uploaded file could not be read.") from exc
    _check_docx_archive(path, byte_size)
    try:
        document = docx.Document(str(path))
    except Exception as exc:
        raise _extraction_failed("This DOCX could not be read. It may be corrupt.") from exc

    result = ExtractionResult()
    current_heading: str | None = None
    buffer: list[str] = []
    paragraph_counter = 0

    def flush_buffer() -> None:
        text = "\n".join(part for part in buffer if part.strip())
        buffer.clear()
        if not text.strip():
            return
        label = current_heading or "Opening section"
        result.segments.append(Segment(text=text.strip(), location_kind="section", location_label=label))

    from docx.table import Table
    from docx.text.paragraph import Paragraph

    for child in document.element.body.iterchildren():
        if child.tag.endswith("}p"):
            paragraph = Paragraph(child, document)
            text = paragraph.text.strip()
            if not text:
                continue
            style_name = paragraph.style.name if paragraph.style is not None else ""
            if style_name.lower().startswith("heading"):
                flush_buffer()
                current_heading = text
                continue
            paragraph_counter += 1
            buffer.append(text)
        elif child.tag.endswith("}tbl"):
            table = Table(child, document)
            rows: list[str] = []
            for row in table.rows:
                cells = [" ".join(cell.text.split()) for cell in row.cells]
                if any(cells):
                    rows.append(" | ".join(cells))
            if rows:
                buffer.append("\n".join(rows))
    flush_buffer()

    if not result.segments:
        raise _extraction_failed("This DOCX contains no readable text.")
    result.character_count = sum(len(segment.text) for segment in result.segments)
    if result.character_count > MAX_EXTRACTED_CHARS:
        raise _limit_exceeded(
            f"This DOCX extracts to more than {MAX_EXTRACTED_CHARS:,} characters, "
            "the per-document limit. Upload a shorter document."
        )
    return result


def sniff_extension(data: bytes) -> str | None:
    """Lightweight structure check used before storing an upload.

    The real parsers still run during processing; this only rejects files
    whose bytes plainly contradict their claimed extension.
    """
    if data[:5] == b"%PDF-":
        return ".pdf"
    if data[:2] == b"PK" and len(data) >= 4:
        # ZIP container: allow through to processing, which verifies DOCX shape.
        return ".docx"
    try:
        data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    return ".txt"
