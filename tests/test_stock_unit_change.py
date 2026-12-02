"""Counting a material in another unit (FR-STK-4, 0.11.4): brass bar bought by the
pack of five 36 in sticks and used by the inch.

A material's stock unit can't simply be edited once anything is counted in it
(that read 5 sticks as 5 in); Change stock unit converts everything instead,
and history from before reads in the unit of its day."""

import datetime as dt
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.utils import timezone

from tests.conftest import make_user
from trammel.customers.models import Customer
from trammel.jobs import services as jobs
from trammel.jobs.models import Job
from trammel.purchasing import services as purchasing
from trammel.purchasing.models import POLine
from trammel.shop.forms import MaterialForm
from trammel.shop.models import Material, MaterialUnit, Vendor
from trammel.shop.stock_unit import change_stock_unit, suggested
from trammel.stock import services as stock
from trammel.stock.models import Location, StockUnitChange
from trammel.workorders import services as wos
from trammel.workorders.models import PlannedMaterial

D = Decimal


@pytest.fixture
def shelf(setup_done):
    return stock.save_location(Location(name="Shop"))


@pytest.fixture
def vendor(setup_done):
    return Vendor.objects.create(name="K&S")


@pytest.fixture
def strip(shelf, vendor):
    """As entered on the test instance: counted each (a stick), 5 on hand."""
    m = Material.objects.create(
        name='Brass Strip: 0.032" x 1" x 36"',
        thickness=D("0.032"),
        thickness_unit="in",
        category="metal",
        unit="each",
        unit_cost=D("12.60"),
        vendor=vendor,
    )
    stock.set_tracking(
        m, tracked=True, min_quantity=D("2"), reorder_quantity=D("5"), default_location=shelf
    )
    stock.receive(m, quantity=D("5"), unit_cost=D("12.60"), opening=True)
    return m


@pytest.fixture
def wo(admin):
    job = jobs.create_job(Job(title="Lamp", customer=Customer.internal()))
    jobs.transition(job, "approved", actor=admin)
    return wos.create(job, title="Make it")


def _form_data(material, **changes):
    data = {}
    for name in MaterialForm.Meta.fields:
        value = getattr(material, name if name != "vendor" else "vendor_id", "")
        data[name] = "" if value is None else value
    data.update(changes)
    return data


# -- the bug: a plain edit misread what was counted --------------------------


@pytest.mark.django_db
def test_editing_the_unit_is_refused_once_stock_is_counted_in_it(strip):
    form = MaterialForm(_form_data(strip, unit="in"), instance=strip)
    # The field is locked, so a posted unit is ignored rather than misread.
    assert form.fields["unit"].disabled
    assert form.is_valid(), form.errors
    form.save()
    strip.refresh_from_db()
    assert strip.unit == "each"
    assert stock.on_hand(stock.item_for(strip)) == D("5")
    # And the model refuses it from anywhere else.
    strip.unit = "in"
    with pytest.raises(ValidationError, match="stock and its history counted in it"):
        strip.full_clean()


@pytest.mark.django_db
def test_a_material_with_nothing_counted_in_it_can_simply_change_unit(setup_done):
    m = Material.objects.create(name="Brass rod", unit="each")
    form = MaterialForm(_form_data(m, unit="in"), instance=m)
    assert not form.fields["unit"].disabled
    assert form.is_valid(), form.errors
    form.save()
    m.refresh_from_db()
    assert m.unit == "in"


@pytest.mark.django_db
def test_conversions_lock_the_unit_too(setup_done):
    m = Material.objects.create(name="Screws", unit="each")
    MaterialUnit.objects.create(material=m, unit="box", quantity=D("1"), stock_quantity=D("100"))
    m.unit = "box"
    with pytest.raises(ValidationError, match="its conversions"):
        m.full_clean()


# -- Change stock unit ----------------------------------------------------------


@pytest.mark.django_db
def test_change_to_inches_converts_stock_cost_and_restock_levels(strip, admin):
    assert suggested(strip, "in") is None  # nothing says how long a stick is yet
    with pytest.raises(ValidationError, match="Say how much in one each"):
        change_stock_unit(strip, "in")
    change = change_stock_unit(strip, "in", old_quantity="1", new_quantity="36", user=admin)
    assert change.label == "1 each = 36 in"
    strip.refresh_from_db()
    item = stock.item_for(strip)
    assert strip.unit == "in" and strip.unit_cost == D("0.3500")  # 12.60 / 36
    [lot] = item.lots.all()
    assert lot.qty_on_hand == D("180") and lot.value_on_hand == D("63.00")
    assert lot.unit_cost == D("0.3500")
    assert (item.min_quantity, item.reorder_quantity) == (D("72"), D("180"))
    # The old unit still converts, so sticks can be counted and used.
    assert [str(c) for c in strip.conversions.all()] == ["1 each = 36 in"]
    assert strip.convert(D("2"), "each", "in") == D("72")
    # The ledger still adds up, with one line saying what happened.
    assert stock.check_ledger() == []
    move = item.moves.get(reason="unit")
    assert (move.quantity, move.value) == (D("175"), D("0"))
    assert (move.entered_quantity, move.entered_unit) == (D("5"), "each")
    record = StockUnitChange.objects.get(item=item)
    assert str(record) == "1 each = 36 in" and record.user == admin


@pytest.mark.django_db
def test_history_reads_in_the_unit_of_its_day(strip, admin_client):
    change_stock_unit(strip, "in", old_quantity=1, new_quantity=36)
    opening, unit = stock.with_units(stock.item_for(strip).moves.order_by("created_at"))
    assert (opening.quantity, opening.stock_unit) == (D("5"), "each")
    assert unit.unit_change and (unit.unit_from, unit.unit_to) == ("5 each", "180 in")
    page = admin_client.get("/stock/moves/").content.decode()
    assert "5 each → 180 in" in page and "5 each" in page
    tab = admin_client.get(f"/shop/materials/{strip.pk}/?tab=stock").content.decode()
    assert "5 each → 180 in" in tab
    rows = admin_client.get("/stock/moves/?format=csv").getvalue().decode().splitlines()
    assert any(",Opening balance,5.0000,each," in r for r in rows)


@pytest.mark.django_db
def test_valuation_before_the_change_is_shown_in_todays_unit(strip):
    # The shop's today, not the computer's: they differ in the evening, west of UTC.
    yesterday = timezone.localdate() - dt.timedelta(days=1)
    change_stock_unit(strip, "in", old_quantity=1, new_quantity=36)
    [row] = stock.valuation(timezone.localdate())[0]
    assert row["quantity"] == D("180") and row["key"][1] == "in"
    assert stock.valuation(yesterday)[0] == []  # nothing was on hand yet


@pytest.mark.django_db
def test_a_draw_from_before_returns_in_the_new_unit_at_its_cost(strip, wo):
    wos.record_material(wo, material=strip, quantity=D("2"), unit="each")
    change_stock_unit(strip, "in", old_quantity=1, new_quantity=36)
    strip.refresh_from_db()
    [(move, q_left, v_left)] = stock.returnable(wo, stock.item_for(strip))
    assert (q_left, v_left) == (D("72"), D("25.20"))
    [usage] = stock.return_to_stock(wo, strip, quantity=D("36"), unit="in")
    assert usage.total_cost == D("-12.60")
    assert stock.on_hand(stock.item_for(strip)) == D("144")  # 3 sticks + the 1 back
    assert stock.check_ledger() == []


@pytest.mark.django_db
def test_conversions_are_said_in_the_new_unit(setup_done, shelf):
    m = Material.objects.create(name="Brass rod", unit="each", unit_cost=D("9"))
    MaterialUnit.objects.create(material=m, unit="pack", quantity=D("1"), stock_quantity=D("5"))
    MaterialUnit.objects.create(material=m, unit="ft", quantity=D("3"), stock_quantity=D("1"))
    # A conversion already says how long one is: 3 ft = 1 each, so 1 each = 36 in.
    assert suggested(m, "in") == (D("1"), D("36"))
    change_stock_unit(m, "in")
    m.refresh_from_db()
    shown = sorted(str(c) for c in m.conversions.all())
    # The foot conversion goes (feet convert to inches by themselves).
    assert shown == ["1 each = 36 in", "1 pack = 180 in"]
    assert m.unit_cost == D("0.2500")


@pytest.mark.django_db
def test_back_to_sticks_keeps_odd_lengths_exact(strip):
    change_stock_unit(strip, "in", old_quantity=1, new_quantity=36)
    strip.refresh_from_db()
    MaterialUnit.objects.create(
        material=strip, unit="pack", quantity=D("1"), stock_quantity=D("180")
    )
    strip.refresh_from_db()
    wo_less = stock.item_for(strip)
    lot = wo_less.lots.get()
    stock.cut_remnant(lot, length=D("4"), unit="in")  # a 4 in piece: 0.1111 stick
    change_stock_unit(strip, "stick", old_quantity=36, new_quantity=1)
    strip.refresh_from_db()
    assert strip.unit == "stick"
    # Each conversion said in sticks; inches get one of their own, said exactly.
    assert sorted(str(c) for c in strip.conversions.all()) == [
        "1 each = 1 stick",
        "1 pack = 5 stick",
        "36 in = 1 stick",
    ]
    remnant = wo_less.lots.get(length__isnull=False)
    assert remnant.qty_on_hand == D("0.1111")
    assert stock.check_ledger() == []


@pytest.mark.django_db
def test_units_of_one_dimension_need_no_numbers(setup_done):
    m = Material.objects.create(name="Copper pipe", unit="ft", unit_cost=D("3.00"))
    stock.set_tracking(m, tracked=True, min_quantity=D("10"))
    change = change_stock_unit(m, "in", old_quantity=1, new_quantity=999)  # ignored
    assert change.label == "1 ft = 12 in"
    m.refresh_from_db()
    assert m.unit_cost == D("0.2500") and list(m.conversions.all()) == []
    assert stock.item_for(m).min_quantity == D("120")


@pytest.mark.django_db
def test_planned_materials_and_estimates_keep_their_amount(strip, wo, customer):
    from trammel.quotes import services as quotes
    from trammel.quotes.models import QuoteLine

    planned = PlannedMaterial.objects.create(
        work_order=wo, material=strip, description="Strip", quantity=D("2")
    )
    job = jobs.create_job(Job(title="Sign", customer=customer))
    line = QuoteLine.objects.create(
        revision=quotes.create_quote(job),
        position=1,
        kind="estimate",
        description="Brass trim",
        quantity=D("1"),
        unit_price=D("50"),
        line_total=D("50"),
        estimator="generic",
        material=strip,
        inputs={"material": str(strip.pk), "material_quantity": "2", "material_unit": ""},
    )
    change_stock_unit(strip, "in", old_quantity=1, new_quantity=36)
    planned.refresh_from_db()
    line.refresh_from_db()
    assert planned.unit == "each" and line.inputs["material_unit"] == "each"


@pytest.mark.django_db
def test_undoing_a_receipt_after_a_change(vendor, strip, admin):
    po = purchasing.create_order(vendor)
    purchasing.save_line(
        POLine(
            order=po,
            material=strip,
            description="Strip",
            quantity=D("5"),
            unit="each",
            unit_price=D("14.40"),
        )
    )
    purchasing.place(po, actor=admin)
    receipt = purchasing.receive(po.lines.get(), quantity=D("5"), user=admin)
    change_stock_unit(strip, "in", old_quantity=1, new_quantity=36)
    purchasing.unreceive(receipt, user=admin)
    strip.refresh_from_db()
    # Back to what it cost before the receipt, per inch now: 12.60 / 36.
    assert strip.unit_cost == D("0.3500")
    assert stock.on_hand(stock.item_for(strip)) == D("180")
    assert stock.check_ledger() == []


# -- default units -----------------------------------------------------------------


@pytest.fixture
def brass(strip):
    """The strip as it should be: counted in inches, bought by the pack, used by the inch."""
    change_stock_unit(strip, "in", old_quantity=1, new_quantity=36)
    strip.refresh_from_db()
    MaterialUnit.objects.create(
        material=strip, unit="pack", quantity=D("1"), stock_quantity=D("180")
    )
    strip.purchase_unit, strip.usage_unit = "pack", "in"
    strip.full_clean()
    strip.save()
    return strip


@pytest.mark.django_db
def test_default_units_must_convert(strip):
    strip.purchase_unit = "pack"
    with pytest.raises(ValidationError, match="Add that conversion first"):
        strip.full_clean()


@pytest.mark.django_db
def test_use_starts_in_the_usage_unit(brass, wo):
    [usage] = wos.record_material(wo, material=brass, quantity=D("4"), unit="")
    assert (usage.quantity, usage.unit, usage.total_cost) == (D("4"), "in", D("1.40"))


@pytest.mark.django_db
def test_restock_orders_whole_packs_at_the_pack_price(brass, admin):
    item = stock.item_for(brass)
    stock.count(brass, location=item.default_location, counted=D("20"), expected=D("180"))
    [po], skipped = purchasing.orders_for_restock([item], user=admin)
    line = po.lines.get()
    # Reorder 180 in = exactly 1 pack, at 180 × 0.35.
    assert (line.quantity, line.unit, line.unit_price) == (D("1"), "pack", D("63.0000"))
    item.reorder_quantity = D("200")
    item.save()
    [po], _ = purchasing.orders_for_restock([item], user=admin)
    assert po.lines.get().quantity == D("2")  # 1.11 packs is 2: packs come whole
    assert purchasing.price_for(po.vendor, brass, "each") == D("12.6000")


@pytest.mark.django_db
def test_stock_tab_shows_on_hand_the_way_it_is_bought(brass, admin_client):
    tab = admin_client.get(f"/shop/materials/{brass.pk}/?tab=stock").content.decode()
    assert "180 in" in tab and "(1 pack · 5 each)" in tab


@pytest.mark.django_db
def test_removing_a_conversion_clears_the_default_that_needed_it(brass, admin_client):
    row = brass.conversions.get(unit="pack")
    admin_client.post(f"/shop/materials/{brass.pk}/conversions/{row.pk}/delete/")
    brass.refresh_from_db()
    assert brass.purchase_unit == "" and brass.usage_unit == "in"


# -- the page and the API ---------------------------------------------------------


@pytest.mark.django_db
def test_change_stock_unit_page(strip, admin_client):
    page = admin_client.get(f"/shop/materials/{strip.pk}/stock-unit/?unit=in").content.decode()
    assert "How much in is one each?" in page
    response = admin_client.post(
        f"/shop/materials/{strip.pk}/stock-unit/",
        {"unit": "in", "old_quantity": "1", "new_quantity": "36"},
    )
    assert response.status_code == 302
    strip.refresh_from_db()
    assert strip.unit == "in"


@pytest.mark.django_db
def test_changing_stock_unit_needs_stock_management_when_there_is_stock(strip, client):
    user = make_user("materials@example.com", "shop.view", "shop.manage_materials")
    client.force_login(user)
    response = client.get(f"/shop/materials/{strip.pk}/stock-unit/")
    assert response.status_code == 403


def _key(user):
    from trammel.accounts.models import ApiKey
    from trammel.core import access

    _key, raw = ApiKey.issue(user, "Test", sorted(access.permissions_of(access.as_actor(user))))
    return {"HTTP_AUTHORIZATION": f"Bearer {raw}"}


@pytest.mark.django_db
def test_api_sets_conversions_default_units_and_stock_unit(strip, admin):
    client, auth = Client(), _key(admin)
    url = f"/api/v1/shop/materials/{strip.pk}"
    body = client.get("/api/v1/shop/materials", **auth).json()[0]
    assert body["conversions"] == [] and body["purchase_unit"] == ""
    # A plain unit change is refused, pointing at the endpoint that converts.
    sent = {k: body[k] for k in ("name", "category", "thickness", "unit_cost")}
    response = client.put(url, {**sent, "unit": "in"}, content_type="application/json", **auth)
    assert response.status_code == 422 and "Change stock unit" in response.content.decode()
    response = client.post(
        f"{url}/stock-unit",
        {"unit": "in", "old_quantity": 1, "new_quantity": 36},
        content_type="application/json",
        **auth,
    )
    assert response.status_code == 200, response.content
    assert response.json()["unit"] == "in"
    response = client.put(
        url,
        {
            **sent,
            "unit": "in",
            "unit_cost": "0.35",
            "conversions": [
                {"unit": "stick", "quantity": "1", "stock_quantity": "36"},
                {"unit": "pack", "quantity": "1", "stock_quantity": "180"},
            ],
            "purchase_unit": "pack",
            "usage_unit": "in",
        },
        content_type="application/json",
        **auth,
    )
    assert response.status_code == 200, response.content
    body = response.json()
    assert (body["purchase_unit"], body["usage_unit"]) == ("pack", "in")
    assert sorted(c["unit"] for c in body["conversions"]) == ["pack", "stick"]
    # Left out, they're kept.
    response = client.put(
        url, {**sent, "unit": "in", "unit_cost": "0.35"}, content_type="application/json", **auth
    )
    assert response.json()["purchase_unit"] == "pack" and len(response.json()["conversions"]) == 2
    moves = client.get(f"/api/v1/stock/moves?material={strip.pk}", **auth).json()
    assert {(m["reason"], m["unit"]) for m in moves} == {("opening", "each"), ("unit", "in")}


# -- names ----------------------------------------------------------------------------


@pytest.mark.django_db
def test_thickness_isnt_repeated_when_the_name_says_it(setup_done):
    half = {"thickness": D("0.5"), "thickness_unit": "in"}
    strip = Material(name='Brass Strip: 0.032" x 1" x 36"', thickness=D("0.032"))
    strip.thickness_unit = "in"
    assert str(strip) == 'Brass Strip: 0.032" x 1" x 36"'
    assert str(Material(name="Birch ply", **half)) == "Birch ply 1/2 in"
    assert str(Material(name="Birch ply 1/2in", **half)) == "Birch ply 1/2in"
    # A whole number in the name isn't its thickness: 1 isn't in 1/2.
    one = Material(name='Strip 1/2" wide', thickness=D("1"), thickness_unit="in")
    assert str(one) == 'Strip 1/2" wide 1 in'
    walnut = Material(name="Walnut", category="lumber", thickness=D("1"), thickness_unit="in")
    assert str(walnut) == "Walnut 4/4" and walnut.size_label == "4/4"
    acrylic = Material(
        name="Acrylic", thickness=D("3"), thickness_unit="mm", width=D("24"), length=D("18")
    )
    acrylic.dimension_unit = "in"
    assert str(acrylic) == "Acrylic 3 mm" and acrylic.size_label == "24 × 18 in, 3 mm thick"
