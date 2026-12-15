"""Rough estimates (FR-QUO-12, 0.12.0): "about how much would it cost?" without
the customer, job and quote workflow.

A rough estimate is priced by the same estimators as a quote, at the shop's
rates as they were when it was made, raised to the minimum charge, before tax,
and shown as a range rounded to friendly figures. It's internal: nothing is
sent. When the work goes further it becomes a quote: the customer is picked or
made, the job and its quote created, each line priced again at the quote's
rates, and the files attached to the job. When it goes no further it's closed,
with the reason.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from django.core.exceptions import ValidationError
from django.db import transaction

from trammel.core import audit, modules, numbering
from trammel.core.models import ShopRates
from trammel.core.money import round_money
from trammel.core.services import save_audited

from .estimators import ESTIMATORS, Rates
from .models import QuoteLine, QuoteSettings, RoughEstimate, RoughEstimateLine

D = Decimal
ZERO = D("0")


def _step(amount: Decimal) -> Decimal:
    """Two significant figures, and never finer than 5: $40 → 5, $587 → 10,
    $4,380 → 100, $12,345 → 1,000."""
    digits = len(str(int(amount))) if amount >= 1 else 1
    return max(D(5), D(10) ** (digits - 2))


def friendly_range(
    total: Decimal, low_pct: Decimal, high_pct: Decimal, floor: Decimal = ZERO
) -> tuple[Decimal, Decimal]:
    """The estimate less and plus the spread, the low end rounded down and the
    high end up (the high end decides the step), never under `floor` (the
    minimum charge)."""
    if total <= 0:
        return ZERO, ZERO
    low = total * (1 - D(low_pct) / 100)
    high = total * (1 + D(high_pct) / 100)
    step = _step(high)
    low = (low / step).to_integral_value(ROUND_FLOOR) * step
    high = (high / step).to_integral_value(ROUND_CEILING) * step
    return max(low, floor), max(high, floor)


def range_of(rough: RoughEstimate) -> tuple[Decimal, Decimal]:
    return friendly_range(rough.total, rough.low_pct, rough.high_pct, floor=rough.minimum_charge)


def new_rough_estimate() -> RoughEstimate:
    """An unsaved rough estimate with the shop's spread, for the form."""
    settings = QuoteSettings.load()
    return RoughEstimate(low_pct=settings.rough_low_pct, high_pct=settings.rough_high_pct)


@transaction.atomic
def create_rough_estimate(rough: RoughEstimate) -> RoughEstimate:
    rates = ShopRates.load()
    rough.labor_rate = rates.labor_hourly_rate
    rough.overhead_rate = rates.shop_overhead_rate
    rough.material_markup = rates.default_material_markup
    rough.consumables_pct = rates.consumables_allowance
    rough.minimum_charge = rates.minimum_job_charge
    rough.number = numbering.next_number("rough_estimate")
    return save_audited(rough, summary=f"Made rough estimate {rough.number}")


def update_rough_estimate(rough: RoughEstimate, *, before: dict) -> RoughEstimate:
    return save_audited(rough, before=before)


def _editable(rough: RoughEstimate) -> None:
    if not rough.is_open:
        raise ValidationError(
            f"Rough estimate {rough.number} is {rough.get_state_display().lower()}. "
            "Reopen it to change it."
        )


# -- lines -------------------------------------------------------------------------


def estimate_line(rough: RoughEstimate, key: str, data: dict) -> RoughEstimateLine:
    """Price cleaned estimator inputs at the rough estimate's rates (unsaved)."""
    estimator = ESTIMATORS[key]
    result = estimator.estimate(data, Rates.of(rough))
    return RoughEstimateLine(
        rough=rough,
        estimator=key,
        description=result.description,
        quantity=result.quantity,
        line_total=round_money(result.line_total),
        cost_total=round_money(result.cost_total),
        inputs=estimator.clean_inputs(data),
        breakdown=result.breakdown,
        split=result.split,
    )


def amount_line(rough: RoughEstimate, description: str, amount: Decimal) -> RoughEstimateLine:
    """A plain amount, for a part there's nothing to estimate with (unsaved)."""
    amount = round_money(amount)
    return RoughEstimateLine(
        rough=rough,
        description=description,
        quantity=D(1),
        line_total=amount,
        split={"other": str(amount)},
    )


@transaction.atomic
def save_line(line: RoughEstimateLine) -> RoughEstimateLine:
    rough = line.rough
    _editable(rough)
    if not line.position:
        last = rough.lines.order_by("-position").values_list("position", flat=True).first()
        line.position = (last or 0) + 10
    line.save()
    recalculate(rough)
    return line


@transaction.atomic
def duplicate_line(line: RoughEstimateLine) -> RoughEstimateLine:
    """A copy of the line just below it, to change into a variation of it."""
    rough = line.rough
    _editable(rough)
    lines = list(rough.lines.all())
    copy = RoughEstimateLine(
        rough=rough,
        estimator=line.estimator,
        description=line.description,
        quantity=line.quantity,
        line_total=line.line_total,
        cost_total=line.cost_total,
        inputs=line.inputs,
        breakdown=line.breakdown,
        split=line.split,
    )
    at = next(i for i, other in enumerate(lines) if other.pk == line.pk) + 1
    lines.insert(at, copy)
    for i, each in enumerate(lines, start=1):
        each.position = i * 10
    copy.save()
    RoughEstimateLine.objects.bulk_update([x for x in lines if x is not copy], ["position"])
    recalculate(rough)
    return copy


@transaction.atomic
def delete_line(line: RoughEstimateLine) -> None:
    rough = line.rough
    _editable(rough)
    line.delete()
    recalculate(rough)


def recalculate(rough: RoughEstimate) -> None:
    lines = list(rough.lines.all())
    rough.lines_total = sum((line.line_total for line in lines), ZERO)
    rough.cost_total = sum((line.cost_total for line in lines), ZERO)
    rough.total = max(rough.lines_total, rough.minimum_charge) if rough.lines_total else ZERO
    RoughEstimate.objects.filter(pk=rough.pk).update(
        lines_total=rough.lines_total, cost_total=rough.cost_total, total=rough.total
    )


# -- where it goes -----------------------------------------------------------------


@transaction.atomic
def close(rough: RoughEstimate, reason: str, note: str = "") -> None:
    """It went no further, and why. Kept, so it can be found again, and reopened."""
    _editable(rough)
    if reason not in RoughEstimate.CloseReason.values:
        raise ValidationError("Say why it went no further.")
    rough.state = RoughEstimate.State.CLOSED
    rough.close_reason, rough.close_note = reason, note.strip()
    rough.save(update_fields=["state", "close_reason", "close_note", "updated_at"])
    audit.record(
        "rough_estimate.close",
        rough,
        summary=f"Closed rough estimate {rough.number}: {rough.get_close_reason_display().lower()}",
        after={"reason": reason, "note": rough.close_note},
    )


@transaction.atomic
def reopen(rough: RoughEstimate) -> None:
    if rough.state != RoughEstimate.State.CLOSED:
        raise ValidationError("Only a closed rough estimate can be reopened.")
    rough.state = RoughEstimate.State.OPEN
    rough.close_reason, rough.close_note = "", ""
    rough.save(update_fields=["state", "close_reason", "close_note", "updated_at"])
    audit.record("rough_estimate.reopen", rough, summary=f"Reopened rough estimate {rough.number}")


def unquote(quote) -> None:
    """The quote a rough estimate was turned into is deleted: the rough estimate
    is open again, no longer tied to it (and the trash can purge the quote)."""
    for rough in RoughEstimate.objects.filter(quote=quote):
        rough.quote = None
        rough.state = RoughEstimate.State.OPEN
        rough.save(update_fields=["quote", "state", "updated_at"])
        audit.record(
            "rough_estimate.reopen",
            rough,
            summary=f"Reopened rough estimate {rough.number}: quote {quote.number} was deleted",
        )


@transaction.atomic
def delete_rough_estimate(rough: RoughEstimate, *, reason: str = "") -> None:
    if rough.state == RoughEstimate.State.QUOTED:
        raise ValidationError(
            "This rough estimate became a quote, so it's kept with it. It can't be deleted."
        )
    rough.delete()
    audit.record_delete(rough, reason=reason)


def _quote_line(revision, line: RoughEstimateLine) -> None:
    """The rough estimate's line on the quote, estimated again at the quote's
    rates with the materials it was made with (0.12.4). One archived since
    stays on it, and the quote shows the line to correct before it's sent
    (services.line_problems): nothing is assumed to be had. When its estimate
    no longer works at all (a material gone for good), it's carried over at
    the rough estimate's price, marked to be estimated again."""
    from . import services
    from .estimators import keep_choices

    estimator = ESTIMATORS.get(line.estimator)
    problem = "its estimator is no longer built in"
    if estimator is not None:
        form = keep_choices(estimator.form_class()(line.inputs), line.inputs)
        if form.is_valid():
            services.save_estimate(
                services.estimate_line(revision, line.estimator, form.cleaned_data)
            )
            return
        fields = [form.fields[f].label or f for f in form.errors if f in form.fields]
        problem = (
            "its " + (", ".join(str(f).lower() for f in fields) or "inputs") + " no longer hold"
        )
    services.save_line(
        QuoteLine(
            revision=revision,
            kind=QuoteLine.Kind.ADHOC,
            description=line.description,
            quantity=line.quantity,
            unit="each",
            unit_price=(line.line_total / line.quantity).quantize(D("0.0001")),
            unit_cost=(line.cost_total / line.quantity).quantize(D("0.0001")),
            attention=f"Carried over from the rough estimate at its price: {problem}. "
            "Estimate it again, or edit this line to confirm its price",
        )
    )


@transaction.atomic
def to_quote(rough: RoughEstimate, *, title: str, customer=None, new_customer: bool = False):
    """Make the job and its quote from the rough estimate. `customer` None and
    no new customer: the walk-in placeholder. Returns the quote's first revision."""
    from trammel.customers.models import Customer
    from trammel.customers.services import save_customer
    from trammel.jobs import services as jobs
    from trammel.jobs.models import Job

    from . import services

    _editable(rough)
    if new_customer:
        if not rough.asked_by:
            raise ValidationError("Give the name of who asked to make them a customer.")
        customer = save_customer(
            Customer(name=rough.asked_by, email=rough.email, phone=rough.phone), before=None
        )
    job = jobs.create_job(Job(title=title, customer=customer))
    revision = services.create_quote(job, title=title)
    revision.internal_notes = "\n\n".join(
        part for part in (f"From rough estimate {rough.number}.", rough.notes) if part
    )
    revision.save(update_fields=["internal_notes"])
    for line in rough.lines.all():
        _quote_line(revision, line)
    if modules.is_enabled("files"):
        from trammel.files import services as files

        user = audit.current_actor().user
        for link in files.attachments_for(rough):
            files.attach(link.document, job, user=user)
    rough.quote = revision.quote
    rough.state = RoughEstimate.State.QUOTED
    if customer is not None and not customer.is_placeholder:
        rough.customer = customer
    rough.save(update_fields=["quote", "state", "customer", "updated_at"])
    audit.record(
        "rough_estimate.quote",
        rough,
        summary=f"Turned rough estimate {rough.number} into quote {revision.quote.number}",
    )
    return revision
