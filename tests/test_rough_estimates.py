"""Rough estimates (FR-QUO-12, 0.12.0): "about how much would it cost?" priced by
the quote estimators, shown as a rounded range, with no customer, job or quote;
turned into a quote when the work goes further, or closed with the reason."""

from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError

from tests.conftest import make_user
from tests.test_quotes import laser, ply, rates  # noqa: F401 — fixtures
from trammel.core import audit
from trammel.core.access import SYSTEM
from trammel.core.lifecycle import TransitionError
from trammel.customers.models import Customer
from trammel.quotes import rough as service
from trammel.quotes import services as quotes
from trammel.quotes.models import QuoteLine, QuoteSettings, RoughEstimate
from trammel.quotes.rough import friendly_range

D = Decimal

LASER = {
    "description": "Coasters",
    "quantity": "10",
    "area": "16",
    "area_unit": "sq_in",
    "waste_pct": "0",
    "cut_minutes": "3",
    "engrave_minutes": "3",
    "labor_minutes": "0",
    "setup_minutes": "30",
}


def _laser(laser, ply, **extra):  # noqa: F811
    return {**LASER, "machine": str(laser.pk), "material": str(ply.pk), **extra}


@pytest.fixture
def rough(rates):  # noqa: F811
    with audit.acting_as(SYSTEM):
        return service.create_rough_estimate(
            RoughEstimate(title="Walnut coasters", asked_by="Ada Lovelace", email="ada@example.com")
        )


def _add_laser(rough, laser, ply, **extra):  # noqa: F811
    from trammel.quotes.estimators import ESTIMATORS

    form = ESTIMATORS["laser"].form_class()(_laser(laser, ply, **extra))
    assert form.is_valid(), form.errors
    return service.save_line(service.estimate_line(rough, "laser", form.cleaned_data))


@pytest.mark.parametrize(
    ("total", "low", "high", "expected"),
    [
        ("500", "10", "25", ("450", "630")),  # high 625 → to the next 10
        ("4380", "10", "25", ("3900", "5500")),  # in hundreds
        ("87", "10", "25", ("70", "110")),  # the high end decides the step
        ("40", "10", "25", ("35", "50")),  # never finer than 5
        ("12345", "10", "25", ("11000", "16000")),
        ("0", "10", "25", ("0", "0")),
    ],
)
def test_the_range_is_rounded_to_friendly_figures(total, low, high, expected):
    assert friendly_range(D(total), D(low), D(high)) == tuple(D(x) for x in expected)


def test_the_range_never_goes_under_the_minimum():
    assert friendly_range(D("150"), D("10"), D("25"), floor=D("150")) == (D("150"), D("190"))


@pytest.mark.django_db
def test_it_is_priced_by_the_quote_estimators(rough, laser, ply, rates):  # noqa: F811
    assert rough.number.startswith("RE-") and rough.labor_rate == D("60")
    settings = QuoteSettings.load()
    assert (rough.low_pct, rough.high_pct) == (D("10"), D("25"))
    assert (settings.rough_low_pct, settings.rough_high_pct) == (D("10"), D("25"))
    line = _add_laser(rough, laser, ply)
    # The same as the quote's laser estimate (test_quotes): 160.00.
    assert line.line_total == D("160.00")
    service.save_line(service.amount_line(rough, "Gift boxes", D("40")))
    rough.refresh_from_db()
    assert rough.total == D("200.00")
    assert rough.range == (D("180"), D("250"))

    # The shop's rates when it was made: a change later doesn't move it.
    rates.labor_hourly_rate = D("99")
    rates.save()
    line = _add_laser(rough, laser, ply, description="More coasters")
    assert line.line_total == D("160.00")


@pytest.mark.django_db
def test_the_minimum_charge_raises_it(rates, laser, ply):  # noqa: F811
    rates.minimum_job_charge = D("250")
    rates.save()
    with audit.acting_as(SYSTEM):
        rough = service.create_rough_estimate(RoughEstimate(title="Coasters"))
    _add_laser(rough, laser, ply)
    rough.refresh_from_db()
    assert (rough.lines_total, rough.total) == (D("160.00"), D("250.00"))
    assert rough.range == (D("250"), D("320"))


@pytest.mark.django_db
def test_turning_it_into_a_quote_makes_the_customer_job_and_quote(rough, laser, ply):  # noqa: F811
    _add_laser(rough, laser, ply)
    service.save_line(service.amount_line(rough, "Gift boxes", D("40")))
    with audit.acting_as(SYSTEM):
        revision = service.to_quote(rough, title="Walnut coasters", new_customer=True)
    job = revision.quote.job
    assert job.customer.name == "Ada Lovelace" and job.customer.email == "ada@example.com"
    lines = list(revision.lines.order_by("position"))
    assert [(line.kind, line.line_total) for line in lines] == [
        (QuoteLine.Kind.ESTIMATE, D("160.00")),
        (QuoteLine.Kind.ADHOC, D("40.00")),
    ]
    assert lines[0].inputs["material"] == str(ply.pk)
    assert revision.total == D("200.00")
    assert revision.internal_notes.startswith(f"From rough estimate {rough.number}.")
    rough.refresh_from_db()
    assert rough.state == RoughEstimate.State.QUOTED and rough.quote == revision.quote
    assert rough.customer == job.customer
    with pytest.raises(ValidationError):
        service.save_line(service.amount_line(rough, "More", D("1")))
    with pytest.raises(ValidationError):
        service.delete_rough_estimate(rough)


@pytest.mark.django_db
def test_deleting_its_quote_opens_it_again(rough, laser, ply):  # noqa: F811
    _add_laser(rough, laser, ply)
    with audit.acting_as(SYSTEM):
        revision = service.to_quote(rough, title="Coasters")
        quotes.delete_quote(revision.quote)
    rough.refresh_from_db()
    assert (rough.state, rough.quote) == (RoughEstimate.State.OPEN, None)
    # It can be quoted again.
    with audit.acting_as(SYSTEM):
        again = service.to_quote(rough, title="Coasters")
    assert again.quote != revision.quote
    rough.refresh_from_db()
    assert rough.quote == again.quote


@pytest.mark.django_db
def test_a_walk_in_and_an_archived_material(rough, laser, ply):  # noqa: F811
    _add_laser(rough, laser, ply)
    ply.is_active = False
    ply.save()
    with audit.acting_as(SYSTEM):
        revision = service.to_quote(rough, title="Coasters")
    assert revision.quote.job.customer.is_placeholder
    rough.refresh_from_db()
    assert rough.customer is None
    # Archived since: the line keeps it, estimated at the quote's rates, and
    # says to correct it; the quote can't be sent until it is (0.12.4).
    (line,) = revision.lines.all()
    assert (line.kind, line.inputs["material"]) == (QuoteLine.Kind.ESTIMATE, str(ply.pk))
    assert line.attention == ""
    problems = quotes.line_problems([line])[line.pk]
    assert problems == [
        "Birch ply is archived: choose what's available now, or bring it back, before sending"
    ]
    with pytest.raises(TransitionError) as caught:
        quotes.send(revision, actor=SYSTEM)
    assert any("Birch ply is archived" in p for p in caught.value.problems)
    # Brought back, nothing to correct.
    ply.is_active = True
    ply.save()
    assert quotes.line_problems([line]) == {}


@pytest.mark.django_db
def test_a_line_whose_estimate_no_longer_works_is_marked(admin_client, rough, laser, ply):  # noqa: F811
    _add_laser(rough, laser, ply)
    line = rough.lines.get()
    line.inputs = {**line.inputs, "material": "01a00000-0000-7000-8000-000000000000"}  # purged
    line.save(update_fields=["inputs"])
    with audit.acting_as(SYSTEM):
        revision = service.to_quote(rough, title="Coasters")
    (carried,) = revision.lines.all()
    assert (carried.kind, carried.line_total) == (QuoteLine.Kind.ADHOC, D("160.00"))
    assert carried.attention.startswith("Carried over from the rough estimate at its price")
    assert "material no longer hold" in carried.attention
    page = admin_client.get(revision.get_absolute_url()).content.decode()
    assert "1 line must be corrected before this quote can be sent" in page
    assert "Correct before sending" in page
    with pytest.raises(TransitionError):
        quotes.send(revision, actor=SYSTEM)
    # Edited by someone who's seen it: corrected, and it can be sent.
    url = f"/quotes/r/{revision.pk}/lines/{carried.pk}/"
    assert "Carried over from the rough estimate" in admin_client.get(url).content.decode()
    response = admin_client.post(
        url,
        {"description": "Coasters", "quantity": "10", "unit": "each", "unit_price": "16",
         "unit_cost": "10", "discount_pct": "0"},
    )  # fmt: skip
    assert response.status_code == 302, response.content.decode()[:3000]
    carried.refresh_from_db()
    assert carried.attention == "" and quotes.line_problems([carried]) == {}
    quotes.send(revision, actor=SYSTEM)


@pytest.mark.django_db
def test_draft_flags_a_gone_material(admin_client, rates, laser, ply, customer):  # noqa: F811
    from tests.test_quotes import add
    from trammel.jobs import services as jobs
    from trammel.jobs.models import Job

    revision = quotes.create_quote(jobs.create_job(Job(title="Sign", customer=customer)))
    line = add(revision, "material", material=str(ply.pk), quantity="1", unit="sheet")
    laser.is_active = False  # not on this line: no matter
    laser.save()
    assert quotes.line_problems([line]) == {}
    ply.delete()  # to the trash
    line.refresh_from_db()
    assert quotes.line_problems([line])[line.pk][0].startswith("Birch ply was deleted")
    data = admin_client.get(f"/api/v1/quotes/{revision.pk}").json()
    assert data["lines"][0]["problems"][0].startswith("Birch ply was deleted")


@pytest.mark.django_db
def test_a_line_keeps_its_archived_material(admin_client, rough, laser, ply):  # noqa: F811
    line = _add_laser(rough, laser, ply)
    ply.is_active = False
    ply.save()
    url = f"/quotes/rough-estimates/{rough.pk}/estimate/laser/{line.pk}/"
    assert f'value="{ply.pk}" selected' in admin_client.get(url).content.decode()
    response = admin_client.post(url, {**_laser(laser, ply), "cut_minutes": "4", "add": "1"})
    assert response.status_code == 302
    line.refresh_from_db()
    assert line.inputs["material"] == str(ply.pk) and line.inputs["cut_minutes"] == "4"


@pytest.mark.django_db
def test_closed_with_a_reason_then_reopened_and_deleted(rough):
    with audit.acting_as(SYSTEM):
        with pytest.raises(ValidationError):
            service.close(rough, "")
        service.close(rough, "too_expensive", "Found some at a big-box store.")
        rough.refresh_from_db()
        assert rough.state_label == "Closed: too expensive"
        assert rough.close_note == "Found some at a big-box store."
        with pytest.raises(ValidationError):
            service.save_line(service.amount_line(rough, "x", D("1")))
        service.reopen(rough)
        rough.refresh_from_db()
        assert (rough.state, rough.close_reason, rough.close_note) == ("open", "", "")
        service.delete_rough_estimate(rough)
    assert not RoughEstimate.objects.filter(pk=rough.pk).exists()


# -- the pages ----------------------------------------------------------------------


@pytest.mark.django_db
def test_the_pages(admin_client, rates, laser, ply):  # noqa: F811
    response = admin_client.post(
        "/quotes/rough-estimates/new/",
        {"title": "Coasters", "asked_by": "Ada", "low_pct": "10", "high_pct": "25"},
    )
    assert response.status_code == 302, response.content.decode()[:3000]
    rough = RoughEstimate.objects.get()
    page = admin_client.get(rough.get_absolute_url()).content.decode()
    assert "Nothing priced yet" in page and "Turn into a quote" in page
    assert "Went no further" in page and "Just asking" in page

    url = f"/quotes/rough-estimates/{rough.pk}/estimate/laser/"
    page = admin_client.post(url, {**_laser(laser, ply), "preview": "1"}).content.decode()
    assert "Coasters: $160.00" in page
    assert admin_client.post(url, {**_laser(laser, ply), "add": "1"}).status_code == 302
    response = admin_client.post(
        f"/quotes/rough-estimates/{rough.pk}/amount/", {"description": "Boxes", "amount": "40"}
    )
    assert response.status_code == 302
    page = admin_client.get(rough.get_absolute_url()).content.decode()
    assert "$180–$250" in page
    line = rough.lines.get(estimator="laser")
    page = admin_client.get(f"{url}{line.pk}/").content.decode()
    assert 'value="Coasters"' in page

    listing = admin_client.get("/quotes/rough-estimates/").content.decode()
    assert rough.number in listing and "$180–$250" in listing

    response = admin_client.post(
        f"/quotes/rough-estimates/{rough.pk}/quote/",
        {"title": "Coasters", "customer": "", "new_customer": "on"},
    )
    assert response.status_code == 302
    rough.refresh_from_db()
    assert response["Location"] == rough.quote.latest.get_absolute_url()
    assert Customer.objects.filter(name="Ada").exists()
    # Quoted, it can't be changed.
    response = admin_client.get(f"/quotes/rough-estimates/{rough.pk}/edit/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_closing_on_the_page(admin_client, rough):
    close = f"/quotes/rough-estimates/{rough.pk}/close/"
    # "Other" needs a note.
    admin_client.post(close, {"reason": "other", "note": ""})
    rough.refresh_from_db()
    assert rough.state == "open"
    admin_client.post(close, {"reason": "elsewhere", "note": ""})
    rough.refresh_from_db()
    assert rough.state_label == "Closed: went elsewhere"
    listing = admin_client.get("/quotes/rough-estimates/?state=closed").content.decode()
    assert "Closed: went elsewhere" in listing
    page = admin_client.get(rough.get_absolute_url()).content.decode()
    assert "Reopen" in page and "Went no further" not in page
    admin_client.post(f"/quotes/rough-estimates/{rough.pk}/reopen/")
    rough.refresh_from_db()
    assert rough.is_open


@pytest.mark.django_db
def test_a_line_is_duplicated_just_below_it(admin_client, rough, laser, ply):  # noqa: F811
    first = _add_laser(rough, laser, ply)
    service.save_line(service.amount_line(rough, "Gift boxes", D("40")))
    page = admin_client.get(rough.get_absolute_url()).content.decode()
    assert "Duplicate" in page
    url = f"/quotes/rough-estimates/{rough.pk}/lines/{first.pk}/duplicate/"
    assert admin_client.get(url).status_code == 405
    assert admin_client.post(url).status_code == 302
    lines = list(rough.lines.all())
    assert [line.description for line in lines] == ["Coasters", "Coasters", "Gift boxes"]
    copy = lines[1]
    assert copy.pk != first.pk and copy.inputs == first.inputs
    assert (copy.line_total, copy.cost_total) == (first.line_total, first.cost_total)
    assert copy.breakdown == first.breakdown and copy.split == first.split
    rough.refresh_from_db()
    assert rough.total == D("360.00")
    # The copy edits on its own.
    edit = f"/quotes/rough-estimates/{rough.pk}/estimate/laser/{copy.pk}/"
    admin_client.post(edit, {**_laser(laser, ply, description="Trivets"), "add": "1"})
    assert [line.description for line in rough.lines.all()] == ["Coasters", "Trivets", "Gift boxes"]
    # Closed, it can't be duplicated.
    with audit.acting_as(SYSTEM):
        service.close(rough, "too_expensive")
    admin_client.post(url)
    assert rough.lines.count() == 3


@pytest.mark.django_db
def test_permissions(client, rough):
    viewer = make_user("view@example.com", "quotes.view_rough_estimates")
    client.force_login(viewer)
    page = client.get(rough.get_absolute_url())
    assert page.status_code == 200 and "Turn into a quote" not in page.content.decode()
    assert client.get(f"/quotes/rough-estimates/{rough.pk}/edit/").status_code == 403
    # Making rough estimates isn't enough to make a job and quote.
    maker = make_user("make@example.com", "quotes.view_rough_estimates", "quotes.rough_estimates")
    client.force_login(maker)
    assert client.get(f"/quotes/rough-estimates/{rough.pk}/quote/").status_code == 403
    client.force_login(make_user("none@example.com", "quotes.view"))
    assert client.get("/quotes/rough-estimates/").status_code == 403


@pytest.mark.django_db
def test_the_migration_grants_them_to_quote_roles(setup_done):
    import importlib

    from django.apps import apps

    from trammel.accounts.models import Role

    migration = importlib.import_module("trammel.quotes.migrations.0019_rough_estimate_permissions")
    maker = Role.objects.create(name="Office", permissions=["quotes.view", "quotes.create"])
    viewer = Role.objects.create(name="Floor", permissions=["quotes.view"])
    migration.forward(apps, None)
    maker.refresh_from_db()
    viewer.refresh_from_db()
    assert {"quotes.rough_estimates", "quotes.view_rough_estimates"} <= set(maker.permissions)
    assert "quotes.view_rough_estimates" in viewer.permissions
    assert "quotes.rough_estimates" not in viewer.permissions
