"""Package downloaded attachments as MCP content."""

import base64
import contextlib
import errno
import io
import mimetypes
import os
import re
import stat
from pathlib import Path
from typing import Final

from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent, TextContent
from pypdf import PdfReader

from skolemelding_mcp.api.models import Attachment, Child

AttachmentResult = list[TextContent | ImageContent | EmbeddedResource]

MAX_INLINE_BYTES = 1_048_576
# Only raster formats are shown to the model as images; SVG (scriptable, can carry text and
# links) and anything else is passed as an embedded resource or saved.
INLINE_IMAGE_TYPES: Final = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
MAX_PDF_CHARS = 20_000
MAX_PDF_PAGES = 50
MAX_PDF_EXTRACT_BYTES = 20 * 1024 * 1024  # larger PDFs are saved but not parsed


_WINDOWS_RESERVED: Final = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_MAX_COPIES: Final = 1000
# O_NOFOLLOW: never write through a symlink planted at the destination (POSIX only).
_CREATE_FLAGS: Final = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
)


def safe_filename(name: str) -> str:
    """A single, portable file name: no directories, control or Windows-reserved characters,
    no trailing dots or spaces, and no reserved device name (``CON``, ``COM1``, ...)."""
    base = re.split(r"[/\\]", name)[-1]
    base = re.sub(r'[\x00-\x1f\x7f:<>"|?*]', "", base).strip().rstrip(" .")
    if base in ("", ".", ".."):
        return "attachment"
    if base.split(".")[0].strip().upper() in _WINDOWS_RESERVED:
        base = f"_{base}"
    return base


def _private_dir(path: Path, *, parents: bool = False) -> None:
    """Create ``path`` 0700 if missing; refuse it if it is a symlink or not a directory."""
    with contextlib.suppress(FileExistsError):
        path.mkdir(mode=0o700, parents=parents)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(errno.ELOOP, "download directory is a symlink or not a directory")


def _create(directory: Path, filename: str) -> tuple[Path, int]:
    """Create a new file (never an existing one or a symlink), adding " (n)" when taken."""
    stem, suffix = Path(filename).stem, Path(filename).suffix
    for n in range(_MAX_COPIES):
        candidate = directory / (filename if n == 0 else f"{stem} ({n}){suffix}")
        try:
            return candidate, os.open(candidate, _CREATE_FLAGS, 0o600)
        except FileExistsError:
            continue
    raise OSError(errno.EEXIST, "too many files with this name")


def _save(child: Child, filename: str, data: bytes, downloads_dir: Path) -> Path:
    _private_dir(downloads_dir, parents=True)
    directory = downloads_dir / safe_filename(child.first_name)
    _private_dir(directory)
    dest, fd = _create(directory, safe_filename(filename))
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return dest


def _pdf_text(data: bytes) -> TextContent:
    if len(data) > MAX_PDF_EXTRACT_BYTES:
        mb = MAX_PDF_EXTRACT_BYTES // (1024 * 1024)
        return TextContent(type="text", text=f"PDF too large for text extraction (> {mb} MB).")
    more_pages = False
    try:
        reader = PdfReader(io.BytesIO(data))
        pages: list[str] = []
        for i, page in enumerate(reader.pages):
            if i >= MAX_PDF_PAGES:
                more_pages = True
                break
            pages.append(page.extract_text() or "")
            # Later pages only append, so once the stripped text is over the limit the
            # truncated result below can no longer change.
            if len("\n".join(pages).strip()) > MAX_PDF_CHARS:
                break
        text = "\n".join(pages).strip()
    except Exception:
        return TextContent(type="text", text="PDF text extraction failed.")
    if len(text) > MAX_PDF_CHARS:
        text = text[:MAX_PDF_CHARS] + f"\n[truncated to {MAX_PDF_CHARS} characters]"
    elif more_pages:
        text += f"\n[text from the first {MAX_PDF_PAGES} pages only]"
    return TextContent(
        type="text", text=f"Extracted PDF text:\n{text}" if text else "PDF has no extractable text."
    )


def package_attachment(
    child: Child, att: Attachment, data: bytes, downloads_dir: Path
) -> AttachmentResult:
    mime = mimetypes.guess_type(att.filename)[0] or att.content_type or "application/octet-stream"
    if mime in INLINE_IMAGE_TYPES and len(data) <= MAX_INLINE_BYTES:
        return [
            ImageContent(type="image", data=base64.b64encode(data).decode("ascii"), mime_type=mime)
        ]
    result: AttachmentResult = []
    if len(data) <= MAX_INLINE_BYTES:
        result.append(
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri=f"skolemelding://attachment/{child.id}/{att.id}",
                    mime_type=mime,
                    blob=base64.b64encode(data).decode("ascii"),
                ),
            )
        )
    else:
        dest = _save(child, att.filename, data, downloads_dir)
        result.append(
            TextContent(type="text", text=f"Attachment too large to inline; saved to {dest}")
        )
    if mime == "application/pdf":
        result.append(_pdf_text(data))
    return result
