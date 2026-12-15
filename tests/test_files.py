"""FR-DOC: files, revisions, dedupe, type sniffing, GPS stripping, access."""

import io
import tarfile
import zipfile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image

from tests.conftest import make_user
from trammel.core import tasks
from trammel.files import services, sniff
from trammel.files.models import Attachment, Blob, Document


def jpeg_with_gps() -> bytes:
    img = Image.new("RGB", (40, 30), "red")
    exif = Image.Exif()
    exif[0x010F] = "TestCam"  # Make
    exif[0x8825] = {1: "N", 2: (47.0, 15.0, 0.0)}  # GPS IFD
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


def test_sniffing_ignores_the_filename():
    assert sniff.detect(b"%PDF-1.7\n...", "drawing.png").kind == "pdf"
    assert sniff.detect(b"\x89PNG\r\n\x1a\n....", "x.pdf").mime == "image/png"
    assert sniff.detect(b"  0\nSECTION\n  2\nHEADER\n", "part.txt").kind == "dxf"
    assert sniff.detect(b'<?xml version="1.0"?><svg xmlns="..."></svg>', "a").kind == "svg"
    assert (
        sniff.detect(b'<?xml version="1.0"?><LightBurnProject AppVersion="1.4">', "j").kind
        == "lightburn"
    )
    assert sniff.detect(b"G21\nG90\nG1 X10 Y10\nM5\n", "cut.txt").kind == "gcode"
    assert sniff.detect(b"solid part\n facet normal 0 0 1\n", "p").kind == "stl"
    binary_stl = b"\x00" * 80 + (1).to_bytes(4, "little") + b"\x00" * 50
    assert sniff.detect(binary_stl, "p.bin", size=len(binary_stl)).kind == "stl"
    assert sniff.detect(b"\x00\x01\x02binary", "x").kind == "other"


def _zip(members: dict[str, bytes], stored_first: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if stored_first:
            zf.writestr(stored_first, members.pop(stored_first), zipfile.ZIP_STORED)
        for member, data in members.items():
            zf.writestr(member, data)
    return buf.getvalue()


def _picture(fmt: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 6), "blue").save(buf, fmt)
    return buf.getvalue()


def _tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo("a.txt")
        info.size = 2
        tf.addfile(info, io.BytesIO(b"hi"))
    return buf.getvalue()


def _ole(stream: str) -> bytes:
    return b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 500 + stream.encode("utf-16-le")


def _exe() -> bytes:
    head = bytearray(b"MZ" + b"\x00" * 126)
    head[60:64] = (64).to_bytes(4, "little")
    head[64:68] = b"PE\x00\x00"
    return bytes(head)


def _iges() -> bytes:
    start = "Part exported from CAD".ljust(72) + "S" + "1".rjust(7)
    return (start + "\n" + ",,".ljust(72) + "G" + "1".rjust(7) + "\n").encode()


COMMON_FORMATS = [
    # (name, bytes, kind, mime): the bytes decide; the name only breaks ties.
    (
        "Shelf tags.xlsx",
        _zip({"[Content_Types].xml": b"<Types/>", "xl/workbook.xml": b"<workbook/>"}),
        "spreadsheet",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    (
        "letter.docx",
        _zip({"[Content_Types].xml": b"<Types/>", "word/document.xml": b"<document/>"}),
        "document",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    (
        "pitch.pptx",
        _zip({"ppt/presentation.xml": b"<presentation/>"}),
        "presentation",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ),
    (
        "prices.ods",
        _zip(
            {"mimetype": b"application/vnd.oasis.opendocument.spreadsheet", "content.xml": b"<x/>"},
            stored_first="mimetype",
        ),
        "spreadsheet",
        "application/vnd.oasis.opendocument.spreadsheet",
    ),
    ("logo.cdr", _zip({"content/riffData.cdr": b"RIFF"}), "coreldraw", "application/x-cdr"),
    ("bracket.f3d", _zip({"Manifest.dat": b"x"}), "fusion360", "application/x-fusion360"),
    ("photos.zip", _zip({"a.txt": b"hi"}), "archive", "application/zip"),
    ("old.doc", _ole("WordDocument"), "document", "application/msword"),
    ("old.xls", _ole("Workbook"), "spreadsheet", "application/vnd.ms-excel"),
    ("unnamed", _ole("PowerPoint Document"), "presentation", "application/vnd.ms-powerpoint"),
    ("note.msg", _ole("__substg1.0_0037001F"), "email", "application/vnd.ms-outlook"),
    ("scan.tif", _picture("TIFF"), "image", "image/tiff"),
    ("scan.bmp", _picture("BMP"), "image", "image/bmp"),
    ("art.psd", b"8BPS\x00\x01" + b"\x00" * 30, "image", "image/vnd.adobe.photoshop"),
    ("art.ai", b"%PDF-1.6\n%Illustrator", "illustrator", "application/pdf"),
    (
        "old.ai",
        b"%!PS-Adobe-3.0\n%%Creator: Adobe Illustrator(R) 8.0\n",
        "illustrator",
        "application/postscript",
    ),
    (
        "seal.eps",
        b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 72 72\n",
        "eps",
        "application/postscript",
    ),
    ("page.ps", b"%!PS-Adobe-3.0\n%%Pages: 1\n", "postscript", "application/postscript"),
    ("plan.dwg", b"AC1032\x00\x00\x00\x00\x00\x01", "dwg", "image/vnd.dwg"),
    (
        "shed.skp",
        b"\xff\xfe\xff\x0eS\x00k\x00e\x00t\x00c\x00h\x00U\x00p\x00 \x00M\x00",
        "sketchup",
        "application/vnd.sketchup.skp",
    ),
    ("part.igs", _iges(), "iges", "model/iges"),
    ("part.obj", b"# Blender\nv 0 0 0\nv 1 0 0\nf 1 2 3\n", "obj", "model/obj"),
    ("sign.plt", b"IN;SP1;PU0,0;PD100,0;", "hpgl", "application/vnd.hp-hpgl"),
    ("clip.mp4", b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00", "video", "video/mp4"),
    ("clip.mov", b"\x00\x00\x00\x14ftypqt  \x00\x00\x02\x00", "video", "video/quicktime"),
    ("clip.webm", b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84webm", "video", "video/webm"),
    ("clip.avi", b"RIFF\x00\x00\x00\x00AVI LIST", "video", "video/x-msvideo"),
    ("memo.wav", b"RIFF\x00\x00\x00\x00WAVEfmt ", "audio", "audio/wav"),
    ("memo.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00", "audio", "audio/mpeg"),
    ("memo.m4a", b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00", "audio", "audio/mp4"),
    ("face.otf", b"OTTO\x00\x0a\x00\x80", "font", "font/otf"),
    ("face.ttf", b"\x00\x01\x00\x00\x00\x0a\x00\x80", "font", "font/ttf"),
    ("face.woff2", b"wOF2\x00\x01\x00\x00", "font", "font/woff2"),
    ("files.7z", b"7z\xbc\xaf\x27\x1c\x00\x04", "archive", "application/x-7z-compressed"),
    ("files.rar", b"Rar!\x1a\x07\x01\x00", "archive", "application/vnd.rar"),
    ("files.gz", b"\x1f\x8b\x08\x00\x00\x00\x00\x00", "archive", "application/gzip"),
    ("files.tar", _tar(), "archive", "application/x-tar"),
    ("setup.exe", _exe(), "program", "application/vnd.microsoft.portable-executable"),
    ("letter.rtf", b"{\\rtf1\\ansi Hello}", "document", "application/rtf"),
    ("orders.csv", b"sku,qty\nTAG-1,4\n", "spreadsheet", "text/csv"),
    ("data.json", b'{"tags": 18}', "json", "application/json"),
    ("page.html", b"<!DOCTYPE html><html><body>Hi</body></html>", "html", "text/html"),
    ("feed.xml", b'<?xml version="1.0"?><rss/>', "xml", "application/xml"),
    ("pickup.ics", b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n", "calendar", "text/calendar"),
    ("bob.vcf", b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Bob\r\n", "contact", "text/vcard"),
    (
        "unnamed",
        b"Received: from mail\r\nFrom: Bob <b@example.com>\r\nSubject: Tags\r\n\r\nHi",
        "email",
        "message/rfc822",
    ),
    ("notes.md", b"# Notes\n\nShelf tags", "text", "text/markdown"),
    ("notes.txt", b"Shelf tags, 18 of them", "text", "text/plain"),
]


@pytest.mark.parametrize(("name", "data", "kind", "mime"), COMMON_FORMATS)
def test_common_formats_are_recognized(tmp_path, name, data, kind, mime):
    path = tmp_path / "upload"
    path.write_bytes(data)
    found = sniff.detect(data[:65536], name, len(data), path=path)
    assert (found.kind, found.mime) == (kind, mime)


def test_the_extension_only_breaks_ties(tmp_path):
    # A zip that says what it is wins over its name; one that doesn't is an archive.
    path = tmp_path / "upload"
    xlsx = COMMON_FORMATS[0][1]
    path.write_bytes(xlsx)
    assert sniff.detect(xlsx, "export.zip", path=path).kind == "spreadsheet"
    plain = _zip({"a.txt": b"hi"})
    path.write_bytes(plain)
    assert sniff.detect(plain, "tags.xlsx", path=path).kind == "archive"
    # A PDF is an Illustrator file only by its name; a text file isn't a font by its name.
    assert sniff.detect(b"%PDF-1.7\n", "drawing.pdf").kind == "pdf"
    assert sniff.detect(b"just words", "face.ttf").kind == "text"
    # A short signature isn't trusted alone: "BM" text, an MZ with no PE header.
    assert sniff.detect(b"BM is a note about bookmarks", "b.txt").kind == "text"
    assert sniff.detect(b"MZ" + b"\x00" * 100, "x.bin").kind == "other"


def test_a_zip_with_a_huge_directory_is_not_opened(tmp_path, monkeypatch):
    path = tmp_path / "upload"
    members = {f"part-{i}.xml": b"" for i in range(40)}
    members["xl/workbook.xml"] = b"<workbook/>"
    data = _zip(members)
    path.write_bytes(data)
    assert sniff.detect(data, "big.xlsx", path=path).kind == "spreadsheet"
    # Past the limit it's an archive, and zipfile is never asked to read it.
    monkeypatch.setattr(sniff, "MAX_ZIP_DIRECTORY", 1000)

    def refuse(*args, **kwargs):
        raise AssertionError("opened")

    monkeypatch.setattr(sniff.zipfile, "ZipFile", refuse)
    assert sniff.detect(data, "big.xlsx", path=path).kind == "archive"
    # So is a file that only starts like a zip.
    path.write_bytes(b"PK\x03\x04 truncated")
    assert sniff.detect(b"PK\x03\x04 truncated", "x.zip", path=path).kind == "archive"


def _pdf() -> bytes:
    import pypdfium2

    pdf = pypdfium2.PdfDocument.new()
    pdf.new_page(200, 100)
    buf = io.BytesIO()
    pdf.save(buf)
    pdf.close()
    return buf.getvalue()


@pytest.mark.django_db
def test_recognized_files_on_their_cards(
    admin_client, admin, customer, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        for name, data in (
            ("Shelf tags.xlsx", COMMON_FORMATS[0][1]),
            ("scan.tif", _picture("TIFF")),
            ("logo.ai", _pdf()),
        ):
            services.upload(
                SimpleUploadedFile(name, data), name=name, attach_to=customer, user=admin
            )
    tasks.run_pending()
    blobs = {b.kind: b for b in Blob.objects.all()}
    assert set(blobs) == {"spreadsheet", "image", "illustrator"}
    # The spreadsheet has no preview: its card says what it is, and it downloads.
    assert blobs["spreadsheet"].thumb_state == "none"
    assert not blobs["spreadsheet"].is_previewable_inline
    # A TIFF and an Illustrator file get pictures. A browser can't show a TIFF,
    # so it opens as its preview; the Illustrator file opens as the PDF it is.
    assert blobs["image"].thumb_state == "ready" and not blobs["image"].is_previewable_inline
    assert blobs["illustrator"].thumb_state == "ready"
    assert blobs["illustrator"].is_previewable_inline
    page = admin_client.get(f"/customers/{customer.pk}/?tab=files").content.decode()
    assert "SPREADSHEET" in page and "ARCHIVE" not in page
    tif = Document.objects.get(title__startswith="scan").current
    ai = Document.objects.get(title__startswith="logo").current
    assert f"/files/revision/{tif.pk}/?inline=1" not in page
    assert f"/files/revision/{ai.pk}/?inline=1" in page
    shown = admin_client.get(f"/files/revision/{ai.pk}/?inline=1")
    assert shown["Content-Type"] == "application/pdf"
    assert "attachment" not in shown["Content-Disposition"]


@pytest.mark.django_db
def test_files_stored_before_are_recognized_again(admin, customer):
    from importlib import import_module

    from django.apps import apps

    from trammel.core.models import BackgroundTask

    rev = services.upload(
        SimpleUploadedFile("Shelf tags.xlsx", COMMON_FORMATS[0][1]),
        name="Shelf tags.xlsx",
        attach_to=customer,
        user=admin,
    )
    ai = services.upload(
        SimpleUploadedFile("logo.ai", _pdf()), name="logo.ai", attach_to=customer, user=admin
    )
    # As they were stored before 0.12.5.
    Blob.objects.filter(pk=rev.blob.pk).update(kind="archive", mime="application/zip")
    Blob.objects.filter(pk=ai.blob.pk).update(kind="pdf", thumb_state="ready")
    plain = Blob.objects.get(pk=ai.blob.pk)
    BackgroundTask.objects.all().delete()

    import_module("trammel.files.migrations.0010_resniff").resniff(apps, None)
    rev.blob.refresh_from_db()
    plain.refresh_from_db()
    assert rev.blob.kind == "spreadsheet"
    assert rev.blob.mime.endswith("spreadsheetml.sheet")
    assert rev.blob.thumb_state == "none"
    # Its preview was made as a PDF already: it isn't made again.
    assert (plain.kind, plain.thumb_state) == ("illustrator", "ready")
    assert not BackgroundTask.objects.exists()


def test_gps_is_stripped_without_reencoding():
    original = jpeg_with_gps()
    stripped = sniff.strip_jpeg_gps(original)
    with Image.open(io.BytesIO(stripped)) as img:
        exif = img.getexif()
        assert 0x8825 not in exif and exif[0x010F] == "TestCam"
    # The image data after the start-of-scan marker is byte-identical.
    assert original[original.index(b"\xff\xda") :] == stripped[stripped.index(b"\xff\xda") :]
    plain = sniff.strip_jpeg_gps(stripped)
    assert plain is stripped


@pytest.mark.django_db
def test_upload_dedupes_and_versions(admin, customer):
    data = b"%PDF-1.4 fake drawing"
    rev1 = services.upload(
        SimpleUploadedFile("a.pdf", data), name="a.pdf", attach_to=customer, user=admin
    )
    services.upload(SimpleUploadedFile("copy.pdf", data), name="copy.pdf", user=admin)
    assert Blob.objects.count() == 1  # same bytes, stored once
    rev2 = services.upload(
        SimpleUploadedFile("a-v2.pdf", b"%PDF-1.4 revised"),
        name="a-v2.pdf",
        document=rev1.document,
        user=admin,
    )
    doc = Document.objects.get(pk=rev1.document.pk)
    assert rev2.number == 2 and doc.current == rev2
    assert list(services.attachments_for(customer).values_list("document", flat=True)) == [doc.pk]


@pytest.mark.django_db
def test_a_new_revision_s_preview_has_its_own_address(admin_client, admin, customer):
    """Browsers keep a preview for an hour, and its address is the document's:
    the file's content is named in it, so a new revision's isn't the old one."""

    def picture(colour):
        buf = io.BytesIO()
        Image.new("RGB", (8, 6), colour).save(buf, "PNG")
        return buf.getvalue()

    rev1 = services.upload(
        SimpleUploadedFile("tags.png", picture("blue")),
        name="tags.png",
        attach_to=customer,
        user=admin,
    )
    tasks.run_pending()
    page = admin_client.get(f"{customer.get_absolute_url()}?tab=files").content.decode()
    thumb = f"/files/{rev1.document.pk}/thumbnail/"
    assert f"{thumb}?v={rev1.blob.sha256[:16]}" in page
    rev2 = services.upload(
        SimpleUploadedFile("tags.png", picture("red")),
        name="tags.png",
        document=rev1.document,
        user=admin,
    )
    # While it's being made, the placeholder waits for the new one's address.
    page = admin_client.get(f"{customer.get_absolute_url()}?tab=files").content.decode()
    assert f'data-preview-src="{thumb}?v={rev2.blob.sha256[:16]}"' in page
    assert rev1.blob.sha256[:16] not in page


@pytest.mark.django_db
def test_gps_stripped_on_upload_and_thumbnail_generated(
    admin, customer, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        rev = services.upload(
            SimpleUploadedFile("p.jpg", jpeg_with_gps()),
            name="p.jpg",
            attach_to=customer,
            user=admin,
        )
    stored = services.blob_path(rev.blob).read_bytes()
    with Image.open(io.BytesIO(stored)) as img:
        assert 0x8825 not in img.getexif()
    tasks.run_pending()
    rev.blob.refresh_from_db()
    assert rev.blob.thumb_state == "ready"
    assert (services.media_root() / rev.blob.thumbnail).exists()


@pytest.mark.django_db
@override_settings(MAX_UPLOAD_MB=0)
def test_size_limit(admin, customer):
    from django.core.exceptions import ValidationError

    with pytest.raises(ValidationError):
        services.upload(SimpleUploadedFile("big.bin", b"x"), name="big.bin", user=admin)


@pytest.mark.django_db
def test_detach_keeps_the_file(admin_client, admin, customer):
    rev = services.upload(
        SimpleUploadedFile("n.txt", b"notes"), name="n.txt", attach_to=customer, user=admin
    )
    link = Attachment.objects.get()
    admin_client.post(f"/files/link/{link.pk}/detach/")
    assert not Attachment.objects.exists()
    assert Document.objects.filter(pk=rev.document.pk).exists()


@pytest.mark.django_db
def test_views_upload_and_download(admin_client, customer):
    response = admin_client.post(
        f"/files/attach/customers.customer/{customer.pk}/",
        {"file": SimpleUploadedFile("drawing.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>')},
    )
    assert response.status_code == 302
    rev = Document.objects.get().current
    download = admin_client.get(f"/files/revision/{rev.pk}/?inline=1")
    assert download["Content-Type"] == "image/svg+xml"
    assert "sandbox" in download["Content-Security-Policy"]
    assert download["X-Content-Type-Options"] == "nosniff"
    assert (
        "drawing.svg" in admin_client.get(f"/customers/{customer.pk}/?tab=files").content.decode()
    )


@pytest.mark.django_db
def test_files_need_permission(client, setup_done, customer, admin):
    rev = services.upload(
        SimpleUploadedFile("n.txt", b"secret"), name="n.txt", attach_to=customer, user=admin
    )
    nobody = make_user("nobody@example.com", "customers.view")
    client.force_login(nobody)
    assert client.get(f"/files/revision/{rev.pk}/").status_code == 403
    response = client.post(
        f"/files/attach/customers.customer/{customer.pk}/",
        {"file": SimpleUploadedFile("x.txt", b"x")},
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_cannot_attach_to_unregistered_models(admin_client, admin):
    response = admin_client.post(
        f"/files/attach/accounts.user/{admin.pk}/", {"file": SimpleUploadedFile("x.txt", b"x")}
    )
    assert response.status_code == 404


@pytest.mark.django_db
def test_the_files_tab_counts_its_files(admin_client, admin, customer):
    from trammel.jobs import services as jobs
    from trammel.jobs.models import Job

    job = jobs.create_job(Job(title="Sign", customer=customer))
    page = admin_client.get(f"/jobs/{job.pk}/").content.decode()
    assert '?tab=files">Files</a>' in page  # none yet: no count
    for name in ("a.pdf", "b.pdf"):
        services.upload(
            SimpleUploadedFile(name, f"%PDF-1.4 {name}".encode()),
            name=name,
            attach_to=job,
            user=admin,
        )
    page = admin_client.get(f"/jobs/{job.pk}/").content.decode()
    assert '?tab=files">Files <span class="tab-count">2</span>' in page
    page = admin_client.get(f"/customers/{customer.pk}/").content.decode()
    assert '?tab=files">Files</a>' in page  # the job's files are the job's
    # Without permission to see files, no count either.
    viewer = make_user("viewer@example.com", "jobs.view")
    admin_client.force_login(viewer)
    page = admin_client.get(f"/jobs/{job.pk}/").content.decode()
    assert '<span class="tab-count">2</span>' not in page
