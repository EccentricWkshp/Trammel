"""Quote and estimate stock obligations (0.13.0): what work needs from stock, in
the schedule's order, and whether it's there."""

import datetime as dt
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError

from tests.conftest import make_user
from trammel.customers.models import Customer
from trammel.jobs import services as jobs
from trammel.jobs.models import Job, Priority
from trammel.purchasing import services as purchasing
from trammel.purchasing.models import POLine
from trammel.quotes import rough as roughs
from trammel.quotes import services as quotes
from trammel.quotes.forms import LINE_FORMS
from trammel.quotes.models import QuoteLine, RoughEstimate, RoughEstimateLine
from trammel.shop.models import Material, Vendor
from trammel.stock import obligations
from trammel.stock import services as stock
from trammel.stock.models import Location, RemnantHold, StockLot
from trammel.workorders import services as wos
from trammel.workorders.models import PlannedMaterial

D = Decimal


@pytest.fixture
def rack(setup_done):
    return stock.save_location(Location(name="Sheet rack"))


@pytest.fixture
def birch(rack):
    """Birch ply in 12 × 20 in sheets (240 in²), bought from Ocooch."""
    vendor = Vendor.objects.create(name="Ocooch")
    m = Material.objects.create(
        name="Birch ply 1/8",
        unit="sheet",
        unit_cost=D("6"),
        sheet_width=D("12"),
        sheet_length=D("20"),
        sheet_dimension_unit="in",
        vendor=vendor,
    )
    stock.set_tracking(m, tracked=True, default_location=rack)
    return m


def _job(title, priority=Priority.NORMAL, admin=None, promised=None):
    job = jobs.create_job(
        Job(title=title, customer=Customer.internal(), priority=priority, promised_date=promised)
    )
    return job


def _line(revision, material, quantity):
    form = LINE_FORMS["material"]({"material": str(material.pk), "quantity": str(quantity)})
    assert form.is_valid(), form.errors
    return quotes.save_line(form.build(revision))


def _work_order(title, material, sheets, admin, priority=Priority.NORMAL):
    job = _job(title, priority)
    revision = quotes.create_quote(job)
    _line(revision, material, sheets)
    jobs.transition(job, "approved", actor=admin)
    return wos.create(job, revision=revision)


def _draft(title, material, sheets, priority=Priority.NORMAL):
    revision = quotes.create_quote(_job(title, priority))
    _line(revision, material, sheets)
    return revision


def _standing(revision, material):
    lines = list(revision.lines.all())
    check = obligations.check_document(lines, revision=revision)
    return check.standings[str(material.pk)]


@pytest.mark.django_db
def test_work_gets_stock_in_the_schedule_s_order(birch, admin):
    stock.receive(birch, quantity=D("3"), total_cost=D("18.00"))
    first = _work_order("Tags", birch, 2, admin)
    second = _work_order("Signs", birch, 2, admin)
    one = obligations.check_work_order(first)
    two = obligations.check_work_order(second)
    [a] = [s for s in one.values() if s]
    [b] = [s for s in two.values() if s]
    assert a.state == obligations.COVERED and a.ahead == 0
    # The second has what's left after the first: 1 of the 2 sheets it needs.
    assert b.state == obligations.SHORT and b.ahead == D("2") and b.short == D("1")
    assert b.ahead_labels == [first.number]
    # A rush job goes ahead of both, and the first is then short too.
    rush = _work_order("Rush tags", birch, 2, admin, priority=Priority.RUSH)
    [r] = [s for s in obligations.check_work_order(rush).values() if s]
    assert r.state == obligations.COVERED and r.ahead == 0
    [a] = [s for s in obligations.check_work_order(first).values() if s]
    assert a.state == obligations.SHORT and a.ahead_labels == [rush.number]
    # What committed work is short of, in all: 6 needed, 3 on hand.
    [short] = obligations.shortfalls()
    assert (short.needed, short.on_hand, short.short) == (D("6"), D("3"), D("3"))
    assert short.labels == [first.number, second.number]


@pytest.mark.django_db
def test_a_quote_is_checked_after_committed_work_and_takes_nothing(birch, admin):
    stock.receive(birch, quantity=D("4"), total_cost=D("24.00"))
    first = _work_order("Tags", birch, 2, admin)
    second = _work_order("Signs", birch, 2, admin)
    quote = _draft("Coasters", birch, 1)
    s = _standing(quote, birch)
    assert s.state == obligations.SHORT and s.ahead == D("4") and s.short == D("1")
    # Quotes aren't committed: a second takes nothing from the first's count.
    other = _draft("More coasters", birch, 3)
    quotes.send(other, actor=admin)
    s = _standing(quote, birch)
    assert s.short == D("1")
    assert s.quoted == D("3") and s.quoted_labels == [f"{other.quote.number} rev 1"]
    # A rush quote goes ahead of normal work: covered, using the stock the
    # second work order would have had.
    rush = _draft("Rush coasters", birch, 1, priority=Priority.RUSH)
    s = _standing(rush, birch)
    assert s.state == obligations.COVERED and s.ahead == 0
    assert s.takes_from == [second.number]
    assert first.number not in s.takes_from
    # So is a quote with a rush fee line: it becomes a rush job when approved.
    assert obligations.check_document(list(quote.lines.all()), revision=quote, rush=True)


@pytest.mark.django_db
def test_what_s_on_order_covers_it_once_it_arrives(birch, admin):
    stock.receive(birch, quantity=D("1"), total_cost=D("6.00"))
    po = purchasing.create_order(birch.vendor, expected_on=dt.date(2026, 12, 20))
    purchasing.save_line(
        POLine(
            order=po,
            material=birch,
            description="Birch",
            quantity=D("2"),
            unit="sheet",
            unit_price=D("6"),
        )
    )
    purchasing.place(po, actor=admin)
    s = _standing(_draft("Tags", birch, 3), birch)
    assert s.state == obligations.ARRIVING
    assert (s.on_order, s.expected) == (D("2"), dt.date(2026, 12, 20))
    s = _standing(_draft("Signs", birch, 4), birch)
    assert s.state == obligations.SHORT and s.short == D("1")


@pytest.mark.django_db
def test_an_approved_quote_is_committed_until_it_s_on_a_work_order(birch, customer, admin):
    stock.receive(birch, quantity=D("2"), total_cost=D("12.00"))
    job = jobs.create_job(Job(title="Tags", customer=customer))
    revision = quotes.create_quote(job)
    _line(revision, birch, 2)
    quotes.send(revision, actor=admin)
    quotes.approve(
        revision, actor=admin, approved_by_name="Grace", accept_agreement=True, user=admin
    )
    claims = obligations.committed()
    assert [c.label for c in claims] == [f"{revision.quote.number} rev 1"]
    assert _standing(_draft("Signs", birch, 1), birch).state == obligations.SHORT
    # Made into a work order, it's counted there, once.
    revision.refresh_from_db()
    wo = wos.create(job, revision=revision)
    assert [c.label for c in obligations.committed()] == [wo.number]
    assert obligations.committed()[0].needs == {str(birch.pk): D("2")}


@pytest.mark.django_db
def test_use_recorded_by_hand_counts_against_what_s_planned(birch, admin):
    stock.receive(birch, quantity=D("3"), total_cost=D("18.00"))
    wo = _work_order("Tags", birch, 2, admin)
    wos.record_material(wo, material=birch, quantity=D("1.5"), unit="sheet", user=admin)
    [claim] = obligations.committed()
    assert claim.needs == {str(birch.pk): D("0.5")}
    # Once all of it is used, it needs nothing more, and has nothing to say.
    wos.record_material(wo, material=birch, quantity=D("1"), unit="sheet", user=admin)
    assert obligations.committed()[0].needs == {}


@pytest.mark.django_db
def test_an_area_is_a_fraction_of_a_sheet_and_untracked_materials_say_nothing(birch, admin):
    stock.receive(birch, quantity=D("1"), total_cost=D("6.00"))
    rough = roughs.create_rough_estimate(RoughEstimate(title="Coasters"))
    line = RoughEstimateLine(
        rough=rough,
        estimator="laser",
        description="Coasters",
        quantity=D("4"),
        line_total=D("40"),
        breakdown=[
            # 4 coasters of 30 in² each: half a 240 in² sheet, not a whole one.
            {"category": "materials", "material": str(birch.pk), "quantity": "120", "unit": "sq_in"}
        ],
    )
    roughs.save_line(line)
    check = obligations.check_document(list(rough.lines.all()), rough=rough)
    [need] = check.lines[line.pk]
    assert need.quantity == D("0.5")
    assert check.standings[str(birch.pk)].state == obligations.COVERED
    felt = Material.objects.create(name="Felt", unit="sq_in", unit_cost=D("0.01"))
    revision = _draft("Felt pads", felt, 10)
    assert obligations.check_document(list(revision.lines.all()), revision=revision) is None


@pytest.mark.django_db
def test_a_remnant_set_aside_counts_for_its_work_and_no_one_else(birch, admin):
    sheet = stock.receive(birch, quantity=D("2"), total_cost=D("12.00"))
    # A 12 × 10 in offcut: half a sheet, kept as a remnant.
    piece = stock.cut_remnant(sheet, length=D("12"), width=D("10"), unit="in")
    first = _work_order("Tags", birch, 1, admin)
    second = _work_order("Signs", birch, 1, admin)
    planned = PlannedMaterial.objects.get(work_order=second)
    stock.hold_remnant(planned, piece, user=admin)
    with pytest.raises(ValidationError, match="already set aside"):
        stock.hold_remnant(PlannedMaterial.objects.get(work_order=first), piece, user=admin)
    # The second has its half sheet set aside, and needs half a sheet more; the
    # first, ahead of it, has only the 1.5 sheets left, which cover it.
    [a] = [s for s in obligations.check_work_order(first).values() if s]
    assert a.on_hand == D("1.5") and a.state == obligations.COVERED
    [b] = [s for s in obligations.check_work_order(second).values() if s]
    assert b.held == D("0.5") and b.ahead == D("1") and b.state == obligations.COVERED
    # Recording as planned leaves it to be recorded from the remnant, by hand.
    assert planned not in list(wos.ready_to_record(second))
    assert wos.use_planned(second, [planned], user=admin) == []
    wos.record_material(
        second,
        material=birch,
        quantity=piece.qty_on_hand,
        unit="sheet",
        lot=piece.number,
        planned=planned.pk,
        user=admin,
    )
    planned.refresh_from_db()
    assert planned.used_at is not None
    assert stock.release_inactive_holds() == 1
    assert not RemnantHold.objects.exists()


@pytest.mark.django_db
def test_quote_and_rough_estimate_pages_say_what_s_short(admin_client, birch, admin):
    stock.receive(birch, quantity=D("1"), total_cost=D("6.00"))
    revision = _draft("Coasters", birch, 3)
    page = admin_client.get(revision.get_absolute_url()).content.decode()
    assert "Needs 3 sheet of Birch ply 1/8: not enough in stock or on order" in page
    assert 'id="stock-heading"' in page and "Short 2 sheet" in page
    assert "it can still be sent" in page
    response = admin_client.post(f"/quotes/r/{revision.pk}/send/", follow=True)
    assert "Not enough in stock or on order for it: Birch ply 1/8 (short 2 sheet)" in (
        response.content.decode()
    )
    rough = roughs.create_rough_estimate(RoughEstimate(title="Tags"))
    roughs.save_line(
        RoughEstimateLine(
            rough=rough,
            estimator="laser",
            description="Tags",
            quantity=D("1"),
            line_total=D("10"),
            breakdown=[
                {
                    "label": "Material",
                    "detail": "1 sheet of Birch ply 1/8",
                    "cost": "6.00",
                    "price": "10.00",
                    "category": "materials",
                    "material": str(birch.pk),
                    "quantity": "1",
                    "unit": "sheet",
                }
            ],
        )
    )
    page = admin_client.get(rough.get_absolute_url()).content.decode()
    assert "Needs 1 sheet of Birch ply 1/8: in stock." in page
    # The sent quote isn't committed: it doesn't take the sheet from the estimate.
    assert f"Also on {revision.quote.number} rev 1: 3 sheet" in page
    # Without stock.view, nothing is said.
    viewer = make_user("viewer@example.com", "quotes.view")
    admin_client.force_login(viewer)
    assert "stock-heading" not in admin_client.get(revision.get_absolute_url()).content.decode()


@pytest.mark.django_db
def test_order_what_s_short_from_the_work_order_and_the_restock_list(admin_client, birch, admin):
    stock.receive(birch, quantity=D("1"), total_cost=D("6.00"))
    wo = _work_order("Tags", birch, D("2.5"), admin)
    page = admin_client.get(f"{wo.get_absolute_url()}?tab=materials").content.decode()
    assert "short 1.5 sheet" in page and "Order what&#x27;s short" in page
    admin_client.post(f"/purchasing/for-work-order/{wo.pk}/")
    [line] = POLine.objects.filter(work_order=wo)
    # 1.5 sheets short: sheets come whole.
    assert (line.quantity, line.unit, line.material) == (D("2"), "sheet", birch)
    line.order.delete()
    page = admin_client.get("/stock/restock/").content.decode()
    assert "Short for committed work" in page and wo.number in page
    admin_client.post("/purchasing/restock/", {"short": [str(birch.stock.pk)]})
    [line] = POLine.objects.filter(order__deleted_at=None)
    assert line.quantity == D("2") and line.work_order is None
    assert "Short for work" in admin_client.get("/").content.decode()


@pytest.mark.django_db
def test_set_aside_a_remnant_from_the_work_order(admin_client, birch, admin):
    sheet = stock.receive(birch, quantity=D("1"), total_cost=D("6.00"))
    piece = stock.cut_remnant(sheet, length=D("12"), width=D("10"), unit="in")
    wo = _work_order("Tags", birch, D("0.25"), admin)
    planned = PlannedMaterial.objects.get(work_order=wo)
    page = admin_client.get(f"{wo.get_absolute_url()}?tab=materials").content.decode()
    assert f"/stock/set-aside/{planned.pk}/" in page
    # Compared with the part: a 14 in part doesn't fit in a 12 × 10 in piece.
    page = admin_client.get(f"/stock/set-aside/{planned.pk}/?length=14&unit=in").content.decode()
    assert piece.number not in page
    page = admin_client.get(f"/stock/set-aside/{planned.pk}/?length=8&width=6").content.decode()
    assert piece.number in page
    admin_client.post(f"/stock/set-aside/{planned.pk}/", {"lot": str(piece.pk)})
    hold = RemnantHold.objects.get()
    page = admin_client.get(f"{wo.get_absolute_url()}?tab=materials").content.decode()
    assert f"set aside: remnant {piece.number} (12 × 10 in)" in page
    page = admin_client.get(
        f"{wo.get_absolute_url()}?tab=materials&use={planned.pk}"
    ).content.decode()
    assert f'value="{piece.number}"' in page and f'value="{planned.pk}"' in page
    admin_client.post(f"/stock/set-aside/{hold.pk}/release/")
    assert not RemnantHold.objects.exists()
    assert StockLot.objects.get(pk=piece.pk).qty_on_hand == D("0.5")


@pytest.mark.django_db
def test_a_line_s_needs(birch, admin):
    revision = _draft("Tags", birch, 2)
    rush = QuoteLine(revision=revision, kind="rush", description="Rush", line_total=D("10"))
    assert obligations._rows(rush) == []
    credit = QuoteLine(
        revision=revision, kind="material", material=birch, quantity=D("-1"), line_total=D("-6")
    )
    assert obligations._rows(credit) == [(str(birch.pk), D("-1"), "each")]


# ---------------------------------------------------------------------------
# The API (0.13.1)
# ---------------------------------------------------------------------------


def _auth(user, *scopes):
    from trammel.accounts.models import ApiKey
    from trammel.core import access

    scopes = scopes or sorted(access.permissions_of(access.as_actor(user)))
    _key, raw = ApiKey.issue(user, "Test client", list(scopes))
    return {"HTTP_AUTHORIZATION": f"Bearer {raw}"}


@pytest.mark.django_db
def test_api_committed_work_shortfalls_and_checks(client, birch, admin):
    auth = _auth(admin)
    stock.receive(birch, quantity=D("3"), total_cost=D("18.00"))
    first = _work_order("Tags", birch, 2, admin)
    second = _work_order("Signs", birch, 2, admin)
    work = client.get("/api/v1/stock/committed", **auth).json()
    assert [w["work"] for w in work] == [
        {"kind": "work_order", "id": str(first.pk), "label": first.number},
        {"kind": "work_order", "id": str(second.pk), "label": second.number},
    ]
    assert work[0]["needs"][0]["material"] == str(birch.pk)
    assert D(work[0]["needs"][0]["quantity"]) == 2
    [short] = client.get("/api/v1/stock/short", **auth).json()
    assert D(short["short"]) == 1 and [w["id"] for w in short["work"]] == [str(second.pk)]
    [row] = client.get(f"/api/v1/stock/check/work-orders/{second.pk}", **auth).json()
    s = row["standing"]
    assert (s["state"], D(s["ahead"]), D(s["short"])) == ("short", 2, 1)
    assert [w["label"] for w in s["ahead_of_it"]] == [first.number]
    # Ordering what the second is short of: one sheet, on a line for it.
    response = client.post(f"/api/v1/purchasing/work-orders/{second.pk}/order-short", **auth)
    assert response.status_code == 201, response.content
    [order] = response.json()["orders"]
    assert [(D(x["quantity"]), x["work_order"]) for x in order["lines"]] == [(1, str(second.pk))]
    # Placed, it's covered once that arrives: nothing more to order.
    purchasing.place(POLine.objects.get(work_order=second).order, actor=admin)
    [row] = client.get(f"/api/v1/stock/check/work-orders/{second.pk}", **auth).json()
    assert row["standing"]["state"] == "arriving"
    response = client.post(f"/api/v1/purchasing/work-orders/{second.pk}/order-short", **auth)
    assert response.status_code == 200 and response.json()["orders"] == []
    assert client.get("/api/v1/stock/short", **auth).json() == []
    # A rush quote goes ahead of both, and would leave the second short.
    rush = _draft("Rush coasters", birch, 1, priority=Priority.RUSH)
    check = client.get(f"/api/v1/stock/check/quote-revisions/{rush.pk}", **auth).json()
    assert (check["state"], check["short"]) == ("covered", False)
    [line] = check["lines"]
    assert line["line"] == str(rush.lines.get().pk)
    assert line["needs"][0]["said_unit"] == "sheet" and line["needs"][0]["state"] == "covered"
    [m] = check["materials"]
    assert m["takes_from"] == [{"kind": "work_order", "id": str(second.pk), "label": second.number}]
    rough = roughs.create_rough_estimate(RoughEstimate(title="Felt"))
    check = client.get(f"/api/v1/stock/check/rough-estimates/{rough.pk}", **auth).json()
    assert check == {"state": "", "short": False, "lines": [], "materials": []}


@pytest.mark.django_db
def test_api_set_aside_and_release_a_remnant(client, birch, admin):
    auth = _auth(admin)
    sheet = stock.receive(birch, quantity=D("1"), total_cost=D("6.00"))
    piece = stock.cut_remnant(sheet, length=D("12"), width=D("10"), unit="in")
    wo = _work_order("Tags", birch, D("0.25"), admin)
    planned = PlannedMaterial.objects.get(work_order=wo)
    url = f"/api/v1/stock/planned/{planned.pk}/remnants"
    assert client.get(f"{url}?length=14", **auth).json() == []
    [found] = client.get(f"{url}?length=8&width=6", **auth).json()
    assert (found["number"], found["size"], found["set_aside_for"]) == (
        piece.number,
        "12 × 10 in",
        "",
    )
    response = client.post(
        "/api/v1/stock/holds",
        {"planned": str(planned.pk), "lot": str(piece.pk)},
        content_type="application/json",
        **auth,
    )
    assert response.status_code == 201, response.content
    hold = response.json()
    assert (hold["lot_number"], hold["work_order"]) == (piece.number, str(wo.pk))
    assert client.get(url, **auth).json()[0]["set_aside_for"] == wo.number
    again = client.post(
        "/api/v1/stock/holds",
        {"planned": str(planned.pk), "lot": str(piece.pk)},
        content_type="application/json",
        **auth,
    )
    assert again.status_code == 422 and "already set aside" in again.content.decode()
    listed = client.get(f"/api/v1/stock/holds?work_order={wo.pk}", **auth).json()
    assert [h["id"] for h in listed] == [hold["id"]]
    assert client.delete(f"/api/v1/stock/holds/{hold['id']}", **auth).status_code == 204
    assert not RemnantHold.objects.exists()


@pytest.mark.django_db
def test_api_stock_obligations_need_the_permissions(client, birch, admin):
    wo = _work_order("Tags", birch, 1, admin)
    revision = _draft("Coasters", birch, 1)
    planned = PlannedMaterial.objects.get(work_order=wo)
    quoter = make_user("quoter@example.com", "quotes.view", "workorders.view")
    auth = _auth(quoter)
    for url in (
        "/api/v1/stock/committed",
        "/api/v1/stock/short",
        f"/api/v1/stock/check/quote-revisions/{revision.pk}",
        f"/api/v1/stock/check/work-orders/{wo.pk}",
        "/api/v1/stock/holds",
    ):
        assert client.get(url, **auth).status_code == 403, url
    viewer = make_user("stockviewer@example.com", "stock.view", "workorders.view")
    auth = _auth(viewer)
    assert client.get(f"/api/v1/stock/check/work-orders/{wo.pk}", **auth).status_code == 200
    response = client.post(
        "/api/v1/stock/holds",
        {"planned": str(planned.pk), "lot": str(planned.pk)},
        content_type="application/json",
        **auth,
    )
    assert response.status_code == 403
    response = client.post(f"/api/v1/purchasing/work-orders/{wo.pk}/order-short", **auth)
    assert response.status_code == 403
