"""Checks other modules add to work order transitions (time tracking: no running timers)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

_checks: dict[str, list[Callable]] = defaultdict(list)


def check(target: str):
    def decorator(fn):
        _checks[target].append(fn)
        return fn

    return decorator


def problems(work_order, target: str) -> list[str]:
    return [p for fn in _checks[target] for p in fn(work_order)]


def guard_for(target: str):
    def guard(work_order):
        return problems(work_order, target)

    return guard


# Material use. The stock module takes over recording for the materials it
# tracks: it draws the quantity from lots and writes the usages at lot cost.

_material_handlers: list[Callable] = []


def material_handler(fn):
    """Register `fn(wo, *, material, quantity, unit, ...)` returning the usages it
    wrote, or None to leave the material to the price list."""
    _material_handlers.append(fn)
    return fn


def _enabled(fns: list[Callable]) -> list[Callable]:
    from trammel.core import modules

    on = modules.enabled_keys()
    return [f for f in fns if (key := modules.module_of(f.__module__)) is None or key in on]


def lots_offered() -> bool:
    """Whether a stock module is drawing materials from lots, so a lot can be chosen."""
    return bool(_enabled(_material_handlers))


def handle_material(work_order, **kwargs):
    for fn in _enabled(_material_handlers):
        result = fn(work_order, **kwargs)
        if result is not None:
            return result
    return None


# Notes beside planned materials: the stock module says how much is on hand and where.

_planned_notes: list[Callable] = []


def planned_note(fn):
    """Register `fn(planned_materials) -> {planned.pk: "note"}`."""
    _planned_notes.append(fn)
    return fn


def annotate_planned(planned) -> list:
    """Each planned material with `stock_note`, and `stock_level` ("", "warn" or
    "short") when the note is given as (text, level) (0.13.0)."""
    planned = list(planned)
    for p in planned:
        p.stock_note, p.stock_level = "", ""
    for fn in _enabled(_planned_notes):
        notes = fn(planned)
        for p in planned:
            note = notes.get(p.pk)
            if isinstance(note, tuple):
                p.stock_note, p.stock_level = note
            elif note:
                p.stock_note = note
    return planned


# What a work order's planned materials can have done about stock (0.13.0): a
# remnant set aside for one, recorded from, or released; what's short ordered.


@dataclass
class Action:
    label: str
    url: str
    post: bool = False  # a button posting to `url`, else a link


@dataclass
class PlannedActions:
    rows: dict = field(default_factory=dict)  # planned pk → [Action]
    page: list = field(default_factory=list)  # [Action] for the materials


_planned_actions: list[Callable] = []
_held: list[Callable] = []


def planned_actions(fn):
    """Register `fn(request, wo, planned) -> PlannedActions | None`."""
    _planned_actions.append(fn)
    return fn


def actions_for_planned(request, wo, planned) -> PlannedActions:
    out = PlannedActions()
    for fn in _enabled(_planned_actions):
        found = fn(request, wo, planned)
        if found is None:
            continue
        for pk, actions in found.rows.items():
            out.rows.setdefault(pk, []).extend(actions)
        out.page.extend(found.page)
    for p in planned:
        p.stock_actions = out.rows.get(p.pk, [])
    return out


def held(fn):
    """Register `fn(planned_ids) -> {planned id: lot}`: a remnant set aside for
    a planned material. Recording it as planned leaves those to be recorded by
    hand, from that remnant, with what's left of it."""
    _held.append(fn)
    return fn


def held_lots(planned_ids) -> dict:
    out: dict = {}
    for fn in _enabled(_held):
        out.update(fn(list(planned_ids)))
    return out


# Carrying a quote line over to a work order: the stock module plans a product's
# bill of materials.

_carry_over: list[Callable] = []


def carry_over(fn):
    """Register `fn(wo, line, operation, steps)` run for each quote line carried
    over. `steps` maps the product's routing step ids to the sub-operations made
    for them (empty when the line has no routing)."""
    _carry_over.append(fn)
    return fn


def run_carry_over(wo, line, operation, steps=None) -> None:
    for fn in _enabled(_carry_over):
        fn(wo, line, operation, steps or {})


# Time logged against operations: time tracking says how much, by kind.

_time_logged: list[Callable] = []


def time_logged(fn):
    """Register `fn(work_order) -> {operation_id: {"labor": minutes, "machine": minutes}}`."""
    _time_logged.append(fn)
    return fn


def logged_minutes(work_order) -> dict:
    out: dict = {}
    for fn in _enabled(_time_logged):
        for op_id, kinds in fn(work_order).items():
            mine = out.setdefault(op_id, {})
            for kind, value in kinds.items():
                mine[kind] = mine.get(kind, 0) + value
    return out


# An operation marked done: its planned materials may be recorded as used.

_operation_done: list[Callable] = []
_planned_use: list[Callable] = []


def operation_done(fn):
    """Register `fn(operation, user)` run when an operation is marked done."""
    _operation_done.append(fn)
    return fn


def run_operation_done(operation, user) -> None:
    for fn in _enabled(_operation_done):
        fn(operation, user)


def planned_use(fn):
    """Register `fn() -> "ask" | "auto" | "off"`: what happens to an operation's planned
    materials once it is done. Without one, the work order asks."""
    _planned_use.append(fn)
    return fn


def planned_use_mode() -> str:
    for fn in _enabled(_planned_use):
        return fn()
    return "ask"
