"""The thickness as text, read into a number by 0010 (0.11.4)."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("shop", "0010_material_dimensions"),
    ]

    operations = [
        migrations.RemoveField("material", "thickness_text"),
    ]
