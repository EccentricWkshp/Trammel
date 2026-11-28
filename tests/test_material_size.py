"""Every material's size (0.11.4): thickness, width and length as numbers, typed
as the shop writes them. Counted in sheets or each, width × length converts to an
area (sheet goods priced by area) and a length alone to a length (a 36 in stick).
The thickness keeps its own unit: 3 mm acrylic comes in 24 × 18 in sheets."""

import importlib
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError
from django.test import Client

from tests.test_stock_unit_change import _key
from trammel.core import units
from trammel.shop.forms import MaterialForm, MaterialUnitForm
from trammel.shop.models import Material, MaterialUnit
from trammel.shop.stock_unit import change_stock_unit, suggested

D = Decimal


@pytest.fixture
def strip(setup_done):
    """Bought and counted by the stick, used by the inch."""
    return Material.objects.create(
        name='Brass strip 1"',
        category="metal",
        unit="each",
        unit_cost=D("12.60"),
        thickness=D("0.032"),
        thickness_unit="in",
        width=D("1"),
        length=D("36"),
        dimension_unit="in",
    )


@pytest.mark.parametrize(
    ("value", "unit", "shown"),
    [
        ("0.125", "in", "1/8"),
        ("1.5", "in", "1-1/2"),
        ("0.1875", "in", "3/16"),
        ("0.032", "in", "0.032"),
        ("36", "in", "36"),
        ("0.5", "mm", "0.5"),
        ("3", "mm", "3"),
    ],
)
def test_inches_read_as_fractions_where_exact(value, unit, shown):
    assert units.length_label(D(value), unit) == shown


# -- a length converts a stick -------------------------------------------------------


@pytest.mark.django_db
def test_a_sticks_length_converts_it_to_inches(strip):
    assert strip.per_stock_unit("in") == D(1) / D(36)
    assert strip.convert(D("72"), "in", "each") == D("2")
    assert strip.cost_per("in").quantize(D("0.0001")) == D("0.35")
    assert "in" in strip.convertible_units() and "sq_in" in strip.convertible_units()
    assert strip.size_label == "1 × 36 in, 0.032 in thick"
    assert str(strip) == 'Brass strip 1" 0.032 in'
    # As with a sheet's area, a conversion it can already make isn't added.
    form = MaterialUnitForm(
        data={"quantity": "1", "unit": "ft", "stock_quantity": "0.5"}, material=strip
    )
    assert not form.is_valid() and "already converts" in str(form.errors)


@pytest.mark.django_db
def test_a_conversion_given_wins_and_a_size_that_disagrees_is_refused(setup_done):
    rod = Material.objects.create(name="Rod", unit="each", unit_cost=D("3"))
    MaterialUnit.objects.create(material=rod, unit="in", quantity=D("30"), stock_quantity=D("1"))
    rod.length, rod.dimension_unit = D("36"), "in"
    with pytest.raises(ValidationError) as caught:
        rod.full_clean()
    assert "doesn't match its conversion" in str(caught.value)
    # Even saved past the check, the conversion the shop gave is the one used.
    rod.save()
    rod = Material.objects.get(pk=rod.pk)
    assert rod.per_stock_unit("in") == D(1) / D(30)
    rod.length = D("30")
    rod.full_clean()  # agrees: fine


@pytest.mark.django_db
def test_counting_a_stick_in_inches_takes_its_length(strip):
    assert suggested(strip, "in") == (D(1), D(36))
    change_stock_unit(strip, "in")
    strip = Material.objects.get(pk=strip.pk)
    assert strip.unit == "in" and strip.unit_cost == D("0.35")
    assert [str(c) for c in strip.conversions.all()] == ["1 each = 36 in"]
    # Counted in sticks again, its size says how long one is.
    with pytest.raises(ValidationError) as caught:
        change_stock_unit(strip, "each", old_quantity=D("30"), new_quantity=D("1"))
    assert "Its size says 1 each = 36 in" in str(caught.value)
    change_stock_unit(strip, "each")
    strip = Material.objects.get(pk=strip.pk)
    assert strip.unit == "each" and strip.unit_cost == D("12.6")
    assert list(strip.conversions.all()) == []


@pytest.mark.django_db
def test_a_size_needs_its_unit_and_more_than_zero(setup_done):
    m = Material(name="Odd", unit="sheet", unit_cost=1, width=D("12"))
    with pytest.raises(ValidationError) as caught:
        m.full_clean()
    assert "dimension_unit" in caught.value.message_dict
    m = Material(name="Odd", unit="each", unit_cost=1, thickness=D("0"), thickness_unit="in")
    with pytest.raises(ValidationError) as caught:
        m.full_clean()
    assert "thickness" in caught.value.message_dict
    m = Material(name="Odd", unit="each", unit_cost=1, length=D("12"), dimension_unit="in")
    m.full_clean()  # a length alone is a size


# -- typed as the shop writes them ---------------------------------------------------


def _form_data(**extra):
    return {"name": "Acrylic", "category": "sheet", "unit": "sheet", "unit_cost": "24", **extra}


@pytest.mark.django_db
def test_the_form_reads_fractions_and_units(setup_done):
    form = MaterialForm(
        data=_form_data(thickness="3 mm", width="24", length="1-1/2 ft", dimension_unit="in")
    )
    assert form.is_valid(), form.errors
    acrylic = form.save()
    assert (acrylic.thickness, acrylic.thickness_unit) == (D("3"), "mm")
    assert (acrylic.width, acrylic.length, acrylic.dimension_unit) == (D("24"), D("18"), "in")
    assert acrylic.size_label == "24 × 18 in, 3 mm thick"
    # Shown again as typed: the thickness with its unit, inches as fractions.
    form = MaterialForm(instance=acrylic)
    assert form.initial["thickness"] == "3 mm" and form.initial["length"] == "18"

    # No unit chosen: the one typed is used, and a bare thickness takes it.
    form = MaterialForm(data=_form_data(name="Ply", thickness="1/8", width="24", length='12"'))
    assert form.is_valid(), form.errors
    ply = form.save()
    assert (ply.thickness, ply.thickness_unit, ply.dimension_unit) == (D("0.125"), "in", "in")
    assert MaterialForm(instance=ply).initial["thickness"] == "1/8 in"

    form = MaterialForm(data=_form_data(name="Steel", thickness="11 ga"))
    assert not form.is_valid() and "thickness" in form.errors


@pytest.mark.django_db
def test_the_pages_show_the_size(strip, admin_client):
    from trammel.core import modules

    # The price list, when there's no stock module to list materials.
    modules.set_enabled("purchasing", False)
    modules.set_enabled("stock", False)
    page = admin_client.get("/shop/materials/").content.decode()
    assert '<th scope="col">Size</th>' in page and "1 × 36 in, 0.032 in thick" in page
    modules.set_enabled("stock", True)
    modules.set_enabled("purchasing", True)
    page = admin_client.get(f"/shop/materials/{strip.pk}/").content.decode()
    assert "<dt>Size</dt>" in page and "one each" in page
    page = admin_client.get(f"/shop/materials/{strip.pk}/edit/").content.decode()
    assert 'value="0.032 in"' in page and 'value="36"' in page
    response = admin_client.post(
        f"/shop/materials/{strip.pk}/edit/",
        {
            "name": strip.name,
            "category": "metal",
            "unit": "each",
            "unit_cost": "12.60",
            "thickness": "1/32",
            "width": "1/2",
            "length": "3 ft",
            "dimension_unit": "in",
        },
    )
    assert response.status_code == 302, response.content.decode()[:2000]
    strip.refresh_from_db()
    assert (strip.thickness, strip.thickness_unit) == (D("0.03125"), "in")
    assert (strip.width, strip.length) == (D("0.5"), D("36"))


# -- the API -------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_api_takes_text_new_names_and_the_old_sheet_names(admin):
    client, auth = Client(), _key(admin)
    response = client.post(
        "/api/v1/shop/materials",
        {
            "name": "Plywood",
            "category": "sheet",
            "unit": "sheet",
            "thickness": "18 mm",
            "sheet_width": "4",
            "sheet_length": "8",
            "sheet_dimension_unit": "ft",
        },
        content_type="application/json",
        **auth,
    )
    assert response.status_code == 201, response.content
    body = response.json()
    assert (D(body["thickness"]), body["thickness_unit"]) == (D("18"), "mm")
    assert (D(body["width"]), D(body["length"]), body["dimension_unit"]) == (D(4), D(8), "ft")
    assert (D(body["sheet_width"]), body["sheet_dimension_unit"]) == (D(4), "ft")

    # A bare number on an update keeps the units it had.
    response = client.put(
        f"/api/v1/shop/materials/{body['id']}",
        {
            "name": "Plywood",
            "category": "sheet",
            "unit": "sheet",
            "thickness": 12,
            "width": 4,
            "length": 8,
        },
        content_type="application/json",
        **auth,
    )
    assert response.status_code == 200, response.content
    body = response.json()
    assert (D(body["thickness"]), body["thickness_unit"], body["dimension_unit"]) == (
        D(12),
        "mm",
        "ft",
    )
    response = client.put(
        f"/api/v1/shop/materials/{body['id']}",
        {"name": "Plywood", "category": "sheet", "unit": "sheet", "thickness": "11 ga"},
        content_type="application/json",
        **auth,
    )
    assert response.status_code == 422


# -- the migration -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "dimension_unit", "thickness", "unit", "notes"),
    [
        ("1/8 in", "", "0.125", "in", ""),
        ("3 mm", "in", "3", "mm", ""),
        ('0.032"', "in", "0.032", "in", ""),
        ("0.1875", "ft", "0.1875", "in", ""),  # a bare number: not in feet
        ("6", "mm", "6", "mm", ""),
        ("4/4", "", "1", "in", ""),
        ("11 ga", "", None, "", "Thickness: 11 ga"),
    ],
)
def test_the_migration_reads_each_thickness(text, dimension_unit, thickness, unit, notes):
    migration = importlib.import_module("trammel.shop.migrations.0010_material_dimensions")
    material = SimpleNamespace(
        thickness_text=text,
        dimension_unit=dimension_unit,
        thickness=None,
        thickness_unit="",
        notes="",
    )
    migration.size_from_text(material, "in")
    assert material.thickness == (D(thickness) if thickness else None)
    assert material.thickness_unit == unit and material.notes == notes
