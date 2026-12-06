# ruff: noqa: F811 — fixtures imported from test_quotes are used by name
"""The estimators a shop uses (Quote settings, 0.12.1), and the laser's
engraving priced from its size."""

import json
from decimal import Decimal

import pytest

from tests.test_quotes import job, laser, ply, rates, revision  # noqa: F401 — fixtures
from trammel.core import audit
from trammel.core.access import SYSTEM
from trammel.quotes import rough as roughs
from trammel.quotes import services
from trammel.quotes.estimators import ESTIMATORS, Rates, offered
from trammel.quotes.forms import QuoteSettingsForm
from trammel.quotes.models import QuoteSettings, RoughEstimate

D = Decimal


def _turn_off(*keys):
    settings = QuoteSettings.load()
    settings.estimators_off = list(keys)
    settings.save()


def _laser_form(laser, **data):
    return ESTIMATORS["laser"].form_class()(
        {
            "description": "Name tag",
            "quantity": "1",
            "machine": str(laser.pk),
            "area_unit": "sq_in",
            "length_unit": "in",
            **data,
        }
    )


# -- engraving by its size -------------------------------------------------------------


@pytest.mark.django_db
def test_an_engraving_priced_from_its_size(laser):  # noqa: F811
    form = _laser_form(laser, engrave_width="4", engrave_height="2", engrave_rate="2")
    assert form.is_valid(), form.errors
    result = ESTIMATORS["laser"].estimate(form.cleaned_data, Rates(D("60"), D("0"), D("0"), D("0")))
    # 8 in² at 2 in² a minute: 4 minutes at $90/h.
    assert {r["label"]: r["price"] for r in result.breakdown}["Laser time — Laser"] == "6.00"
    # Added to engrave minutes given as well.
    form = _laser_form(
        laser, engrave_minutes="1", engrave_width="4", engrave_height="2", engrave_rate="2"
    )
    assert form.is_valid(), form.errors
    result = ESTIMATORS["laser"].estimate(form.cleaned_data, Rates(D("60"), D("0"), D("0"), D("0")))
    assert {r["label"]: r["price"] for r in result.breakdown}["Laser time — Laser"] == "7.50"


@pytest.mark.django_db
def test_an_engraving_needs_both_sides_and_a_rate(laser):  # noqa: F811
    form = _laser_form(laser, engrave_width="4", engrave_rate="2")
    assert not form.is_valid() and "engrave_height" in form.errors
    form = _laser_form(laser, engrave_height="2", engrave_rate="2")
    assert not form.is_valid() and "engrave_width" in form.errors
    form = _laser_form(laser, engrave_width="4", engrave_height="2")
    assert not form.is_valid() and "engrave_rate" in form.errors


@pytest.mark.django_db
def test_the_laser_form_in_sections(admin_client, revision, laser):  # noqa: F811
    page = admin_client.get(f"/quotes/r/{revision.pk}/estimate/laser/").content.decode()
    for heading in ("Material", "Cutting", "Engraving", "Handling and setup"):
        assert f"<legend>{heading}</legend>" in page, heading
    assert 'name="engrave_width"' in page


# -- the estimators a shop uses ----------------------------------------------------------


@pytest.mark.django_db
def test_all_are_offered_until_some_are_turned_off(setup_done):
    assert [e.key for e in offered()] == list(ESTIMATORS)
    _turn_off("metal", "print3d")
    assert [e.key for e in offered()] == ["generic", "laser", "cutting", "wood"]
    # The generic estimator can't be turned off.
    _turn_off("generic", "metal")
    assert "generic" in [e.key for e in offered()]


@pytest.mark.django_db
def test_the_settings_checklist(admin_client, setup_done):
    page = admin_client.get("/quotes/settings/").content.decode()
    assert "Estimators this shop uses" in page and 'value="metal"' in page
    assert 'value="generic"' not in page  # always offered: not a choice
    keep = ["laser", "cutting"]
    response = admin_client.post(
        "/quotes/settings/",
        {
            "estimators": keep,
            "validity_days": "30",
            "rough_low_pct": "10",
            "rough_high_pct": "25",
            "weld_pricing": "time",
        },
    )
    assert response.status_code == 302
    assert sorted(QuoteSettings.load().estimators_off) == ["metal", "print3d", "wood"]
    form = QuoteSettingsForm(instance=QuoteSettings.load())
    assert form.fields["estimators"].initial == keep


@pytest.mark.django_db
def test_a_key_no_longer_built_in_is_kept_as_it_was(setup_done):
    _turn_off("woodwork_old")
    form = QuoteSettingsForm(
        {
            "estimators": list(ESTIMATORS)[1:],
            "validity_days": "30",
            "rough_low_pct": "10",
            "rough_high_pct": "25",
            "weld_pricing": "time",
        },
        instance=QuoteSettings.load(),
    )
    assert form.is_valid(), form.errors
    form.save()
    assert QuoteSettings.load().estimators_off == ["woodwork_old"]


@pytest.mark.django_db
def test_turned_off_estimators_arent_offered(admin_client, revision, laser, ply):  # noqa: F811
    with audit.acting_as(SYSTEM):
        rough = roughs.create_rough_estimate(RoughEstimate(title="Sign"))
    _turn_off("metal")
    for page_url, new_url in (
        (f"/quotes/r/{revision.pk}/", f"/quotes/r/{revision.pk}/estimate/"),
        (f"/quotes/rough-estimates/{rough.pk}/", f"/quotes/rough-estimates/{rough.pk}/estimate/"),
    ):
        page = admin_client.get(page_url).content.decode()
        assert "Estimate: Metal fabrication" not in page and "Estimate: Laser" in page
        assert admin_client.get(f"{new_url}metal/").status_code == 404
        assert admin_client.get(f"{new_url}laser/").status_code == 200


@pytest.mark.django_db
def test_a_line_made_before_still_edits(admin_client, revision, laser, ply):  # noqa: F811
    data = {
        "description": "Tags",
        "quantity": "1",
        "material": str(ply.pk),
        "sheets": "1",
        "area_unit": "sq_in",
        "machine": str(laser.pk),
        "cut_minutes": "6",
    }
    form = ESTIMATORS["laser"].form_class()(data)
    assert form.is_valid(), form.errors
    line = services.save_estimate(services.estimate_line(revision, "laser", form.cleaned_data))
    _turn_off("laser")
    url = f"/quotes/r/{revision.pk}/estimate/laser/{line.pk}/"
    assert admin_client.get(url).status_code == 200
    response = admin_client.post(url, {**data, "cut_minutes": "12", "add": "1"})
    assert response.status_code == 302
    line.refresh_from_db()
    assert line.inputs["cut_minutes"] == "12"


@pytest.mark.django_db
def test_the_api_refuses_a_turned_off_estimator(admin_client, revision, laser):  # noqa: F811
    _turn_off("laser")
    response = admin_client.post(
        f"/api/v1/quotes/{revision.pk}/estimates",
        json.dumps(
            {
                "estimator": "laser",
                "inputs": {"description": "x", "quantity": "1", "machine": str(laser.pk)},
            }
        ),
        content_type="application/json",
    )
    assert response.status_code == 422
    assert "One this shop uses: generic, print3d, cutting, metal, wood" in response.content.decode()
