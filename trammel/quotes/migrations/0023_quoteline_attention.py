from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("quotes", "0022_estimator_materials"),
    ]

    operations = [
        migrations.AddField(
            model_name="quoteline",
            name="attention",
            field=models.CharField(blank=True, max_length=300),
        ),
    ]
