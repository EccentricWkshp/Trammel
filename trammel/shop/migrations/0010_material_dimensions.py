"""Every material's size (0.11.4): thickness, width and length as numbers. The
sheet size becomes the width and length, and the thickness, free text before, a
number with its own unit: "1/8 in" is 0.125 in, "3 mm" 3 mm, and a bare number
("4/4", "0.1875") is in the sheet size's unit, else the shop's. A thickness that
isn't a measurement ("11 ga") moves to the notes."""

from django.db import migrations, models

from trammel.core import units

#: Units a bare thickness can be taken to be in.
THICKNESS_UNITS = {"in", "mm"}


def size_from_text(material, default_unit: str) -> list[str]:
    """Set `material`'s thickness from its old text. Returns the fields changed."""
    text = (material.thickness_text or "").strip()
    if not text:
        return []
    try:
        value, said = units.parse_length(text)
    except ValueError:
        note = f"Thickness: {text}"
        material.notes = f"{material.notes.rstrip()}\n\n{note}" if material.notes else note
        return ["notes"]
    if not said:
        unit = material.dimension_unit
        said = unit if unit in THICKNESS_UNITS else default_unit
    material.thickness = value
    material.thickness_unit = said
    return ["thickness", "thickness_unit"]


def forward(apps, schema_editor):
    Material = apps.get_model("shop", "Material")
    BusinessProfile = apps.get_model("core", "BusinessProfile")
    business = BusinessProfile.objects.first()
    default = "mm" if business and business.unit_system == "metric" else "in"
    for material in Material.objects.exclude(thickness_text=""):
        changed = size_from_text(material, default)
        if changed:
            material.save(update_fields=changed)


def backward(apps, schema_editor):
    Material = apps.get_model("shop", "Material")
    for material in Material.objects.exclude(thickness=None):
        value = format(material.thickness.normalize(), "f")
        material.thickness_text = f"{value} {material.thickness_unit}".strip()[:32]
        material.save(update_fields=["thickness_text"])


LENGTH_UNITS = [
    ("mm", "mm"),
    ("cm", "cm"),
    ("m", "m"),
    ("in", "in"),
    ("ft", "ft"),
    ("yd", "yd"),
]
SIZE = {"blank": True, "decimal_places": 6, "max_digits": 12, "null": True}


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0017_rush_fee"),
        ("shop", "0009_default_units"),
    ]

    operations = [
        migrations.RenameField("material", "sheet_width", "width"),
        migrations.RenameField("material", "sheet_length", "length"),
        migrations.RenameField("material", "sheet_dimension_unit", "dimension_unit"),
        migrations.AlterField("material", "width", models.DecimalField(**SIZE)),
        migrations.AlterField("material", "length", models.DecimalField(**SIZE)),
        migrations.AlterField(
            model_name="material",
            name="dimension_unit",
            field=models.CharField(
                blank=True,
                choices=LENGTH_UNITS,
                max_length=12,
                verbose_name="width and length in",
            ),
        ),
        migrations.RenameField("material", "thickness", "thickness_text"),
        migrations.AddField("material", "thickness", models.DecimalField(**SIZE)),
        migrations.AddField(
            model_name="material",
            name="thickness_unit",
            field=models.CharField(blank=True, choices=LENGTH_UNITS, max_length=12),
        ),
        # The old text is dropped in 0011: Postgres won't alter a table in the
        # transaction that just updated it.
        migrations.RunPython(forward, backward),
    ]
