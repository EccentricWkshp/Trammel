"""LightBurn projects drawn page by page (0.12.5, FR-DOC-4): projects stored
before now are read again, so one with several pages shows them all."""

from django.db import migrations


def queue(apps, schema_editor):
    Blob = apps.get_model("files", "Blob")
    BackgroundTask = apps.get_model("core", "BackgroundTask")
    ids = list(Blob.objects.filter(kind="lightburn").values_list("pk", flat=True))
    Blob.objects.filter(pk__in=ids).update(thumb_state="pending")
    BackgroundTask.objects.bulk_create(
        BackgroundTask(name="files.thumbnail", payload={"blob": str(pk)}) for pk in ids
    )


class Migration(migrations.Migration):
    dependencies = [
        ("files", "0008_drawing_measure"),
        ("core", "0017_rush_fee"),
    ]

    operations = [migrations.RunPython(queue, migrations.RunPython.noop)]
