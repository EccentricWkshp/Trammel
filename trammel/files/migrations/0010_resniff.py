"""Common file formats recognized (0.12.5, FR-DOC-5): files stored before now as
an archive, other or text (a Word or Excel file, a video, an EPS), or as a PDF
that is an Illustrator file, are looked at again. One that gets a preview now
has it made."""

from pathlib import Path

from django.conf import settings
from django.db import migrations

from trammel.files import previews, sniff

AGAIN = ("archive", "other", "text", "pdf")


def resniff(apps, schema_editor):
    Blob = apps.get_model("files", "Blob")
    DocumentRevision = apps.get_model("files", "DocumentRevision")
    BackgroundTask = apps.get_model("core", "BackgroundTask")
    queue = []
    for blob in Blob.objects.filter(kind__in=AGAIN).iterator():
        path = Path(settings.MEDIA_ROOT) / blob.path
        if not path.is_file():
            continue
        name = (
            DocumentRevision.objects.filter(blob=blob)
            .order_by("pk")
            .values_list("original_name", flat=True)
            .first()
            or ""
        )
        with path.open("rb") as fh:
            head = fh.read(64 * 1024)
        found = sniff.detect(head, name, blob.size, path=path)
        if (found.kind, found.mime) == (blob.kind, blob.mime):
            continue
        blob.kind, blob.mime = found.kind, found.mime
        fields = ["kind", "mime"]
        if found.kind in previews.KINDS and blob.thumb_state == "none":
            blob.thumb_state = "pending"
            fields.append("thumb_state")
            queue.append(blob.pk)
        blob.save(update_fields=fields)
    BackgroundTask.objects.bulk_create(
        BackgroundTask(name="files.thumbnail", payload={"blob": str(pk)}) for pk in queue
    )


class Migration(migrations.Migration):
    dependencies = [
        ("files", "0009_lightburn_pages"),
        ("core", "0017_rush_fee"),
    ]

    operations = [migrations.RunPython(resniff, migrations.RunPython.noop)]
