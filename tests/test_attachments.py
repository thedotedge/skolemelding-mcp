import io
import stat
import sys
from pathlib import Path

import pytest
from mcp.types import EmbeddedResource, ImageContent, TextContent
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from skolemelding_mcp.api.models import Attachment, Child
from skolemelding_mcp.attachments import package_attachment, safe_filename

CHILD = Child(
    id="kari0001",
    first_name="Kari",
    full_name="Kari Nordmann",
    school_id=None,
    school_name=None,
    class_name=None,
    on_behalf_of="kari0001",
)


def att(filename: str, content_type: str | None = None) -> Attachment:
    return Attachment(id="a1", filename=filename, path="/p", size=None, content_type=content_type)


def make_pdf(text: str) -> bytes:
    w = PdfWriter()
    page = w.add_blank_page(200, 200)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    add = w._add_object  # pyright: ignore[reportPrivateUsage]
    fonts = DictionaryObject({NameObject("/F1"): add(font)})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = add(stream)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_attachment_image(tmp_path: Path) -> None:
    res = package_attachment(CHILD, att("a.png"), b"\x89PNG\r\n", tmp_path)
    assert len(res) == 1 and isinstance(res[0], ImageContent)
    assert res[0].mime_type == "image/png"


def test_attachment_small_pdf(tmp_path: Path) -> None:
    res = package_attachment(CHILD, att("a.pdf"), make_pdf("Hello world"), tmp_path)
    assert isinstance(res[0], EmbeddedResource)
    assert str(res[0].resource.uri) == "skolemelding://attachment/kari0001/a1"
    assert res[0].resource.mime_type == "application/pdf"
    assert isinstance(res[1], TextContent) and "Hello world" in res[1].text


def test_attachment_bad_pdf_text_failed(tmp_path: Path) -> None:
    res = package_attachment(CHILD, att("a.pdf"), b"not a pdf", tmp_path)
    assert isinstance(res[1], TextContent) and "text extraction failed" in res[1].text


def test_attachment_small_other_uses_content_type(tmp_path: Path) -> None:
    res = package_attachment(CHILD, att("noext", "application/x-foo"), b"abc", tmp_path)
    assert len(res) == 1 and isinstance(res[0], EmbeddedResource)
    assert res[0].resource.mime_type == "application/x-foo"


def test_attachment_large_saved(tmp_path: Path) -> None:
    res = package_attachment(CHILD, att("big.bin"), b"x" * 2_000_000, tmp_path)
    dest = tmp_path / "Kari" / "big.bin"
    assert dest.read_bytes() == b"x" * 2_000_000
    assert isinstance(res[0], TextContent) and str(dest) in res[0].text
    res2 = package_attachment(CHILD, att("big.bin"), b"y" * 2_000_000, tmp_path)
    assert isinstance(res2[0], TextContent) and "big (1).bin" in res2[0].text
    assert (tmp_path / "Kari" / "big (1).bin").exists()


@pytest.mark.parametrize("name", ["../../etc/passwd", "..\\..\\etc\\passwd", "/etc/passwd"])
def test_attachment_filename_traversal(tmp_path: Path, name: str) -> None:
    downloads = tmp_path / "dl"
    package_attachment(CHILD, att(name), b"x" * 2_000_000, downloads)
    saved = list(downloads.rglob("*"))
    files = [p for p in saved if p.is_file()]
    assert [p.relative_to(downloads).as_posix() for p in files] == ["Kari/passwd"]
    assert not (tmp_path / "etc").exists()


def test_attachment_empty_name_fallback(tmp_path: Path) -> None:
    package_attachment(CHILD, att("../"), b"x" * 2_000_000, tmp_path)
    assert (tmp_path / "Kari" / "attachment").is_file()


def test_large_image_saved_not_inlined(tmp_path: Path) -> None:
    res = package_attachment(CHILD, att("big.png"), b"x" * 2_000_000, tmp_path)
    assert len(res) == 1 and isinstance(res[0], TextContent)
    assert (tmp_path / "Kari" / "big.png").is_file()


def test_pdf_text_stops_extracting_after_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from skolemelding_mcp import attachments

    extracted: list[int] = []

    class Page:
        def __init__(self, i: int) -> None:
            self.i = i

        def extract_text(self) -> str:
            extracted.append(self.i)
            return "  " if self.i == 0 else "y" * 9_000

    class Reader:
        def __init__(self, stream: object) -> None:
            del stream
            self.pages = [Page(i) for i in range(10)]

    monkeypatch.setattr(attachments, "PdfReader", Reader)
    res = attachments._pdf_text(b"%PDF")  # pyright: ignore[reportPrivateUsage]
    assert extracted == [0, 1, 2, 3]  # 3 x 9000 chars passes the 20000 limit
    expected = ("y" * 9_000 + "\n") * 3
    assert res.text == (
        f"Extracted PDF text:\n{expected[: attachments.MAX_PDF_CHARS]}"
        f"\n[truncated to {attachments.MAX_PDF_CHARS} characters]"
    )


POSIX = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and symlinks")


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ('a:b<c>d"e|f?g*h.pdf', "abcdefgh.pdf"),
        ("report.pdf. . ", "report.pdf"),
        ("CON", "_CON"),
        ("con.txt", "_con.txt"),
        ("Com1.pdf", "_Com1.pdf"),
        ("LPT9", "_LPT9"),
        ("NUL.tar.gz", "_NUL.tar.gz"),
        ("CONSOLE.txt", "CONSOLE.txt"),
        ("COM10.txt", "COM10.txt"),
        ("...", "attachment"),
        (":", "attachment"),
    ],
)
def test_safe_filename_windows_unsafe(name: str, expected: str) -> None:
    assert safe_filename(name) == expected


@POSIX
def test_saved_file_and_dir_are_private(tmp_path: Path) -> None:
    package_attachment(CHILD, att("big.bin"), b"x" * 2_000_000, tmp_path / "dl")
    assert stat.S_IMODE((tmp_path / "dl" / "Kari").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "dl" / "Kari" / "big.bin").stat().st_mode) == 0o600


@POSIX
def test_symlinked_child_dir_is_refused(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    downloads = tmp_path / "dl"
    downloads.mkdir()
    (downloads / "Kari").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(OSError):
        package_attachment(CHILD, att("big.bin"), b"x" * 2_000_000, downloads)
    assert list(elsewhere.iterdir()) == []


@POSIX
def test_symlinked_downloads_root_is_refused(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    downloads = tmp_path / "dl"
    downloads.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(OSError):
        package_attachment(CHILD, att("big.bin"), b"x" * 2_000_000, downloads)
    assert list(elsewhere.iterdir()) == []


@POSIX
def test_existing_symlink_at_destination_is_never_followed(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    downloads = tmp_path / "dl"
    (downloads / "Kari").mkdir(parents=True)
    (downloads / "Kari" / "big.bin").symlink_to(victim)
    (downloads / "Kari" / "dangling.bin").symlink_to(tmp_path / "nowhere")
    package_attachment(CHILD, att("big.bin"), b"x" * 2_000_000, downloads)
    package_attachment(CHILD, att("dangling.bin"), b"x" * 2_000_000, downloads)
    assert victim.read_text() == "keep"
    assert not (tmp_path / "nowhere").exists()
    assert (downloads / "Kari" / "big (1).bin").read_bytes() == b"x" * 2_000_000
    assert (downloads / "Kari" / "dangling (1).bin").is_file()


@pytest.mark.parametrize(
    ("name", "mime"),
    [
        ("a.png", "image/png"),
        ("a.jpg", "image/jpeg"),
        ("a.gif", "image/gif"),
        ("a.webp", "image/webp"),
    ],
)
def test_raster_images_are_inlined(tmp_path: Path, name: str, mime: str) -> None:
    res = package_attachment(CHILD, att(name), b"img", tmp_path)
    assert len(res) == 1 and isinstance(res[0], ImageContent) and res[0].mime_type == mime


@pytest.mark.parametrize(
    ("name", "content_type"),
    [("a.svg", None), ("noext", "image/svg+xml"), ("a.bmp", None), ("a.tiff", None)],
)
def test_other_images_are_not_inlined_as_images(
    tmp_path: Path, name: str, content_type: str | None
) -> None:
    res = package_attachment(CHILD, att(name, content_type), b"<svg/>", tmp_path)
    assert not any(isinstance(r, ImageContent) for r in res)
    assert isinstance(res[0], EmbeddedResource)


def test_pdf_text_reads_at_most_50_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    from skolemelding_mcp import attachments

    extracted: list[int] = []

    class Page:
        def __init__(self, i: int) -> None:
            self.i = i

        def extract_text(self) -> str:
            extracted.append(self.i)
            return "y"

    class Reader:
        def __init__(self, stream: object) -> None:
            del stream
            self.pages = [Page(i) for i in range(500)]

    monkeypatch.setattr(attachments, "PdfReader", Reader)
    res = attachments._pdf_text(b"%PDF")  # pyright: ignore[reportPrivateUsage]
    assert extracted == list(range(attachments.MAX_PDF_PAGES)) and attachments.MAX_PDF_PAGES == 50
    assert "first 50 pages" in res.text


def test_pdf_text_skipped_for_huge_pdfs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from skolemelding_mcp import attachments

    assert attachments.MAX_PDF_EXTRACT_BYTES == 20 * 1024 * 1024

    def boom(stream: object) -> None:
        raise AssertionError("must not parse")

    monkeypatch.setattr(attachments, "PdfReader", boom)
    monkeypatch.setattr(attachments, "MAX_PDF_EXTRACT_BYTES", 10)
    res = package_attachment(CHILD, att("a.pdf"), b"%PDF" + b"x" * 20, tmp_path)
    assert isinstance(res[-1], TextContent) and "too large" in res[-1].text
