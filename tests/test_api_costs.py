"""Costs in the API follow the same rule as the pages (SEC-03, 0.10.5): without
"See costs and margins" (core.see_costs), cost fields are null or left out, for
a signed-in browser and an API key alike."""

import json
from decimal import Decimal

import pytest
from django.test import Client

from tests.conftest import make_user
from trammel.accounts.models import ApiKey
from trammel.catalog import services as catalog
from trammel.catalog.models import Product
from trammel.shop.models import Material

D = Decimal


def _key_client(user, scopes):
    issued = ApiKey.issue(user, "Test", scopes)
    token = issued[1] if isinstance(issued, tuple) else issued
    return Client(HTTP_AUTHORIZATION=f"Bearer {token}")


@pytest.mark.django_db
def test_costs_hidden_without_permission(setup_done):
    catalog.save_product(Product(name="Cutting board", price=D("100"), cost_override=D("42")))
    Material.objects.create(name="Walnut", unit="board_ft", unit_cost=D("14.50"))

    reader = make_user("reader@example.com", "catalog.view", "shop.view")
    session = Client()
    session.force_login(reader)
    for client in (session, _key_client(reader, ["catalog.view", "shop.view"])):
        product = client.get("/api/v1/catalog/").json()["items"][0]
        assert product["price"] is not None
        assert product["cost"] is None and product["cost_override"] is None
        assert product["other_cost"] is None and product["cost_breakdown"] == []
        materials = client.get("/api/v1/shop/materials").json()
        rows = materials["items"] if isinstance(materials, dict) else materials
        assert rows and all(m["unit_cost"] is None for m in rows)

    costs = make_user("costs@example.com", "catalog.view", "shop.view", "core.see_costs")
    session = Client()
    session.force_login(costs)
    product = session.get("/api/v1/catalog/").json()["items"][0]
    assert D(product["cost"]) == D("42") and D(product["cost_override"]) == D("42")
    # A key gets costs only when it's given them, even from someone who has them.
    keyed = _key_client(costs, ["catalog.view"]).get("/api/v1/catalog/").json()["items"][0]
    assert keyed["cost"] is None
    keyed = _key_client(costs, ["catalog.view", "core.see_costs"])
    assert D(keyed.get("/api/v1/catalog/").json()["items"][0]["cost"]) == D("42")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("scopes", "material_cost"),
    [
        (["shop.view"], False),
        (["shop.view", "stock.view", "stock.edit"], False),
        (["shop.view", "shop.manage_materials"], True),  # it can set them
        (["shop.view", "stock.view", "stock.edit", "stock.manage"], True),
        (["shop.view", "core.see_costs"], True),
    ],
)
def test_who_sees_what_a_material_costs(setup_done, scopes, material_cost):
    """0.12.0: managing materials or stock shows what materials cost, without
    every other cost and margin."""
    Material.objects.create(name="Brass strip", unit="in", unit_cost=D("0.3277"))
    catalog.save_product(Product(name="Sign", price=D("80"), cost_override=D("30")))
    scopes = [*scopes, "catalog.view"]
    client = _key_client(make_user("who@example.com", *scopes), scopes)
    listed = client.get("/api/v1/shop/materials").json()
    (row,) = listed["items"] if isinstance(listed, dict) else listed
    assert (row["unit_cost"] is not None) == material_cost
    # A product's cost is still for costs and margins only.
    product = client.get("/api/v1/catalog/").json()["items"][0]
    assert (product["cost"] is not None) == ("core.see_costs" in scopes)


@pytest.mark.django_db
def test_an_update_that_cant_see_the_cost_keeps_it(setup_done):
    """0.12.0: a key without core.see_costs reads a material's cost as null. Sent
    back as null, or left out, it's kept, not zeroed."""
    from trammel.shop.models import Vendor

    crosscut = Vendor.objects.create(name="Crosscut Hardwoods")
    walnut = Material.objects.create(
        name="Walnut", unit="board_ft", unit_cost=D("14.50"), vendor=crosscut
    )
    editor = make_user("editor@example.com", "shop.view", "shop.manage_materials")
    client = _key_client(editor, ["shop.view", "shop.manage_materials"])
    url = f"/api/v1/shop/materials/{walnut.pk}"
    listed = client.get("/api/v1/shop/materials").json()
    body = next(m for m in (listed["items"] if isinstance(listed, dict) else listed))
    # Managing materials, it sees the cost now (0.12.0); a client that sends
    # null anyway (or reads it without costs) keeps it.
    body.update(notes="Kiln dried", unit_cost=None)
    response = client.put(url, json.dumps(body), content_type="application/json")
    assert response.status_code == 200, response.content
    walnut.refresh_from_db()
    # What's read sent back: its cost and its vendor (listed as `vendor`) kept.
    assert walnut.unit_cost == D("14.50") and walnut.notes == "Kiln dried"
    assert walnut.vendor == crosscut
    response = client.put(
        url, json.dumps({"name": "Walnut", "unit": "board_ft"}), content_type="application/json"
    )
    assert response.status_code == 200, response.content
    walnut.refresh_from_db()
    assert walnut.unit_cost == D("14.50") and walnut.vendor == crosscut
    # Given, it's set; and a new material without one costs 0.
    client.put(
        url,
        json.dumps({"name": "Walnut", "unit": "board_ft", "unit_cost": "15"}),
        content_type="application/json",
    )
    walnut.refresh_from_db()
    assert walnut.unit_cost == D("15")
    response = client.post(
        "/api/v1/shop/materials", json.dumps({"name": "Maple"}), content_type="application/json"
    )
    assert response.status_code == 201, response.content
    assert Material.objects.get(name="Maple").unit_cost == D("0")


@pytest.mark.django_db
def test_quote_breakdowns_drop_costs_without_permission(setup_done, customer):
    from trammel.jobs import services as jobs
    from trammel.jobs.models import Job
    from trammel.quotes import services as quotes
    from trammel.quotes.models import QuoteLine

    job = jobs.create_job(Job(title="Sign", customer=customer))
    rev = quotes.create_quote(job)
    QuoteLine.objects.create(
        revision=rev,
        position=1,
        kind="estimate",
        description="Engraved sign",
        quantity=D("1"),
        unit_price=D("180"),
        line_total=D("180"),
        estimator="laser",
        breakdown=[{"label": "Machine", "detail": "35 min", "cost": "22.10", "price": "40.00"}],
    )
    reader = make_user("quotes@example.com", "quotes.view", "jobs.view")
    client = Client()
    client.force_login(reader)
    line = client.get(f"/api/v1/quotes/{rev.pk}").json()["lines"][0]
    assert line["breakdown"] == [{"label": "Machine", "detail": "35 min", "price": "40.00"}]
    assert "22.10" not in json.dumps(line)
