# ruff: noqa: F811 — fixtures imported from test_quotes are used by name
"""The woodworking estimator (0.12.3): a cut list of parts, lumber by the board
foot at the thickness it's bought in or by length, sheet goods by area or whole
sheets, a finish by the parts' surface, machine time, labor and hardware."""

import json
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError

from tests.test_quotes import job, rates, revision  # noqa: F401 — fixtures
from trammel.quotes.estimators import ESTIMATORS, LengthField, Rates
from trammel.shop.models import Material

D = Decimal
RATES = Rates(D("60"), D("0"), D("0"), D("0"))


@pytest.fixture
def wood(setup_done):
    def make(name, **kw):
        kw.setdefault("markup", D("0"))
        return Material.objects.create(name=name, **kw)

    return {
        "walnut": make(
            "Walnut",
            category="lumber",
            unit="board_ft",
            unit_cost=D("10"),
            thickness=D("1"),
            thickness_unit="in",
        ),
        "pine": make("Pine, rough", category="lumber", unit="board_ft", unit_cost=D("4")),
        "one_by": make(
            "1x4 pine, 8 ft",
            category="lumber",
            unit="each",
            unit_cost=D("8"),
            thickness=D("0.75"),
            thickness_unit="in",
            width=D("3.5"),
            length=D("96"),
            dimension_unit="in",
        ),
        "ply": make(
            "Birch ply 3/4",
            category="sheet",
            unit="sheet",
            unit_cost=D("60"),
            thickness=D("0.75"),
            thickness_unit="in",
            width=D("48"),
            length=D("96"),
            dimension_unit="in",
        ),
        "oil": make("Danish oil", category="finish", unit="l", unit_cost=D("40")),
        "powder": make("Spray finish", category="finish", unit="sq_ft", unit_cost=D("2")),
    }


def _form(parts, **data):
    inputs = {
        "description": "Bookcase",
        "quantity": "1",
        "length_unit": "in",
        "lumber_waste_pct": "25",
        "sheet_waste_pct": "15",
        "coats": "1",
        "coverage_unit": "sq_ft",
        "parts": parts,
        **data,
    }
    return ESTIMATORS["wood"].form_class()(inputs)


def _rows(parts, **data):
    form = _form(parts, **data)
    assert form.is_valid(), (form.errors, [f.errors for f in form.parts.forms])
    result = ESTIMATORS["wood"].estimate(form.cleaned_data, RATES)
    return {r["label"]: r for r in result.breakdown}, result


def _part(count, length, width, material=None, thickness="", name=""):
    return {
        "count": count,
        "name": name,
        "length": length,
        "width": width,
        "thickness": thickness,
        "material": str(material.pk) if material else "",
    }


def test_lengths_as_woodworkers_write_them():
    field = LengthField()
    assert field.clean("30-1/2") == D("30.5")
    assert field.clean("30 1/2") == D("30.5")
    assert field.clean("3/4") == D("0.75")
    assert field.clean("11.25") == D("11.25")
    with pytest.raises(ValidationError):
        field.clean("1/0")
    with pytest.raises(ValidationError):
        field.clean("about 30")


@pytest.mark.django_db
def test_lumber_by_the_board_foot_at_the_thickness_its_bought_in(wood):
    rows, _ = _rows([_part(2, "36", "6", wood["walnut"], "3/4", "sides")])
    # A 3/4 in part from 4/4 stock: 2 × 36 × 6 × 1 in = 3 board ft, +25% waste.
    lumber = rows["Lumber: sides"]
    assert lumber["price"] == "37.50" and "3.75 board ft" in lumber["detail"]
    # A leg thicker than the lumber is glued up from it: 2-1/4 in from 4/4 is
    # three layers. 4 × 18 × 2.25 × 3 in = 486 in³ = 3.375 board ft, +25%.
    rows, _ = _rows([_part(4, "18", "2-1/4", wood["walnut"], "2-1/4", "legs")])
    assert "4.2188 board ft" in rows["Lumber: legs"]["detail"]


@pytest.mark.django_db
def test_lumber_without_a_thickness_takes_the_parts(wood):
    form = _form([_part(1, "48", "6", wood["pine"])])
    assert not form.is_valid()
    assert "doesn't have one" in form.parts.forms[0].errors["thickness"][0]
    rows, _ = _rows([_part(1, "48", "6", wood["pine"], "1-1/2")])
    # 48 × 6 × 1.5 = 432 in³ = 3 board ft, +25%, at $4.
    assert rows["Lumber"]["price"] == "15.00"


@pytest.mark.django_db
def test_boards_bought_by_the_stick_go_by_length(wood):
    rows, _ = _rows([_part(4, "24", "3.5", wood["one_by"], name="slats")])
    # 96 in, +25% = 120 in: one and a quarter 8 ft boards at $8.
    assert rows["Lumber: slats"]["price"] == "10.00"


@pytest.mark.django_db
def test_sheet_goods_by_area_or_whole_sheets(wood):
    parts = [_part(2, "30-1/2", "11-1/4", wood["ply"], name="sides")]
    rows, _ = _rows(parts)
    # 686.25 in² +15% of a 4,608 in² sheet at $60.
    assert rows["Sheet goods: sides"]["price"] == "10.28"
    rows, _ = _rows(parts, whole_sheets="on")
    assert rows["Sheet goods: sides"]["price"] == "60.00"
    assert "in whole sheets" in rows["Sheet goods: sides"]["detail"]


@pytest.mark.django_db
def test_a_finish_by_the_parts_surface(wood):
    part = [_part(1, "24", "12", thickness="1", name="top")]
    # Both faces (576 in²) and the edges (72 in²): 4.5 ft².
    rows, _ = _rows(part, finish=str(wood["powder"].pk))
    assert rows["Finish"]["price"] == "9.00"
    # By the liter: 4.5 ft² × 2 coats at 90 ft² a liter is 0.1 l at $40.
    rows, _ = _rows(part, finish=str(wood["oil"].pk), coats="2", coverage="90")
    assert rows["Finish"]["price"] == "4.00"
    form = _form(part, finish=str(wood["oil"].pk))
    assert not form.is_valid() and "coverage" in form.errors


@pytest.mark.django_db
def test_labor_machine_and_hardware(wood):
    rows, result = _rows(
        [_part(1, "10", "10")],
        quantity="2",
        cutting_hours="1",
        assembly_hours="0.5",
        setup_hours="1",
        hardware="5",
    )
    assert rows["Milling and cutting"]["price"] == "120.00"
    assert rows["Assembly"]["price"] == "60.00"
    assert rows["Setup / design"]["price"] == "60.00"
    assert rows["Hardware"]["price"] == "10.00"
    assert result.line_total == D("250.00")


@pytest.mark.django_db
def test_a_cut_list_needs_a_part(wood):
    form = _form([])
    assert not form.is_valid() and "at least one part" in str(form.non_field_errors())


@pytest.mark.django_db
def test_a_saved_line_estimates_again_from_its_inputs(wood):
    form = _form([_part(2, "36", "6", wood["walnut"], "3/4", "sides")], hardware="5")
    assert form.is_valid()
    inputs = ESTIMATORS["wood"].clean_inputs(form.cleaned_data)
    assert inputs["parts"][0]["material"] == str(wood["walnut"].pk)
    assert inputs["parts"][0]["length"] == "36"
    json.dumps(inputs)  # stored as JSON
    again = ESTIMATORS["wood"].form_class()(inputs)
    assert again.is_valid(), again.errors
    first = ESTIMATORS["wood"].estimate(form.cleaned_data, RATES)
    second = ESTIMATORS["wood"].estimate(again.cleaned_data, RATES)
    assert first.line_total == second.line_total == D("42.50")


def _post(parts):
    data = {
        "description": "Shelf",
        "quantity": "1",
        "length_unit": "in",
        "lumber_waste_pct": "25",
        "sheet_waste_pct": "15",
        "coats": "1",
        "coverage_unit": "sq_ft",
        "part-TOTAL_FORMS": str(len(parts)),
        "part-INITIAL_FORMS": "0",
    }
    for i, part in enumerate(parts):
        for key, value in part.items():
            data[f"part-{i}-{key}"] = value
    return data


@pytest.mark.django_db
def test_the_estimate_page(admin_client, revision, wood):  # noqa: F811
    url = f"/quotes/r/{revision.pk}/estimate/wood/"
    page = admin_client.get(url).content.decode()
    assert "<legend>Cut list</legend>" in page and 'name="part-TOTAL_FORMS"' in page
    assert "Add part" in page and 'name="part-2-length"' in page  # three blank rows
    blank = {k: "" for k in ("count", "name", "length", "width", "thickness", "material")}
    shelf = _part(1, "30-1/2", "11-1/4", wood["ply"], name="shelf")
    # A blank row among them is left out.
    response = admin_client.post(url, {**_post([blank, shelf, blank]), "add": "1"})
    assert response.status_code == 302
    line = revision.lines.get()
    assert [p["name"] for p in line.inputs["parts"]] == ["shelf"]
    assert line.inputs["parts"][0]["length"] == "30.5"
    # Editing it shows its parts, and one blank row.
    page = admin_client.get(f"{url}{line.pk}/").content.decode()
    assert 'value="shelf"' in page and 'name="part-1-length"' in page
    assert 'value="30-1/2"' in page and 'value="11-1/4"' in page  # as written
    assert 'name="part-2-length"' not in page
    # A row with a problem says so beside it.
    page = admin_client.post(url, _post([{**shelf, "width": ""}])).content.decode()
    assert "Check the cut list." in page and "This field is required." in page


@pytest.mark.django_db
def test_the_api_takes_a_cut_list(admin_client, revision, wood):  # noqa: F811
    response = admin_client.post(
        f"/api/v1/quotes/{revision.pk}/estimates",
        json.dumps(
            {
                "estimator": "wood",
                "inputs": {
                    "description": "Sides",
                    "quantity": "1",
                    "length_unit": "in",
                    "lumber_waste_pct": "25",
                    "parts": [
                        {
                            "count": 2,
                            "length": "36",
                            "width": "6",
                            "material": str(wood["walnut"].pk),
                        }
                    ],
                },
            }
        ),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    assert revision.lines.get().inputs["parts"][0]["count"] == 2
