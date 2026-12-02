# ruff: noqa: F811 — fixtures imported from test_quotes are used by name
"""Metal fabrication (0.12.1): materials weighed by their density, the metal
fabrication estimator (cut, bend, weld, finish), the laser by cut length and
speed, and estimates filled in from a part's flat pattern or a DXF."""

from decimal import Decimal

import ezdxf
import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile

from tests.test_quotes import job, laser, ply, rates, revision  # noqa: F401 — fixtures
from trammel.core import audit, tasks
from trammel.core.access import SYSTEM
from trammel.files import services as files
from trammel.quotes import rough as roughs
from trammel.quotes.estimators import ESTIMATORS
from trammel.quotes.models import QuoteSettings, RoughEstimate
from trammel.shop.models import Machine, Material

D = Decimal


# -- density -----------------------------------------------------------------------


@pytest.mark.django_db
def test_steel_bought_by_the_pound_prices_by_area(setup_done):
    plate = Material(
        name="A36 plate",
        unit="lb",
        unit_cost=D("1.10"),
        thickness=D("0.1875"),
        thickness_unit="in",
        density=D("0.284"),
        density_unit="lb_in3",
    )
    # 144 in² × 3/16 in × 0.284 lb/in³ = 7.668 lb a square foot.
    assert plate.per_stock_unit("sq_ft") == D("7.668")
    assert "sq_in" in plate.convertible_units()
    assert plate.cost_per("sq_ft").quantize(D("0.01")) == D("8.43")
    # A 1 in wide strip of it, by the foot: width × thickness × density.
    plate.width, plate.dimension_unit = D("1"), "in"
    assert plate.per_stock_unit("ft") == D("0.639")


@pytest.mark.django_db
def test_a_sheets_weight_from_its_size_and_density(setup_done):
    sheet = Material(
        name="HRPO",
        unit="sheet",
        unit_cost=D("180"),
        thickness=D("0.1875"),
        thickness_unit="in",
        width=D("48"),
        length=D("96"),
        dimension_unit="in",
        density=D("7.85"),
        density_unit="g_cm3",
    )
    assert sheet.weight_of(1, "sheet").quantize(D("0.1")) == D("245.0")
    assert sheet.density_label == "7.85 g/cm³"
    # Without a density, no weight; nothing converts to a weight either.
    sheet.density = None
    assert sheet.weight_of(1, "sheet") is None
    assert "lb" not in sheet.convertible_units()


@pytest.mark.django_db
def test_density_must_be_more_than_zero(setup_done):
    m = Material(name="Odd", unit="lb", unit_cost=1, density=D("0"))
    with pytest.raises(ValidationError) as caught:
        m.full_clean()
    assert "density" in caught.value.message_dict


# -- the metal fabrication estimator ------------------------------------------------


@pytest.fixture
def shop(rates):  # noqa: F811
    return {
        "steel": Material.objects.create(
            name="A36 sheet",
            category="metal",
            unit="lb",
            unit_cost=D("1.00"),
            thickness=D("0.1875"),
            thickness_unit="in",
            density=D("0.284"),
        ),
        "powder": Material.objects.create(
            name="Powder coat, black", category="finish", unit="sq_ft", unit_cost=D("2.00")
        ),
        "plasma": Machine.objects.create(name="Plasma", kind="plasma", hourly_rate=D("120")),
        "brake": Machine.objects.create(name="Brake", kind="brake", hourly_rate=D("60")),
        "welder": Machine.objects.create(name="MIG", kind="welder", hourly_rate=D("30")),
    }


def _metal(shop, **extra):
    data = {
        "description": "Bracket",
        "quantity": "1",
        "length_unit": "in",
        "blank_length": "10",
        "blank_width": "6",
        "material": str(shop["steel"].pk),
        "waste_pct": "0",
        "cutter": str(shop["plasma"].pk),
        "cut_length": "40",
        "pierces": "2",
        "pricing": "time",
        "feed_rate": "100",
        "pierce_seconds": "3",
        "brake": str(shop["brake"].pk),
        "bends": "2",
        "seconds_per_bend": "30",
        "brake_setup_minutes": "6",
        "weld_length": "12",
        "weld_pricing": "time",
        "welder": str(shop["welder"].pk),
        "weld_speed": "6",
        "finish": str(shop["powder"].pk),
        "finish_area": "144",
        **extra,
    }
    form = ESTIMATORS["metal"].form_class()(data)
    assert form.is_valid(), form.errors
    return form.cleaned_data


@pytest.mark.django_db
def test_a_bent_welded_coated_part(shop, rates):  # noqa: F811
    from trammel.quotes.estimators import Rates

    result = ESTIMATORS["metal"].estimate(_metal(shop), Rates(D("60"), D("0"), D("50"), D("0")))
    rows = {r["label"]: r for r in result.breakdown}
    # 60 in² × 3/16 in × 0.284 lb/in³ = 3.195 lb at $1, +50%.
    assert rows["Material (incl. waste)"]["price"] == "4.79"
    assert "(3.2 lb)" in rows["Material (incl. waste)"]["detail"]
    # 40 in at 100 in/min and 2 pierces of 3 s: half a minute of plasma.
    assert rows["Cutting — Plasma"]["price"] == "1.00"
    # Two 30 s bends: a minute on the brake, and a minute's labor.
    assert rows["Bending — Brake"]["price"] == "1.00"
    assert rows["Bending (2 bends)"]["price"] == "1.00"
    assert rows["Brake setup"]["price"] == "6.00"
    # 12 in at 6 in/min: two minutes on the welder, and of labor.
    assert rows["Welding — MIG"]["price"] == "1.00"
    assert rows["Welding"]["price"] == "2.00"
    # A square foot of powder at $2, +50%.
    assert rows["Finish"]["price"] == "3.00"
    assert result.line_total == D("19.79")


@pytest.mark.django_db
def test_welds_by_length_and_the_shops_default(shop):
    from trammel.quotes.estimators import Rates

    data = _metal(shop, weld_pricing="length", price_per_weld="0.50", weld_speed="")
    result = ESTIMATORS["metal"].estimate(data, Rates(D("60"), D("0"), D("50"), D("0")))
    rows = {r["label"]: r for r in result.breakdown}
    assert rows["Welding"]["price"] == "6.00" and "Welding — MIG" not in rows
    settings = QuoteSettings.load()
    settings.weld_pricing = "length"
    settings.save()
    form = ESTIMATORS["metal"].form_class()()
    assert form.fields["weld_pricing"].initial == "length"
    # Each priced weld needs what it's priced by.
    form = ESTIMATORS["metal"].form_class()(
        {
            **{k: str(v.pk) if hasattr(v, "pk") else v for k, v in _metal(shop).items()},
            "weld_pricing": "time",
            "weld_speed": "",
        }  # fmt: skip
    )
    assert not form.is_valid() and "weld_speed" in form.errors


@pytest.mark.django_db
def test_a_material_that_cant_be_priced_by_area_is_refused(shop):
    bar = Material.objects.create(name="Flat bar", category="metal", unit="ft", unit_cost=D("3"))
    data = {
        "description": "x",
        "quantity": "1",
        "length_unit": "in",
        "blank_length": "10",
        "blank_width": "6",
        "material": str(bar.pk),
        "pricing": "time",
        "weld_pricing": "time",
    }
    form = ESTIMATORS["metal"].form_class()(data)
    assert not form.is_valid() and "be priced by area" in form.errors["material"][0]


@pytest.mark.django_db
def test_the_laser_by_cut_length_and_speed(laser, ply, rates):  # noqa: F811
    from trammel.quotes.estimators import Rates

    form = ESTIMATORS["laser"].form_class()(
        {
            "description": "Sign",
            "quantity": "1",
            "machine": str(laser.pk),
            "area_unit": "sq_in",
            "cut_length": "120",
            "length_unit": "in",
            "cut_speed": "60",
            "pierces": "6",
            "pierce_seconds": "10",
        }
    )
    assert form.is_valid(), form.errors
    result = ESTIMATORS["laser"].estimate(form.cleaned_data, Rates(D("60"), D("0"), D("0"), D("0")))
    # 2 minutes of cutting and a minute of piercing: 3 minutes at $90/h.
    assert {r["label"]: r["price"] for r in result.breakdown}["Laser time — Laser"] == "4.50"
    form = ESTIMATORS["laser"].form_class()(
        {
            "description": "x",
            "quantity": "1",
            "machine": str(laser.pk),
            "area_unit": "sq_in",
            "cut_length": "10",
        }
    )
    assert not form.is_valid() and "cut_speed" in form.errors


# -- from a file ---------------------------------------------------------------------


def _dxf_bytes():
    doc = ezdxf.new()
    doc.header["$INSUNITS"] = 1  # inches
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (12, 0), (12, 8), (0, 8)], close=True)
    msp.add_circle((2, 2), 0.25)
    msp.add_circle((10, 2), 0.25)
    import io

    text = io.StringIO()
    doc.write(text)
    return text.getvalue().encode()


def _upload(name, data, target, user, capture):
    with capture(execute=True):
        rev = files.upload(SimpleUploadedFile(name, data), name=name, attach_to=target, user=user)
    tasks.run_pending()
    rev.blob.refresh_from_db()
    return rev


@pytest.mark.django_db
def test_a_dxf_fills_in_a_rough_estimate(
    admin,
    admin_client,
    laser,
    ply,
    rates,
    django_capture_on_commit_callbacks,  # noqa: F811
):
    with audit.acting_as(SYSTEM):
        rough = roughs.create_rough_estimate(RoughEstimate(title="Sign"))
    rev = _upload("sign.dxf", _dxf_bytes(), rough, admin, django_capture_on_commit_callbacks)
    doc = rev.document
    url = f"/quotes/rough-estimates/{rough.pk}/estimate/laser/"
    page = admin_client.get(url).content.decode()
    assert "From a file" in page and f'value="{doc.pk}"' in page
    page = admin_client.get(f"{url}?file={doc.pk}").content.decode()
    assert "Filled in from" in page and "a 12 × 8 in blank" in page
    assert 'name="description" value="sign"' in page  # without its extension
    assert "of cut" in page and "3 pierces" in page
    assert 'name="area" value="96"' in page and 'name="pierces" value="3"' in page
    rev.blob.refresh_from_db()
    assert rev.blob.drawing["pierces"] == 3  # measured once, and kept

    page = admin_client.get(
        f"/quotes/rough-estimates/{rough.pk}/estimate/cutting/?file={doc.pk}"
    ).content.decode()
    assert 'name="part_length" value="12"' in page and 'name="pierces" value="3"' in page
    page = admin_client.get(
        f"/quotes/rough-estimates/{rough.pk}/estimate/metal/?file={doc.pk}"
    ).content.decode()
    assert 'name="blank_width" value="8"' in page and "Bending" in page
    # The generic estimator takes nothing from files: no choice offered.
    page = admin_client.get(f"/quotes/rough-estimates/{rough.pk}/estimate/generic/")
    assert "From a file" not in page.content.decode()


@pytest.mark.django_db
def test_a_flat_pattern_fills_in_a_quote(
    admin,
    admin_client,
    revision,
    django_capture_on_commit_callbacks,  # noqa: F811
):
    pytest.importorskip("OCP", reason="unfolding needs OpenCascade (cadquery-ocp-novtk)")
    from tests import file_samples as samples

    steel = Material.objects.create(
        name="Mild steel",
        category="metal",
        unit="sheet",
        unit_cost=D("90"),
        thickness=D("0.1875"),
        thickness_unit="in",
        width=D("48"),
        length=D("96"),
        dimension_unit="in",
        k_factor=D("0.33"),
    )
    rev = _upload(
        "bracket.step",
        samples.bracket(),
        revision.quote.job,
        admin,
        django_capture_on_commit_callbacks,
    )
    url = f"/quotes/r/{revision.pk}/estimate/metal/?file={rev.document.pk}"
    page = admin_client.get(url).content.decode()
    assert "(flat pattern)" in page and "1 bend" in page
    assert 'name="bends" value="1"' in page
    assert f'<option value="{steel.pk}" selected' in page
