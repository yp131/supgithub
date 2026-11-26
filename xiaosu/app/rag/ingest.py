"""Extract searchable text from supported knowledge files."""

from io import BytesIO
from pathlib import Path
from typing import Literal
from zipfile import BadZipFile, ZipFile


DocumentFormat = Literal["markdown", "txt", "docx"]
FORMATS: dict[str, DocumentFormat] = {".md": "markdown", ".txt": "txt", ".docx": "docx"}
MAX_SOURCE_BYTES = 1_000_000
MAX_DOCX_BYTES = 10_000_000
MAX_DOCX_EXPANDED_BYTES = 50_000_000


class DocumentImportError(ValueError):
    pass


def document_format(name: str) -> DocumentFormat:
    _, dot, extension = name.lower().rpartition(".")
    try:
        return FORMATS[dot + extension]
    except KeyError:
        raise DocumentImportError("unsupported_document_format") from None


def read_document(path: Path) -> str:
    try:
        if document_format(path.name) == "docx":
            return read_docx(path)
        with path.open(encoding="utf-8-sig") as file:
            return file.read(MAX_SOURCE_BYTES + 1)
    except UnicodeDecodeError:
        raise DocumentImportError("invalid_utf8") from None
    except OSError:
        raise DocumentImportError("document_read_failed") from None


def read_docx(path: Path) -> str:
    from docx import Document
    from docx.opc.exceptions import PackageNotFoundError
    from docx.table import Table

    with path.open("rb") as file:
        data = file.read(MAX_DOCX_BYTES + 1)
    if len(data) > MAX_DOCX_BYTES:
        raise DocumentImportError("docx_too_large")
    try:
        with ZipFile(BytesIO(data)) as archive:
            expanded_size = sum(member.file_size for member in archive.infolist())
    except BadZipFile:
        raise DocumentImportError("invalid_docx") from None
    if expanded_size > MAX_DOCX_EXPANDED_BYTES:
        raise DocumentImportError("docx_too_large")
    try:
        document = Document(BytesIO(data))
        blocks = []
        for block in document.iter_inner_content():
            if isinstance(block, Table):
                blocks.extend("\t".join(cell.text for cell in row.cells) for row in block.rows)
            else:
                blocks.append(block.text)
    except (BadZipFile, KeyError, PackageNotFoundError, SyntaxError, ValueError):
        raise DocumentImportError("invalid_docx") from None
    return "\n\n".join(block for block in blocks if block.strip())
