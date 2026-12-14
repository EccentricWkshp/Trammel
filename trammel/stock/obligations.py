"""What work needs from stock, and whether it's there (0.13.0).

Stock is promised in the order work gets done. **Committed** work comes first,
in the schedule's queue (scheduling.queue: priority, then promised and due
dates, then the moves made in the queue): each active work order's planned
materials not yet used, and each approved quote or change order not yet on a
work order. What's on hand, then what's on order, goes to each in turn.

A rough estimate or a quote not yet approved is **not** committed: it takes no
stock from anything else's count. To say whether its own needs are covered, it
is placed after the committed work of its priority or higher, so a rush quote
goes ahead of normal work and can use stock committed to it (and the work it
would leave short is named). Other sent quotes and open rough estimates needing
the same material are shown for information.

Only materials tracked in stock are counted. A need is in the material's stock
unit: an area of sheet goods is a fraction of a sheet, not rounded up, since
parts from several lines share sheets. Remnants count as on hand; one set aside
for a work order's planned material (RemnantHold) counts toward that need first
and is no one else's.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from trammel.core import units

from .models import RemnantHold, StockItem, StockLot

ZERO = Decimal("0")
_FAR = dt.date.max


# ---------------------------------------------------------------------------
# What a line needs
# ---------------------------------------------------------------------------


@dataclass
class Need:
    """A material a line needs: how much in the stock unit (None if not known,
    or not convertible), and as the line says it."""

    material_id: str
    quantity: Decimal | None
    said: tuple[Decimal | None, str] = (None, "")


def line_needs(line, materials: dict) -> list[Need]:
    """What a quote line or rough estimate line needs, for the whole line:
    a material line's quantity; an estimate's material rows (already for every
    piece, waste included); a product's bill of materials times the quantity.
    `materials` maps material ids to tracked materials; others are left out."""
    out: list[Need] = []
    for material_id, qty, unit in _rows(line):
        material = materials.get(material_id)
        if material is None:
            continue
        out.append(Need(material_id, _to_stock(material, qty, unit), (qty, unit)))
    return out


def _rows(line) -> list[tuple[str, Decimal | None, str]]:
    kind = getattr(line, "kind", "")
    material_id = getattr(line, "material_id", None)
    if kind == "material":
        return [(str(material_id), line.quantity, line.unit)] if material_id else []
    if kind == "rush" or line.line_total < 0:
        return []  # a fee, or a credit for removed scope, is not work
    product = getattr(line, "product", None) if getattr(line, "product_id", None) else None
    if product is not None:
        if product.kind == "resold":
            return []  # bought in and handed over, not made from stock
        return [
            (str(part.material_id), part.quantity * line.quantity, part.unit)
            for part in product.bom_lines.all()
        ]
    rows = [
        (
            str(r["material"]),
            Decimal(r["quantity"]) if r.get("quantity") else None,
            r.get("unit") or "",
        )
        for r in line.breakdown or []
        if r.get("category") == "materials" and r.get("material")
    ]
    if rows:
        return rows
    # Lines estimated before rows carried the material (0.2.x and earlier).
    legacy = material_id or (line.inputs or {}).get("material")
    return [(str(legacy), None, "")] if legacy else []


def _to_stock(material, qty, unit: str) -> Decimal | None:
    if qty is None:
        return None
    try:
        return material.to_stock(qty, unit or material.unit)
    except units.IncompatibleUnits, ArithmeticError, ValueError:
        return None


def _tracked(material_ids) -> dict:
    """Tracked materials among `material_ids`: {id: material}."""
    items = StockItem.objects.filter(material_id__in=list(material_ids), tracked=True)
    return {str(i.material_id): i.material for i in items.select_related("material")}


# ---------------------------------------------------------------------------
# Committed work, in the order it gets stock
# ---------------------------------------------------------------------------


WORK_ORDER = "work_order"
QUOTE_REVISION = "quote_revision"
ROUGH_ESTIMATE = "rough_estimate"


@dataclass(frozen=True)
class Work:
    """Which piece of work: a work order, a quote revision or a rough estimate
    (0.13.1, for the API)."""

    kind: str
    id: str
    label: str


@dataclass
class Claim:
    """Work that needs stock: its place in line and what it needs, net of any
    remnant set aside for it."""

    key: tuple
    label: str
    url: str
    rush: bool = False
    #: Which work it is; None for the quote or estimate being checked.
    ref: Work | None = None
    needs: dict = field(default_factory=dict)  # material id → Decimal, stock unit
    unknown: set = field(default_factory=set)  # material ids needed in unknown amounts
    held: dict = field(default_factory=dict)  # material id → remnant set aside
    work_order: object = None
    #: Per planned material: (material id, its need), for a work order's notes.
    planned: list = field(default_factory=list)


def _key(priority: int, promised, due, created, pk) -> tuple:
    return (-priority, promised or _FAR, due or _FAR, created, str(pk))


def committed() -> list[Claim]:
    """Committed work, in the order it gets stock: the queue's work orders, with
    waiting ones and approved quotes not yet on a work order placed among them
    by priority and dates."""
    from trammel.workorders.models import ACTIVE, WorkOrder
    from trammel.workorders.scheduling import queue

    order = queue()
    queued = {wo.pk for wo in order}
    others = list(
        WorkOrder.objects.filter(status__in=ACTIVE).exclude(pk__in=queued).select_related("job")
    )
    claims = _work_order_claims(order + others)
    base = [claims[wo.pk] for wo in order]
    extras = [claims[wo.pk] for wo in others] + _approved_claims()
    for claim in sorted(extras, key=lambda c: c.key):
        at = next((n for n, other in enumerate(base) if other.key > claim.key), len(base))
        base.insert(at, claim)
    return base


def _work_order_claims(work_orders) -> dict:
    from trammel.jobs.models import Priority
    from trammel.workorders.models import MaterialUsage, PlannedMaterial

    ids = [wo.pk for wo in work_orders]
    planned = list(
        PlannedMaterial.objects.filter(
            work_order_id__in=ids, material__isnull=False
        ).select_related("material")
    )
    used = list(
        MaterialUsage.objects.filter(work_order_id__in=ids, material__isnull=False).select_related(
            "material"
        )
    )
    materials = _tracked({str(p.material_id) for p in planned})
    holds = _holds(planned)
    claims = {}
    for wo in work_orders:
        job = wo.job
        claims[wo.pk] = Claim(
            key=_key(job.priority, job.promised_date, job.due_date, wo.created_at, wo.pk),
            label=wo.number,
            url=wo.get_absolute_url(),
            rush=job.priority == Priority.RUSH,
            work_order=wo,
            ref=Work(WORK_ORDER, str(wo.pk), wo.number),
        )
    planned_total: dict = {}
    for p in planned:
        material_id = str(p.material_id)
        if material_id not in materials:
            continue
        claim = claims[p.work_order_id]
        qty = _to_stock(materials[material_id], p.quantity, p.unit)
        claim.planned.append((p, material_id, qty))
        if qty is None:
            if p.used_at is None:
                claim.unknown.add(material_id)
            continue
        key = (p.work_order_id, material_id)
        planned_total[key] = planned_total.get(key, ZERO) + qty
    used_total: dict = {}
    for u in used:
        material_id = str(u.material_id)
        if material_id not in materials:
            continue
        qty = _to_stock(materials[material_id], u.quantity, u.unit) or ZERO
        key = (u.work_order_id, material_id)
        used_total[key] = used_total.get(key, ZERO) + qty
    # What's still to be used: planned less used, whether it was recorded as
    # planned or by hand.
    for (wo_id, material_id), qty in planned_total.items():
        left = qty - used_total.get((wo_id, material_id), ZERO)
        if left > 0:
            claims[wo_id].needs[material_id] = left
    for hold in holds:
        claim = claims[hold.planned.work_order_id]
        material_id = str(hold.lot.item.material_id)
        claim.held[material_id] = claim.held.get(material_id, ZERO) + hold.lot.qty_on_hand
    return claims


def _holds(planned) -> list:
    """Remnants set aside for these planned materials that still count: the
    piece is still there and the planned material isn't recorded yet."""
    ids = [p.pk for p in planned if p.used_at is None]
    return list(
        RemnantHold.objects.filter(planned_id__in=ids, lot__qty_on_hand__gt=0).select_related(
            "lot__item", "planned"
        )
    )


def _approved_claims() -> list[Claim]:
    """Approved quotes not yet made into a work order, and approved change orders
    not yet added to one, on jobs still going ahead."""
    from trammel.jobs.models import Priority
    from trammel.jobs.models import Status as JobStatus
    from trammel.quotes.models import QuoteRevision, Status
    from trammel.workorders.models import Operation, WorkOrder

    done = (
        JobStatus.COMPLETED,
        JobStatus.CLOSED,
        JobStatus.CANCELLED,
        JobStatus.DECLINED,
    )
    revisions = list(
        QuoteRevision.objects.filter(status=Status.APPROVED, quote__deleted_at__isnull=True)
        .exclude(quote__job__status__in=done)
        .select_related("quote__job")
    )
    if not revisions:
        return []
    ids = [r.pk for r in revisions]
    on_work = set(
        WorkOrder.objects.filter(source_revision_id__in=ids).values_list(
            "source_revision_id", flat=True
        )
    ) | set(
        Operation.objects.filter(source_revision_id__in=ids).values_list(
            "source_revision_id", flat=True
        )
    )
    revisions = [r for r in revisions if r.pk not in on_work]
    claims = []
    for revision in revisions:
        job = revision.quote.job
        label = f"{revision.quote.number} rev {revision.number}"
        claim = Claim(
            key=_key(
                job.priority, job.promised_date, job.due_date, revision.created_at, revision.pk
            ),
            label=label,
            url=revision.get_absolute_url(),
            rush=job.priority == Priority.RUSH,
            ref=Work(QUOTE_REVISION, str(revision.pk), label),
        )
        _add_lines(claim, list(revision.included_lines().select_related("product")))
        claims.append(claim)
    return claims


def _add_lines(claim: Claim, lines) -> dict:
    """Add the lines' needs to `claim`; returns {line pk: [Need]}."""
    ids = {material_id for line in lines for material_id, _, _ in _rows(line)}
    materials = _tracked(ids)
    per_line = {}
    for line in lines:
        needs = line_needs(line, materials)
        per_line[line.pk] = needs
        for need in needs:
            if need.quantity is None:
                claim.unknown.add(need.material_id)
            else:
                claim.needs[need.material_id] = (
                    claim.needs.get(need.material_id, ZERO) + need.quantity
                )
    return per_line


# ---------------------------------------------------------------------------
# Stock, and what's coming
# ---------------------------------------------------------------------------


@dataclass
class Supply:
    material: object
    item: StockItem
    on_hand: Decimal  # every lot, remnants included, less remnants set aside
    on_order: Decimal
    expected: dt.date | None
    remnants: list  # (lot, set aside for whom or "") of the free remnants first


def supply(material_ids) -> dict:
    from . import hooks

    items = {
        str(i.material_id): i
        for i in StockItem.objects.filter(
            material_id__in=list(material_ids), tracked=True
        ).select_related("material")
    }
    if not items:
        return {}
    lots = StockLot.objects.filter(item__in=items.values(), qty_on_hand__gt=0).select_related(
        "item", "location"
    )
    held = {
        h.lot_id: h
        for h in RemnantHold.objects.filter(
            lot__item__in=items.values(), lot__qty_on_hand__gt=0, planned__used_at__isnull=True
        ).select_related("planned__work_order")
    }
    out = {
        material_id: Supply(item.material, item, ZERO, ZERO, None, [])
        for material_id, item in items.items()
    }
    for lot in lots:
        s = out[str(lot.item.material_id)]
        hold = held.get(lot.pk)
        if hold is not None and hold.planned.work_order.is_active:
            s.remnants.append((lot, hold.planned.work_order.number))
            continue
        s.on_hand += lot.qty_on_hand
        if lot.is_remnant:
            s.remnants.append((lot, ""))
    ordered = hooks.ordered([i.pk for i in items.values()])
    expected = hooks.expected([i.pk for i in items.values()])
    for s in out.values():
        s.on_order = ordered.get(s.item.pk, ZERO)
        s.expected = expected.get(s.item.pk)
        s.remnants.sort(key=lambda r: (r[1] != "", r[0].qty_on_hand))
    return out


# ---------------------------------------------------------------------------
# Whether a need is covered
# ---------------------------------------------------------------------------

COVERED = "covered"  # in stock, after the work ahead of it
ARRIVING = "arriving"  # covered once what's on order comes in
SHORT = "short"  # not covered even then
UNKNOWN = "unknown"  # needed, but how much isn't known


@dataclass
class Standing:
    """One material for one piece of work."""

    material: object
    need: Decimal | None
    on_hand: Decimal
    ahead: Decimal  # needed by work ahead of it
    ahead_work: list  # [Work], first in line first
    on_order: Decimal
    expected: dt.date | None
    state: str
    short: Decimal = ZERO
    #: Work behind it this would leave short: it takes stock committed to them.
    takes_from_work: list = field(default_factory=list)
    held: Decimal = ZERO  # remnant set aside for it
    remnants: list = field(default_factory=list)
    quoted: Decimal = ZERO  # also on other sent quotes and open rough estimates
    quoted_work: list = field(default_factory=list)

    @property
    def ahead_labels(self) -> list[str]:
        return [w.label for w in self.ahead_work]

    @property
    def takes_from(self) -> list[str]:
        return [w.label for w in self.takes_from_work]

    @property
    def quoted_labels(self) -> list[str]:
        return [w.label for w in self.quoted_work]

    @property
    def available(self) -> Decimal:
        return max(self.on_hand - self.ahead, ZERO)

    def fmt(self, value: Decimal | None) -> str:
        from .services import fmt

        return "" if value is None else fmt(value, self.material.unit)


def stand(claim: Claim, at: int, claims: list[Claim], supplies: dict) -> dict:
    """{material id: Standing} for `claim`, placed at index `at` of `claims`
    (the committed work, in order; `claim` itself is not in it)."""
    out = {}
    for material_id in sorted(set(claim.needs) | claim.unknown | set(claim.held)):
        s = supplies.get(material_id)
        if s is None:
            continue
        ahead, work = ZERO, []
        for other in claims[:at]:
            qty = max(other.needs.get(material_id, ZERO) - other.held.get(material_id, ZERO), ZERO)
            if qty > 0:
                ahead += qty
                work.append(other.ref)
        held = claim.held.get(material_id, ZERO)
        need = claim.needs.get(material_id)
        standing = Standing(
            material=s.material,
            need=need,
            on_hand=s.on_hand,
            ahead=ahead,
            ahead_work=work,
            on_order=s.on_order,
            expected=s.expected,
            state=COVERED,
            held=held,
            remnants=[r for r in s.remnants if r[1] == ""],
        )
        if need is None:
            standing.state = UNKNOWN if material_id in claim.unknown else COVERED
            out[material_id] = standing
            continue
        rest = max(need - held, ZERO)
        here = s.on_hand - ahead
        if rest <= here:
            standing.state = COVERED
        elif rest <= here + s.on_order:
            standing.state = ARRIVING
        else:
            standing.state = SHORT
            standing.short = rest - max(here, ZERO) - s.on_order
        # Work behind it that this would leave short, when it goes ahead of
        # committed work (a rush job before others).
        if standing.state != SHORT and rest > 0:
            left = here + s.on_order - rest
            for other in claims[at:]:
                qty = max(
                    other.needs.get(material_id, ZERO) - other.held.get(material_id, ZERO), ZERO
                )
                if qty <= 0:
                    continue
                if left < qty <= left + rest:
                    standing.takes_from_work.append(other.ref)
                left -= qty
        out[material_id] = standing
    return out


def _place(claim: Claim, claims: list[Claim]) -> int:
    """Where uncommitted work goes: after committed work of its priority or
    higher, ahead of anything lower."""
    return next((n for n, other in enumerate(claims) if other.key[0] > claim.key[0]), len(claims))


def _also_quoted(material_ids, *, revision=None, rough=None) -> dict:
    """{material id: (quantity, [Work])} on other sent quotes and open rough
    estimates. Shown, never taken off what's available."""
    from trammel.quotes.models import QuoteRevision, RoughEstimate, Status

    out: dict = {}
    if not material_ids:
        return out
    revisions = QuoteRevision.objects.filter(
        status=Status.SENT, quote__deleted_at__isnull=True
    ).select_related("quote")
    if revision is not None:
        revisions = revisions.exclude(quote_id=revision.quote_id)
    roughs = RoughEstimate.objects.filter(state=RoughEstimate.State.OPEN)
    if rough is not None:
        roughs = roughs.exclude(pk=rough.pk)
    sources = [
        (
            Work(QUOTE_REVISION, str(r.pk), f"{r.quote.number} rev {r.number}"),
            list(r.included_lines()),
        )
        for r in revisions
    ]
    sources += [(Work(ROUGH_ESTIMATE, str(r.pk), r.number), list(r.lines.all())) for r in roughs]
    for ref, lines in sources:
        claim = Claim(key=(), label=ref.label, url="", ref=ref)
        _add_lines(claim, lines)
        for material_id, qty in claim.needs.items():
            if material_id in material_ids:
                total, work = out.get(material_id, (ZERO, []))
                out[material_id] = (total + qty, [*work, ref])
    return out


# ---------------------------------------------------------------------------
# A rough estimate's, a quote's or a work order's materials
# ---------------------------------------------------------------------------


@dataclass
class Check:
    """A piece of work's materials: per line, what it needs; per material, how
    it stands."""

    lines: dict  # line pk → [Need]
    standings: dict  # material id → Standing

    @property
    def short(self) -> list[Standing]:
        return [s for s in self.standings.values() if s.state == SHORT]

    @property
    def worst(self) -> str:
        states = {s.state for s in self.standings.values()}
        for state in (SHORT, ARRIVING, UNKNOWN):
            if state in states:
                return state
        return COVERED


def check_document(lines, *, revision=None, rough=None, rush: bool = False) -> Check | None:
    """How a quote revision's or rough estimate's lines stand against stock, or
    None when none of them uses a tracked material."""
    from trammel.jobs.models import Priority

    priority = Priority.NORMAL
    if revision is not None:
        priority = revision.quote.job.priority
    if rush:
        priority = Priority.RUSH
    claim = Claim(key=(-priority,), label="this", url="")
    per_line = _add_lines(claim, lines)
    if not claim.needs and not claim.unknown:
        return None
    claims = committed()
    supplies = supply(set(claim.needs) | claim.unknown)
    standings = stand(claim, _place(claim, claims), claims, supplies)
    quoted = _also_quoted(set(standings), revision=revision, rough=rough)
    for material_id, (qty, work) in quoted.items():
        standings[material_id].quoted, standings[material_id].quoted_work = qty, work
    return Check(lines=per_line, standings=standings)


def has_rush_fee(lines) -> bool:
    """A quote with an included rush fee line becomes a Rush job when approved,
    so it's checked as rush."""
    return any(
        getattr(line, "kind", "") == "rush" and getattr(line, "included", False) for line in lines
    )


def check_revision(revision) -> tuple[list, Check | None]:
    """A quote revision's lines (every line, options too, as its page shows
    them) and how they stand."""
    lines = list(revision.lines.select_related("product", "material"))
    return lines, check_document(lines, revision=revision, rush=has_rush_fee(lines))


def check_rough(rough) -> tuple[list, Check | None]:
    lines = list(rough.lines.all())
    return lines, check_document(lines, rough=rough)


def check_work_order(wo) -> dict:
    """{planned material pk: Standing} for an active work order's planned
    materials, at its place in line. Empty for one no longer active."""
    if not wo.is_active:
        return {}
    claims = committed()
    at = next(
        (n for n, c in enumerate(claims) if c.work_order is not None and c.work_order.pk == wo.pk),
        None,
    )
    if at is None:
        return {}
    claim = claims[at]
    supplies = supply(set(claim.needs) | claim.unknown | set(claim.held))
    standings = stand(claim, at, claims[:at] + claims[at + 1 :], supplies)
    return {p.pk: standings.get(material_id) for p, material_id, _ in claim.planned}


# ---------------------------------------------------------------------------
# Across all committed work: what's short
# ---------------------------------------------------------------------------


@dataclass
class Shortfall:
    material: object
    item: StockItem
    needed: Decimal  # by committed work
    on_hand: Decimal
    on_order: Decimal
    expected: dt.date | None
    short: Decimal  # beyond what's on hand and on order
    work: list  # [Work] left short, first in line first

    @property
    def labels(self) -> list[str]:
        return [w.label for w in self.work]


def shortfalls() -> list[Shortfall]:
    """Tracked materials committed work needs more of than is on hand and on
    order, with the work left short."""
    claims = committed()
    ids = {m for c in claims for m in c.needs}
    supplies = supply(ids)
    out = []
    for material_id, s in supplies.items():
        left = s.on_hand + s.on_order
        needed, work = ZERO, []
        for claim in claims:
            qty = max(claim.needs.get(material_id, ZERO) - claim.held.get(material_id, ZERO), ZERO)
            if qty <= 0:
                continue
            needed += qty
            if qty > left:
                work.append(claim.ref)
            left -= qty
        if left < 0:
            out.append(
                Shortfall(
                    material=s.material,
                    item=s.item,
                    needed=needed,
                    on_hand=s.on_hand,
                    on_order=s.on_order,
                    expected=s.expected,
                    short=-left,
                    work=work,
                )
            )
    return sorted(out, key=lambda f: f.material.name.lower())


def work_order_shortfall(wo) -> dict:
    """{stock item: quantity} a work order is short of, in the stock unit:
    what to order for it."""
    out = {}
    for standing in check_work_order(wo).values():
        if standing is not None and standing.state == SHORT and standing.short > 0:
            item = standing.material.stock
            out[item] = max(out.get(item, ZERO), standing.short)
    return out
