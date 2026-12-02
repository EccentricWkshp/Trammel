from __future__ import annotations

from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from trammel.core import access, archive, audit, panels, sorting, units
from trammel.core.services import save_audited
from trammel.core.web import permission_required

from . import hooks
from .forms import MachineForm, MaterialBarcodeForm, MaterialForm, MaterialUnitForm, VendorForm
from .models import Machine, Material, MaterialBarcode, MaterialUnit, Vendor, unit_locked

#: One permission per kind covers adding, editing, archiving and deleting it:
#: machines may be the shop's call, materials staff's, vendors an admin's.
PERMS = {
    "machine": "shop.manage_machines",
    "material": "shop.manage_materials",
    "vendor": "shop.manage_vendors",
}

KINDS = {
    "machine": (Machine, MachineForm, "shop:machines"),
    "material": (Material, MaterialForm, "shop:materials"),
    "vendor": (Vendor, VendorForm, "shop:vendors"),
}


@permission_required("shop.view")
def machine_list(request):
    return render(
        request,
        "shop/machines.html",
        {
            "machines": Machine.objects.all(),
            "can_edit": access.has_perm(request.actor, PERMS["machine"]),
        },
    )


MATERIAL_SORTS = sorting.Sorts(
    {
        "name": sorting.By("Material", "name"),
        "category": sorting.By(
            "Category", sorting.in_order("category", Material.Category.values), "name"
        ),
        "vendor": sorting.By("Vendor", "vendor__name", "name"),
        "cost": sorting.By("Cost", "unit_cost", newest_first=True),
    },
    default="name",
)
VENDOR_SORTS = sorting.Sorts(
    {
        "name": sorting.By("Vendor", "name"),
        "contact": sorting.By("Contact", "contact_name", "name"),
        "lead_time": sorting.By("Lead time", "lead_time_days", "name"),
        "materials": sorting.By("Materials", "material_count", newest_first=True),
    },
    default="name",
)


@permission_required("shop.view")
def material_list(request):
    home = hooks.materials_home()
    if home != request.path:
        query = request.GET.urlencode()
        return redirect(f"{home}?{query}" if query else home)
    qs = Material.objects.select_related("vendor")
    category = request.GET.get("category", "")
    if category:
        qs = qs.filter(category=category)
    if term := request.GET.get("q", "").strip():
        qs = (
            qs.filter(name__icontains=term)
            | qs.filter(sku__icontains=term)
            | qs.filter(vendor__name__icontains=term)
        )
    qs, sort = MATERIAL_SORTS.apply(request, qs)
    return render(
        request,
        "shop/materials.html",
        {
            **sort,
            "materials": qs,
            "categories": Material.Category.choices,
            "category": category,
            "q": term,
            "can_edit": access.has_perm(request.actor, PERMS["material"]),
        },
    )


@permission_required("shop.view")
def vendor_list(request):
    qs = Vendor.objects.annotate(
        material_count=Count("materials", filter=Q(materials__deleted_at=None))
    )
    if term := request.GET.get("q", "").strip():
        qs = qs.filter(Q(name__icontains=term) | Q(contact_name__icontains=term))
    qs, sort = VENDOR_SORTS.apply(request, qs)
    return render(
        request,
        "shop/vendors.html",
        {
            "vendors": qs,
            "q": term,
            "can_edit": access.has_perm(request.actor, PERMS["vendor"]),
            **sort,
        },
    )


@permission_required("shop.view")
def material_detail(request, pk):
    material = access.get_or_404(
        request.actor,
        "shop.view",
        Material.objects.select_related("vendor").prefetch_related("conversions", "barcodes"),
        pk=pk,
    )
    can_edit = access.has_perm(request.actor, PERMS["material"])
    context = {
        **_archive_urls(request, "material", material),
        "material": material,
        "can_edit": can_edit,
        "can_costs": access.sees_material_costs(request.actor),
        # What one sheet or stick weighs, from its size and density (0.12.1).
        "piece_weight": _piece_weight(material),
        "unit_options": material.unit_choices(),
        "materials_home": hooks.materials_home(),
        **panels.tabbed(request, panels.for_object(request, material)),
    }
    if can_edit:
        context["conversion_form"] = MaterialUnitForm(material=material)
        context["barcode_form"] = MaterialBarcodeForm(material=material)
    return render(request, "shop/material_detail.html", context)


def _piece_weight(material):
    if not material.unit_is_count:
        return None
    weight = material.weight_of(1, material.unit)
    return weight.quantize(Decimal("0.01")) if weight is not None else None


def _material_tab(material) -> str:
    return f"{material.get_absolute_url()}#conversions"


@permission_required("shop.manage_materials")
@require_POST
def conversion_add(request, pk):
    material = access.get_or_404(request.actor, PERMS["material"], Material.objects.all(), pk=pk)
    form = MaterialUnitForm(request.POST, material=material)
    if form.is_valid():
        row = form.save()
        audit.record("material.conversion", material, summary=f"{material}: {row}")
        messages.success(request, f"Added {row}.")
    else:
        messages.error(request, " ".join(e for errs in form.errors.values() for e in errs))
    return redirect(_material_tab(material))


@permission_required("shop.manage_materials")
@require_POST
def conversion_delete(request, pk, row_pk):
    material = access.get_or_404(request.actor, PERMS["material"], Material.objects.all(), pk=pk)
    row = get_object_or_404(MaterialUnit, pk=row_pk, material=material)
    label = str(row)
    row.delete()
    audit.record("material.conversion_delete", material, summary=f"{material}: removed {label}")
    messages.success(request, f"Removed {label}.")
    cleared = material.drop_unconvertible_defaults()
    if cleared:
        messages.info(request, f"It's no longer {' or '.join(cleared)} that unit by default.")
    return redirect(_material_tab(material))


@permission_required("shop.manage_materials")
def stock_unit(request, pk):
    """Change stock unit (0.11.4): pick the unit, say how it relates to the old
    one, see what it does, then confirm."""
    from . import stock_unit as su

    material = access.get_or_404(
        request.actor,
        PERMS["material"],
        Material.objects.prefetch_related("conversions"),
        pk=pk,
    )
    for perm in sorted(hooks.unit_change_permissions(material)):
        access.require(request.actor, perm)
    data = request.POST if request.method == "POST" else request.GET
    new_unit = data.get("unit", "")
    if new_unit and new_unit not in units.UNITS:
        new_unit = ""
    known = su.suggested(material, new_unit) if new_unit else None
    fixed = bool(new_unit) and units.compatible(material.unit, new_unit)
    old_q = data.get("old_quantity") or (known[0] if known else "1")
    new_q = data.get("new_quantity") or (known[1] if known else "")
    if request.method == "POST":
        try:
            change = su.change_stock_unit(
                material,
                new_unit,
                old_quantity=None if fixed else old_q,
                new_quantity=None if fixed else new_q,
                user=request.user,
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(
                request,
                f"{material.name} is counted in {units.get(new_unit).label} from now on "
                f"({change.label}).",
            )
            return redirect(material.get_absolute_url())
    return render(
        request,
        "shop/stock_unit.html",
        {
            "material": material,
            "choices": su.choices(material),
            "new_unit": new_unit,
            "new_label": units.get(new_unit).label if new_unit else "",
            "old_label": units.get(material.unit).label,
            "old_quantity": old_q,
            "new_quantity": new_q,
            "fixed": fixed,
            "locked": unit_locked(material),
            "materials_home": hooks.materials_home(),
        },
    )


@permission_required("shop.manage_materials")
@require_POST
def barcode_add(request, pk):
    material = access.get_or_404(request.actor, PERMS["material"], Material.objects.all(), pk=pk)
    form = MaterialBarcodeForm(request.POST, material=material)
    if form.is_valid():
        row = form.save()
        audit.record("material.barcode", material, summary=f"{material}: barcode {row.code}")
        messages.success(request, f"Added barcode {row.code}.")
    else:
        messages.error(request, " ".join(e for errs in form.errors.values() for e in errs))
    return redirect(_material_tab(material))


@permission_required("shop.manage_materials")
@require_POST
def barcode_delete(request, pk, row_pk):
    material = access.get_or_404(request.actor, PERMS["material"], Material.objects.all(), pk=pk)
    row = get_object_or_404(MaterialBarcode, pk=row_pk, material=material)
    code = row.code
    row.delete()
    audit.record("material.barcode_delete", material, summary=f"{material}: removed {code}")
    messages.success(request, f"Removed barcode {code}.")
    return redirect(_material_tab(material))


@login_required
def edit(request, kind, pk=None):
    if kind not in KINDS:
        raise Http404
    access.require(request.actor, PERMS[kind])
    model, form_class, back = KINDS[kind]
    if model is Material and pk is None and request.method == "GET":
        # While stock is on, a new material is added with its stock details.
        target = hooks.add_material_url()
        if target != request.path:
            query = request.GET.urlencode()
            return redirect(f"{target}?{query}" if query else target)
    obj = (
        access.get_or_404(request.actor, PERMS[kind], model.objects.all(), pk=pk) if pk else model()
    )
    before = audit.snapshot(obj) if pk else None
    initial = {"vendor": request.GET.get("vendor")} if kind == "material" and not pk else None
    form = form_class(request.POST or None, instance=obj, initial=initial)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        if model is Machine and "use_suggested" in request.POST:
            suggested = obj.rate_breakdown().suggested
            if suggested:
                obj.hourly_rate = suggested
            save_audited(obj, before=before)
            messages.success(request, f"{obj} now charges {suggested} an hour.")
            return redirect(obj)
        save_audited(obj, before=before)
        messages.success(request, f"{obj} saved.")
        return redirect(obj if model is Material else back)
    noun = model._meta.verbose_name
    context = {
        "form": form,
        "title": f"Edit {obj}" if pk else f"Add {noun}",
        "back": back,
        "obj": obj,
        **(_archive_urls(request, kind, obj) if pk else {}),
    }
    if model is Material:
        context["back_url"] = obj.get_absolute_url() if pk else hooks.materials_home()
    if model is Machine:
        from trammel.core.models import ShopRates

        from .rates import PRESETS

        context |= {
            "breakdown": obj.rate_breakdown(),
            "electricity_rate": ShopRates.load().electricity_rate,
            "presets": PRESETS,
            # Groups already named, to pick from (the schedule matches them by name).
            "machine_groups": sorted(
                {g for g in Machine.objects.exclude(group="").values_list("group", flat=True)},
                key=str.casefold,
            ),
        }
        return render(request, "shop/machine_form.html", context)
    if model is Vendor and pk:
        context["materials"] = obj.materials.all()
    return render(request, f"shop/{kind}_form.html", context)


def _archive_urls(request, kind, obj) -> dict:
    return {
        "archive_url": reverse("shop:archive", args=[kind, obj.pk]),
        "delete_url": reverse("shop:delete", args=[kind, obj.pk])
        if access.has_perm(request.actor, PERMS[kind])
        else "",
    }


def _get(request, kind, pk, perm):
    if kind not in KINDS:
        raise Http404
    return access.get_or_404(request.actor, perm, KINDS[kind][0].objects.all(), pk=pk)


@login_required
@require_POST
def archive_record(request, kind, pk):
    """Archive or bring back a machine, material or vendor."""
    if kind not in KINDS:
        raise Http404
    access.require(request.actor, PERMS[kind])
    return archive.archive_view(request, _get(request, kind, pk, PERMS[kind]))


@login_required
def delete_record(request, kind, pk):
    if kind not in KINDS:
        raise Http404
    access.require(request.actor, PERMS[kind])
    obj = _get(request, kind, pk, PERMS[kind])
    done = hooks.materials_home() if kind == "material" else reverse(KINDS[kind][2])
    parts = {"material": "its units, barcodes and stock settings"}.get(kind, "")
    return archive.delete_view(
        request,
        obj,
        archive_url=reverse("shop:archive", args=[kind, pk]),
        done_url=done,
        parts=parts,
    )
