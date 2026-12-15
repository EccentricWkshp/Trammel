"""Rough estimates turned into a quote that was then deleted are open again
(0.13.2): before, they stayed Quoted, showing the deleted quote."""

from django.db import migrations


def unquote(apps, schema_editor):
    RoughEstimate = apps.get_model("quotes", "RoughEstimate")
    RoughEstimate.objects.filter(state="quoted", quote__deleted_at__isnull=False).update(
        state="open", quote=None
    )


class Migration(migrations.Migration):
    dependencies = [
        ("quotes", "0023_quoteline_attention"),
    ]

    operations = [
        migrations.RunPython(unquote, migrations.RunPython.noop),
    ]
