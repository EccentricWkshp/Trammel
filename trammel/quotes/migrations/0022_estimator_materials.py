from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("quotes", "0021_estimators_off"),
    ]

    operations = [
        migrations.AddField(
            model_name="quotesettings",
            name="estimator_materials",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
