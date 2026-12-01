"""An API key's name and permissions change in place (0.11.5): whatever uses the
key keeps its token, and the change applies to its next request."""

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.utils import timezone

from tests.conftest import make_user
from trammel.accounts.models import ApiKey
from trammel.core import access
from trammel.core.models import AuditEvent

PERMS = ("customers.view", "customers.create", "accounts.api_keys")


@pytest.fixture
def owner(setup_done):
    return make_user("keys@example.com", *PERMS)


@pytest.fixture
def owner_client(owner):
    client = Client()
    client.force_login(owner)
    return client


@pytest.mark.django_db
def test_changing_a_keys_scope_keeps_its_token(owner):
    key, token = ApiKey.issue(owner, "printer", ["customers.view"])
    key.change("Label printer", ["customers.view", "customers.create"])
    actor = ApiKey.authenticate(token).actor()
    assert actor.label.endswith("(API key “Label printer”)")
    assert access.has_perm(actor, "customers.create")
    key.change("Label printer", [])
    assert not access.has_perm(ApiKey.authenticate(token).actor(), "customers.view")


@pytest.mark.django_db
def test_a_key_cant_be_given_more_than_its_owner_or_changed_once_revoked(owner):
    key, _ = ApiKey.issue(owner, "printer", ["customers.view"])
    with pytest.raises(ValidationError):
        key.change("printer", ["customers.delete"])
    key.refresh_from_db()
    assert key.scopes == ["customers.view"]
    key.revoked_at = timezone.now()
    key.save()
    with pytest.raises(ValidationError):
        key.change("printer", ["customers.create"])


@pytest.mark.django_db
def test_the_edit_page_saves_and_audits(owner, owner_client):
    key, token = ApiKey.issue(owner, "printer", ["customers.view"])
    profile = owner_client.get("/accounts/profile/").content.decode()
    assert f"/accounts/profile/api-keys/{key.pk}/edit/" in profile

    page = owner_client.get(f"/accounts/profile/api-keys/{key.pk}/edit/").content.decode()
    assert "Edit API key" in page and 'value="printer"' in page
    assert "expires_in_days" not in page  # its expiry stays as issued
    response = owner_client.post(
        f"/accounts/profile/api-keys/{key.pk}/edit/",
        {"name": "Label printer", "scopes": ["customers.view", "customers.create"]},
    )
    assert response.status_code == 302
    key.refresh_from_db()
    assert key.name == "Label printer"
    assert key.scopes == ["customers.create", "customers.view"]
    assert ApiKey.authenticate(token) == key
    event = AuditEvent.objects.get(action="api_key.update")
    assert event.before["scopes"] == ["customers.view"]
    assert event.after["scopes"] == ["customers.create", "customers.view"]

    # A permission it isn't offered is refused, and nothing changes.
    response = owner_client.post(
        f"/accounts/profile/api-keys/{key.pk}/edit/",
        {"name": "Label printer", "scopes": ["customers.delete"]},
    )
    assert response.status_code == 200
    key.refresh_from_db()
    assert key.scopes == ["customers.create", "customers.view"]


@pytest.mark.django_db
def test_permissions_since_lost_are_shown_and_dropped(owner, owner_client):
    key, _ = ApiKey.issue(owner, "printer", ["customers.view", "customers.create"])
    owner.roles.update(permissions=["customers.view", "accounts.api_keys"])
    page = owner_client.get(f"/accounts/profile/api-keys/{key.pk}/edit/").content.decode()
    assert "permissions you no longer hold" in page
    owner_client.post(
        f"/accounts/profile/api-keys/{key.pk}/edit/",
        {"name": "printer", "scopes": ["customers.view"]},
    )
    key.refresh_from_db()
    assert key.scopes == ["customers.view"]


@pytest.mark.django_db
def test_only_the_owner_edits_a_key_and_not_once_revoked(owner, admin_client, owner_client):
    key, _ = ApiKey.issue(owner, "printer", ["customers.view"])
    assert admin_client.get(f"/accounts/profile/api-keys/{key.pk}/edit/").status_code == 404
    key.revoked_at = timezone.now()
    key.save()
    assert owner_client.get(f"/accounts/profile/api-keys/{key.pk}/edit/").status_code == 404
