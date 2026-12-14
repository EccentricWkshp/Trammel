"""What later modules add to rough estimates and quotes (0.13.0: the stock
module says whether their materials are in stock).

@hooks.stock_check
def check(request, *, lines, revision=None, rough=None) -> StockCheck | None
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class StockNote:
    """Under a line: what it needs, and how that stands. `level` is "" (in
    stock), "warn" (once ordered stock arrives, or the amount isn't known) or
    "short"."""

    text: str
    level: str = ""


@dataclass
class StockCheck:
    notes: dict = field(default_factory=dict)  # line pk → [StockNote]
    template: str = ""  # the summary, included with `stock` in its context
    rows: list = field(default_factory=list)
    #: The materials short, as "Birch 1/8 in (short 0.4 sheet)": said when the
    #: quote is sent anyway.
    short: list = field(default_factory=list)
    level: str = ""  # the worst of the lines'


_stock_checks: list[Callable] = []


def stock_check(fn: Callable) -> Callable:
    _stock_checks.append(fn)
    return fn


def _enabled(fns):
    from trammel.core import modules

    on = modules.enabled_keys()
    return [f for f in fns if (key := modules.module_of(f.__module__)) is None or key in on]


def check_stock(request, lines, *, revision=None, rough=None) -> StockCheck | None:
    """How the lines' materials stand in stock, with `line.stock_notes` set on
    each line; None when nothing says."""
    lines = list(lines)
    for line in lines:
        line.stock_notes = []
    for fn in _enabled(_stock_checks):
        found = fn(request, lines=lines, revision=revision, rough=rough)
        if found is not None:
            for line in lines:
                line.stock_notes = found.notes.get(line.pk, [])
            return found
    return None
