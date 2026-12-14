"""Rough estimate pages (FR-QUO-12, 0.12.0)."""

from __future__ import annotations

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from trammel.core import access, audit, sorting
from trammel.core.web import paginate, permission_required

from . import from_files, hooks
from . import rough as service
from .estimators import ESTIMATORS, is_offered, keep_choices, offered
from .forms import AmountLineForm, CloseRoughForm, RoughEstimateForm, RoughQuoteForm
from .models import RoughEstimate, RoughEstimateLine

VIEW, MANAGE = "quotes.view_rough_estimates", "quotes.rough_estimates"

SORTS = sorting.Sorts(
    {
        "number": sorting.By("Number", "number"),
        "who": sorting.By("Who asked", "asked_by"),
        "total": sorting.By("Estimate", "total", newest_first=True),
        "created": sorting.By("Date made", "created_at", newest_first=True),
    },
    default="created",
)


def _get(request, pk, perm=VIEW) -> RoughEstimate:
    return access.get_or_404(
        request.actor, perm, RoughEstimate.objects.select_related("customer", "quote"), pk=pk
    )


class _Redirect(Exception):
    def __init__(self, target):
        self.target = target


def _open(request, pk) -> RoughEstimate:
    rough = _get(request, pk, MANAGE)
    if not rough.is_open:
        messages.error(
            request,
            f"This rough estimate is {rough.get_state_display().lower()}. Reopen it to change it.",
        )
        raise _Redirect(rough)
    return rough


def _handles_redirect(view):
    def wrapped(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except _Redirect as r:
            return redirect(r.target)

    wrapped.__name__ = view.__name__
    return wrapped


@permission_required(VIEW)
def rough_list(request):
    qs = RoughEstimate.objects.select_related("customer", "quote")
    state = request.GET.get("state", "")
    if state in RoughEstimate.State.values:
        qs = qs.filter(state=state)
    if term := request.GET.get("q", "").strip():
        qs = (
            qs.filter(number__icontains=term)
            | qs.filter(title__icontains=term)
            | qs.filter(asked_by__icontains=term)
            | qs.filter(customer__name__icontains=term)
        )
    qs, sort = SORTS.apply(request, qs)
    params = request.GET.copy()
    params.pop("page", None)
    return render(
        request,
        "quotes/rough/list.html",
        {
            "page": paginate(request, qs),
            "state": state,
            "states": RoughEstimate.State.choices,
            "q": request.GET.get("q", ""),
            "query": params.urlencode(),
            **sort,
        },
    )


@permission_required(MANAGE)
def rough_new(request):
    form = RoughEstimateForm(request.POST or None, instance=service.new_rough_estimate())
    if request.method == "POST" and form.is_valid():
        rough = service.create_rough_estimate(form.instance)
        messages.success(request, f"Rough estimate {rough.number} made. Now price it.")
        return redirect(rough)
    return render(request, "quotes/rough/form.html", {"form": form})


@permission_required(MANAGE)
@_handles_redirect
def rough_edit(request, pk):
    rough = _open(request, pk)
    before = audit.snapshot(rough)
    form = RoughEstimateForm(request.POST or None, instance=rough)
    if request.method == "POST" and form.is_valid():
        service.update_rough_estimate(form.instance, before=before)
        messages.success(request, "Rough estimate saved.")
        return redirect(rough)
    return render(request, "quotes/rough/form.html", {"form": form, "rough": rough})


@permission_required(VIEW)
def rough_detail(request, pk):
    rough = _get(request, pk)
    actor = request.actor
    can_manage = access.has_perm(actor, MANAGE)
    can_edit = rough.is_open and can_manage
    low, high = rough.range
    lines = list(rough.lines.all())
    # Whether its materials are in stock (0.13.0), while it's open.
    stock = hooks.check_stock(request, lines, rough=rough) if rough.is_open else None
    return render(
        request,
        "quotes/rough/detail.html",
        {
            "rough": rough,
            "lines": lines,
            "stock": stock,
            "low": low,
            "high": high,
            "estimators": offered(),
            "can_edit": can_edit,
            "can_manage": can_manage,
            "can_quote": can_edit
            and all(access.has_perm(actor, p) for p in ("quotes.create", "jobs.create")),
            "can_costs": access.has_perm(actor, "core.see_costs"),
            "close_form": CloseRoughForm() if can_edit else None,
        },
    )


@permission_required(MANAGE)
@_handles_redirect
def rough_estimator(request, pk, key, line_pk=None):
    rough = _open(request, pk)
    estimator = ESTIMATORS.get(key)
    if estimator is None:
        raise Http404
    line = get_object_or_404(rough.lines, pk=line_pk) if line_pk else None
    if line is None and not is_offered(key):
        raise Http404  # turned off in Quote settings; its old lines still edit
    # Filled in from one of its files, when one's chosen (0.12.1).
    picked = from_files.offer(request, estimator, rough)
    initial = picked.initial or (line.inputs if line else None)
    form = estimator.form_class()(request.POST or None, initial=initial)
    keep_choices(form, line.inputs if line else None)
    preview = None
    if request.method == "POST" and form.is_valid():
        built = service.estimate_line(rough, key, form.cleaned_data)
        if "add" in request.POST:
            if line is not None:
                built.pk, built.position = line.pk, line.position
                built._state.adding = False
            service.save_line(built)
            messages.success(request, f"{built.description} added.")
            return redirect(rough)
        preview = built
    return render(
        request,
        "quotes/rough/estimate.html",
        {
            "form": form,
            "estimator": estimator,
            "rough": rough,
            "line": line,
            "preview": preview,
            "can_costs": access.has_perm(request.actor, "core.see_costs"),
            "from_file": picked,
        },
    )


@permission_required(MANAGE)
@_handles_redirect
def rough_amount(request, pk, line_pk=None):
    rough = _open(request, pk)
    line = get_object_or_404(rough.lines, pk=line_pk, estimator="") if line_pk else None
    initial = {"description": line.description, "amount": line.line_total} if line else None
    form = AmountLineForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        built = service.amount_line(
            rough, form.cleaned_data["description"], form.cleaned_data["amount"]
        )
        if line is not None:
            built.pk, built.position = line.pk, line.position
            built._state.adding = False
        service.save_line(built)
        return redirect(rough)
    return render(request, "quotes/rough/amount.html", {"form": form, "rough": rough, "line": line})


@permission_required(MANAGE)
@require_POST
@_handles_redirect
def rough_line_duplicate(request, pk, line_pk):
    rough = _open(request, pk)
    copy = service.duplicate_line(get_object_or_404(RoughEstimateLine, pk=line_pk, rough=rough))
    messages.success(request, f"{copy.description} duplicated: the copy is just below it.")
    return redirect(rough)


@permission_required(MANAGE)
@require_POST
@_handles_redirect
def rough_line_delete(request, pk, line_pk):
    rough = _open(request, pk)
    service.delete_line(get_object_or_404(RoughEstimateLine, pk=line_pk, rough=rough))
    return redirect(rough)


@permission_required(MANAGE)
@require_POST
def rough_state(request, pk, action):
    rough = _get(request, pk, MANAGE)
    try:
        if action == "close":
            form = CloseRoughForm(request.POST)
            if not form.is_valid():
                messages.error(request, "Say why it went no further.")
                return redirect(rough)
            service.close(rough, form.cleaned_data["reason"], form.cleaned_data["note"])
            messages.success(request, f"Rough estimate {rough.number} closed.")
        elif action == "reopen":
            service.reopen(rough)
            messages.success(request, f"Rough estimate {rough.number} reopened.")
        elif action == "delete":
            service.delete_rough_estimate(rough, reason=request.POST.get("reason", ""))
            messages.success(request, f"Rough estimate {rough.number} deleted.")
            return redirect("quotes:rough_estimates")
        else:
            raise Http404
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    return redirect(rough)


@permission_required(MANAGE)
@_handles_redirect
def rough_quote(request, pk):
    rough = _open(request, pk)
    actor = request.actor
    if not (access.has_perm(actor, "quotes.create") and access.has_perm(actor, "jobs.create")):
        raise PermissionDenied
    form = RoughQuoteForm(
        request.POST or None,
        rough=rough,
        can_create_customer=access.has_perm(actor, "customers.create"),
        initial={"title": rough.title, "customer": rough.customer_id},
    )
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        try:
            revision = service.to_quote(
                rough,
                title=d["title"],
                customer=d["customer"],
                new_customer=d.get("new_customer", False),
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(
                request, f"Quote {revision.quote.number} made from rough estimate {rough.number}."
            )
            return redirect(revision)
    return render(request, "quotes/rough/quote.html", {"form": form, "rough": rough})
