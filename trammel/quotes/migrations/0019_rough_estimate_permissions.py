"""Rough estimates (0.12.0): roles that create quotes can make rough estimates, and
roles that view quotes can view them. API keys keep the scope they were given."""

from django.db import migrations

GRANTS = (
    ("quotes.create", ["quotes.rough_estimates", "quotes.view_rough_estimates"]),
    ("quotes.view", ["quotes.view_rough_estimates"]),
)
NEW = ["quotes.rough_estimates", "quotes.view_rough_estimates"]


def forward(apps, schema_editor):
    Role = apps.get_model("accounts.Role")
    for held, grants in GRANTS:
        for role in Role.objects.filter(permissions__contains=[held]):
            role.permissions = sorted(set(role.permissions) | set(grants))
            role.save(update_fields=["permissions"])


def backward(apps, schema_editor):
    Role = apps.get_model("accounts.Role")
    for role in Role.objects.filter(permissions__overlap=NEW):
        role.permissions = sorted(set(role.permissions) - set(NEW))
        role.save(update_fields=["permissions"])


class Migration(migrations.Migration):
    dependencies = [
        ("quotes", "0018_rough_estimates"),
        ("accounts", "0006_rate_help"),
    ]

    operations = [migrations.RunPython(forward, backward)]
