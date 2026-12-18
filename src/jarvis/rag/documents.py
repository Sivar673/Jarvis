"""Turning files into chunks. Text extraction and splitting, nothing clever.

Supported by design rather than by ambition: plain text, Markdown, PDF, and
source code. Everything else is skipped with a reason the UI can show, which
is better than a half-working extractor that silently produces garbage the
retriever then ranks highly.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

TEXT_SUFFIXES = {
    ".txt", ".md", ".markdown", ".rst", ".org",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".rs", ".go", ".java", ".c", ".h",
    ".cpp", ".hpp", ".sh", ".zsh", ".bash", ".toml", ".yaml", ".yml",
    ".json", ".csv", ".html", ".css", ".sql", ".ini", ".cfg", ".tex",
}
PDF_SUFFIXES = {".pdf"}

MAX_FILE_BYTES = 20 * 1024 * 1024
"""Skip anything larger. A 200MB file is not personal notes, and reading one
into memory to chunk it is how the indexer gets killed by the OOM killer
halfway through a folder."""

CHUNK_CHARS = 1200
CHUNK_OVERLAP = 180
"""Overlap so a sentence spanning a boundary is retrievable from either side.
Roughly 15%, which is the usual compromise between recall and index size."""


@dataclass(frozen=True)
class Chunk:
    text: str
    source: str
    """Absolute path of the file it came from."""

    ordinal: int
    """Which chunk of that file, 0-based. With `source`, this is a citation."""

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()[:16]

    @property
    def chunk_id(self) -> str:
        return f"{hashlib.sha256(self.source.encode()).hexdigest()[:10]}:{self.ordinal}"


@dataclass
class Document:
    path: Path
    chunks: list[Chunk] = field(default_factory=list)
    skipped: str = ""
    """Why this file produced nothing. Empty when it worked."""

    @property
    def ok(self) -> bool:
        return not self.skipped and bool(self.chunks)


def chunk_text(text: str, source: str) -> list[Chunk]:
    """Split on paragraph boundaries where possible, hard-wrap where not.

    Splitting mid-sentence makes a chunk that retrieves well and reads badly,
    and the user sees these as citations, so boundaries are chosen at blank
    lines first and only then by length.
    """
    text = text.replace("\r\n", "\n").strip()
    if not text:
        return []

    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        if len(paragraph) > CHUNK_CHARS:
            if current:
                chunks.append(current)
                current = ""
            for start in range(0, len(paragraph), CHUNK_CHARS - CHUNK_OVERLAP):
                chunks.append(paragraph[start:start + CHUNK_CHARS])
            continue
        if len(current) + len(paragraph) + 2 > CHUNK_CHARS:
            chunks.append(current)
            # Carry the tail of the previous chunk so a boundary-spanning
            # sentence is findable from both sides.
            current = (current[-CHUNK_OVERLAP:] + "\n\n" + paragraph
                       if CHUNK_OVERLAP else paragraph)
        else:
            current = f"{current}\n\n{paragraph}" if current else paragraph
    if current.strip():
        chunks.append(current)

    return [Chunk(text=c.strip(), source=source, ordinal=i)
            for i, c in enumerate(chunks) if c.strip()]


def load_document(path: Path) -> Document:
    path = Path(path).expanduser()
    document = Document(path=path)

    if not path.is_file():
        document.skipped = "not a file"
        return document
    try:
        size = path.stat().st_size
    except OSError as exc:
        document.skipped = f"cannot stat: {exc.strerror}"
        return document
    if size == 0:
        document.skipped = "empty file"
        return document
    if size > MAX_FILE_BYTES:
        document.skipped = f"{size // 1_048_576}MB exceeds the {MAX_FILE_BYTES // 1_048_576}MB limit"
        return document

    suffix = path.suffix.lower()
    try:
        if suffix in PDF_SUFFIXES:
            text = _read_pdf(path)
        elif suffix in TEXT_SUFFIXES:
            text = path.read_text(encoding="utf-8", errors="replace")
        else:
            document.skipped = f"unsupported type {suffix or '(none)'}"
            return document
    except Exception as exc:  # noqa: BLE001 - one bad file must not stop a folder
        document.skipped = f"{type(exc).__name__}: {exc}"
        return document

    document.chunks = chunk_text(text, str(path.resolve()))
    if not document.chunks:
        document.skipped = "no extractable text"
    return document


def _read_pdf(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    pages = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:  # noqa: BLE001 - a broken page is not a broken document
            continue
    return "\n\n".join(p for p in pages if p.strip())


def load_folder(root: Path, *, recursive: bool = True) -> list[Document]:
    """Every supported file under `root`. Hidden directories are skipped.

    `.git` alone can be tens of thousands of files, and indexing it buries
    real notes under packfile noise.
    """
    root = Path(root).expanduser()
    if not root.is_dir():
        return [Document(path=root, skipped="not a directory")]

    out: list[Document] = []
    walker = root.rglob("*") if recursive else root.glob("*")
    for candidate in sorted(walker):
        if any(part.startswith(".") for part in candidate.relative_to(root).parts):
            continue
        if candidate.is_dir():
            continue
        if candidate.suffix.lower() not in TEXT_SUFFIXES | PDF_SUFFIXES:
            continue
        out.append(load_document(candidate))
    return out
