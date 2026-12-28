"""Fewer filament swaps: the next job is the one whose filaments are most like the last one's (OPHQ-125)."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable
from typing import Any

Sig = frozenset[tuple[str, str]]


def signature(filaments: Iterable[dict] | None) -> Sig:
    """What a job prints with, as material and color."""
    return frozenset(
        (str(f.get("type") or "").upper(), str(f.get("color") or "").strip("#").upper()[:6]) for f in filaments or []
    )


def alike(a: Sig, b: Sig) -> float:
    """1 for the same filaments, 0 for none in common."""
    return len(a & b) / len(a | b) if a and b else 0.0


def fewer_swaps(
    items: list,
    sig_of: Callable[[Any], Sig],
    last: Callable[[Any], Sig],
    group_of: Callable[[Any], Hashable],
) -> list:
    """The jobs in a new order. Only jobs of one group (the same priority and the same printers) change places among
    themselves; a job with an unknown file keeps its turn. ``last`` is what a group's printers printed last."""
    groups: dict[Hashable, list[int]] = {}
    for i, item in enumerate(items):
        groups.setdefault(group_of(item), []).append(i)
    out = list(items)
    for places in groups.values():
        left = [items[i] for i in places]
        now = last(left[0])
        for place in places:
            # The first of the most alike: max keeps the earlier one on a tie. Nothing alike: whose turn it is.
            best = max(range(len(left)), key=lambda i: (alike(now, sig_of(left[i])), -i))
            item = left.pop(best)
            out[place] = item
            now = sig_of(item) or now
    return out
