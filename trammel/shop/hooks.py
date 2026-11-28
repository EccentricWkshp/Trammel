"""Where the list of materials, and the form that adds one, live; and what other
modules keep in a material's stock unit.

The materials module has its own list and form. A module that handles materials
more fully (stock: what is on hand, where, when to restock) registers its pages
here, and while that module is enabled they are where people are sent.

A module that keeps quantities in a material's stock unit, or a blank unit that
means it, registers here so the unit can't be edited out from under it, and so
Change stock unit (shop/stock_unit.py) converts what it holds:

@hooks.unit_lock
def locked(material) -> tuple[str, str] | None
    # ("stock on hand", "stock.manage"): what is counted in it, and the
    # permission converting it needs; or None

@hooks.on_unit_change
def convert(change) -> None          # a stock_unit.Change; inside its transaction

Both run whether or not their module is enabled: the data is there either way.
"""

from __future__ import annotations

from collections.abc import Callable

from django.urls import reverse

_home: list[tuple[str, str]] = []
_create: list[tuple[str, str]] = []
_locks: list[Callable] = []
_changes: list[Callable] = []


def unit_lock(fn: Callable) -> Callable:
    _locks.append(fn)
    return fn


def on_unit_change(fn: Callable) -> Callable:
    _changes.append(fn)
    return fn


def _locked(material) -> list[tuple[str, str]]:
    return [r for fn in _locks if (r := fn(material))]


def unit_lock_reasons(material) -> list[str]:
    return [reason for reason, _ in _locked(material)]


def unit_change_permissions(material) -> set[str]:
    """Permissions, beyond managing materials, that changing its stock unit needs."""
    return {perm for _, perm in _locked(material) if perm}


def unit_changed(change) -> None:
    for fn in _changes:
        fn(change)


def materials_home_is(url_name: str, module_key: str) -> None:
    _home.append((url_name, module_key))


def material_form_is(url_name: str, module_key: str) -> None:
    _create.append((url_name, module_key))


def _first(pages: list[tuple[str, str]], default: str) -> str:
    from trammel.core import modules

    on = modules.enabled_keys()
    for url_name, key in pages:
        if key in on:
            return reverse(url_name)
    return reverse(default)


def materials_home() -> str:
    return _first(_home, "shop:materials")


def add_material_url() -> str:
    return _first(_create, "shop:material_create")
